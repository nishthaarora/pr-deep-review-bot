"""Pipeline orchestrator — coordinates triage → specialists → synthesis."""

import asyncio
import logging
import re
import shutil
import subprocess
from pathlib import Path

from pr_deep_review_bot.config import get_settings
from pr_deep_review_bot.github.comment_poster import post_review
from pr_deep_review_bot.github.existing_comments import fetch_existing_comments
from pr_deep_review_bot.github.pr_fetcher import fetch_pr_data
from pr_deep_review_bot.learnings.store import load_learnings, save_learnings
from pr_deep_review_bot.metrics.collector import save_metrics
from pr_deep_review_bot.types import Finding, FindingCategory, PRData, ReviewStats, Severity, SynthesisResult, TriageResult

from .specialists.architecture import ArchitectureSpecialist
from .specialists.base import BaseSpecialist
from .specialists.cross_file import CrossFileSpecialist
from .specialists.dependencies import DependenciesSpecialist
from .specialists.schema import SchemaSpecialist
from .specialists.security import SecuritySpecialist
from .specialists.test_gaps import TestGapsSpecialist
from .deterministic import run_peer_dep_check, run_snyk_code, run_snyk_sca
from .quality_gate import run_quality_gate
from .synthesis import run_synthesis
from .triage import run_triage

log = logging.getLogger(__name__)

# Registry of all available specialists
SPECIALISTS: dict[str, BaseSpecialist] = {
    "cross_file": CrossFileSpecialist(),
    "security": SecuritySpecialist(),
    "architecture": ArchitectureSpecialist(),
    "test_gaps": TestGapsSpecialist(),
    "dependencies": DependenciesSpecialist(),
    "schema": SchemaSpecialist(),
}


async def run_pipeline(repo: str, pr_number: int, dry_run: bool = False) -> SynthesisResult:
    """Run the full 3-phase deep review pipeline.

    Args:
        repo: Repository in owner/repo format.
        pr_number: Pull request number.
        dry_run: If True, skip posting and just return results.

    Returns:
        SynthesisResult with findings, summary, and stats.
    """
    settings = get_settings()
    pr_label = f"{repo}#{pr_number}"

    log.info("")
    log.info("=" * 72)
    log.info(f"  DEEP REVIEW START — {pr_label}")
    log.info("=" * 72)

    # Fetch PR data and existing comments
    pr_data = fetch_pr_data(repo, pr_number)
    existing_comments = fetch_existing_comments(repo, pr_number)

    log.info(f"[{pr_label}] {pr_data.changed_files} files, +{pr_data.additions}/-{pr_data.deletions}")

    # Phase 1: Triage
    log.info(f"[{pr_label}] --- Phase 1: Triage ---")
    triage = await run_triage(pr_data)
    log.info(
        f"[{pr_label}] Triage: complexity={triage.complexity}, "
        f"specialists={triage.specialists_to_run}, "
        f"files={len(triage.file_classifications)}"
    )

    # Short-circuit if complexity is very low AND diff has no logic changes
    has_logic_additions = _diff_has_logic_changes(pr_data.diff)
    if triage.complexity <= settings.short_circuit_complexity and has_logic_additions:
        log.info(
            f"[{pr_label}] Triage rated complexity {triage.complexity} but diff contains logic changes — "
            f"overriding short-circuit, bumping to complexity 3"
        )
        triage.complexity = 3

    if triage.complexity <= settings.short_circuit_complexity:
        log.info(f"[{pr_label}] Short-circuiting: complexity {triage.complexity} <= {settings.short_circuit_complexity}")
        result = SynthesisResult(
            findings=[],
            summary=f"**Deep Review** of {pr_label}: Low complexity PR (score: {triage.complexity}/10). No deep review needed.",
            stats=ReviewStats(
                pr=pr_label,
                total_findings_raw=0,
                total_findings_posted=0,
                filtered_by_threshold=0,
                filtered_by_dedup=0,
                specialists_run=[],
                triage_complexity=triage.complexity,
                short_circuited=True,
            ),
        )
        log.info(f"[{pr_label}] === DONE (short-circuited) ===")
        log.info("")
        save_metrics(result.stats)
        return result

    # Phase 2: Run specialists in parallel
    log.info(f"[{pr_label}] --- Phase 2: Specialists ---")
    specialists_to_run = [
        SPECIALISTS[name]
        for name in triage.specialists_to_run
        if name in SPECIALISTS
    ]

    if not specialists_to_run:
        log.warning("No matching specialists found, falling back to cross_file")
        specialists_to_run = [SPECIALISTS["cross_file"]]

    # Ensure repo is available via worktree (never touches user's working tree)
    repo_dir = _ensure_repo(repo, pr_data.head_branch)
    if not repo_dir:
        log.warning("Worktree creation failed — tool-using specialists will be skipped")

    try:
        return await _run_specialists_and_synthesize(
            pr_data, triage, existing_comments, repo_dir, pr_label,
            pr_number, repo, specialists_to_run, settings, dry_run,
        )
    finally:
        if repo_dir and _is_worktree_path(repo_dir):
            _cleanup_worktree(repo_dir)


async def _run_specialists_and_synthesize(
    pr_data: PRData,
    triage: TriageResult,
    existing_comments: list,
    repo_dir: str | None,
    pr_label: str,
    pr_number: int,
    repo: str,
    specialists_to_run: list,
    settings,
    dry_run: bool,
) -> SynthesisResult:
    """Inner pipeline logic, separated so the caller can clean up the worktree."""
    # Load past learnings for this repo, filtered to files in this PR
    changed_files = [f.path for f in pr_data.files]
    learnings_context = load_learnings(repo, changed_files=changed_files)
    if learnings_context:
        log.info("Loaded past learnings for specialist context")

    # Build MCP config for DB-aware specialists
    mcp_servers: dict | str | None = None
    if settings.staging_db_enabled:
        mcp_path = Path(settings.mcp_config_path).expanduser()
        if mcp_path.exists():
            mcp_servers = str(mcp_path)
            log.info(f"Staging DB enabled, using MCP config: {mcp_path}")
        else:
            log.warning(f"Staging DB enabled but MCP config not found: {mcp_path}")

    # Phase 2a: diff-only specialists (fast, no tools) — security, dependencies
    # Phase 2b: impact verifier — searches repo for evidence of 2a findings
    # Phase 2c: tool-using specialists — cross_file, architecture, test_gaps
    diff_only = [s for s in specialists_to_run if not s.uses_tools]
    tool_using = [s for s in specialists_to_run if s.uses_tools] if repo_dir else []
    if not repo_dir and any(s.uses_tools for s in specialists_to_run):
        skipped = [s.name for s in specialists_to_run if s.uses_tools]
        log.warning(f"Skipping tool-using specialists (no repo): {skipped}")

    semaphore = asyncio.Semaphore(settings.max_concurrent_specialists)
    all_findings: list[Finding] = []
    specialists_run: list[str] = []

    # Deterministic scans (Snyk SCA + SAST) — run before LLM specialists
    if repo_dir:
        log.info(f"[{pr_label}] Running deterministic scans (Snyk SCA + Code)")
        sca_findings = run_snyk_sca(repo_dir)
        code_findings = run_snyk_code(repo_dir)
        if sca_findings:
            all_findings.extend(sca_findings)
            specialists_run.append("snyk_sca")
            log.info(f"[{pr_label}] Snyk SCA: {len(sca_findings)} findings")
        if code_findings:
            all_findings.extend(code_findings)
            specialists_run.append("snyk_code")
            log.info(f"[{pr_label}] Snyk Code: {len(code_findings)} findings")

    # Peer dependency chain check — works with diff + repo_dir
    peer_dep_findings = run_peer_dep_check(pr_data.diff, repo_dir)
    if peer_dep_findings:
        all_findings.extend(peer_dep_findings)
        specialists_run.append("peer_dep_check")
        log.info(f"[{pr_label}] Peer dep check: {len(peer_dep_findings)} findings")

    # Phase 2a: run diff-only specialists
    if diff_only:
        log.info(f"[{pr_label}] Phase 2a (diff-only): {[s.name for s in diff_only]}")
        wave1_results = await asyncio.gather(
            *[s.analyze(pr_data, triage, repo_dir, learnings_context, mcp_servers=mcp_servers) for s in diff_only],
            return_exceptions=True,
        )
        for specialist, result in zip(diff_only, wave1_results):
            if isinstance(result, Exception):
                log.error(f"[{pr_label}] Specialist {specialist.name} failed: {result}")
                continue
            specialists_run.append(specialist.name)
            all_findings.extend(result)

    log.info(f"[{pr_label}] Phase 2a produced {len(all_findings)} findings")
    for f in all_findings:
        log.info(f"[{pr_label}]   [{f.category.value}] {f.title} (confidence={f.confidence})")

    # Phase 2b: verify diff-only findings by searching the repo
    if all_findings and repo_dir:
        log.info(f"[{pr_label}] Phase 2b: Impact verification")
        verified_findings = await _verify_findings_in_repo(all_findings, repo_dir, settings)
        if verified_findings:
            log.info(f"[{pr_label}] Impact verifier produced {len(verified_findings)} verified findings")
            all_findings.extend(verified_findings)
            specialists_run.append("impact_verifier")

    # Phase 2c: run tool-using specialists (independent analysis)
    if tool_using:
        log.info(f"[{pr_label}] Phase 2c (tool-using): {[s.name for s in tool_using]}")

        async def _run_specialist(specialist: BaseSpecialist) -> list[Finding]:
            async with semaphore:
                log.info(f"[{pr_label}] Starting specialist: {specialist.name}")
                return await specialist.analyze(pr_data, triage, repo_dir, learnings_context, mcp_servers=mcp_servers)

        wave2_results = await asyncio.gather(
            *[_run_specialist(s) for s in tool_using],
            return_exceptions=True,
        )
        for specialist, result in zip(tool_using, wave2_results):
            if isinstance(result, Exception):
                log.error(f"[{pr_label}] Specialist {specialist.name} failed: {result}")
                continue
            specialists_run.append(specialist.name)
            all_findings.extend(result)

    log.info(f"[{pr_label}] Specialists produced {len(all_findings)} total findings")
    for f in all_findings:
        log.info(f"[{pr_label}]   [{f.severity.value}] {f.title} — {f.category.value} (confidence={f.confidence}, specialist={f.specialist})")

    # Quality gate — drop vague/incomplete findings before synthesis
    all_findings = run_quality_gate(all_findings)
    log.info(f"[{pr_label}] After quality gate: {len(all_findings)} findings")

    # Phase 3: Synthesis
    log.info(f"[{pr_label}] --- Phase 3: Synthesis ---")
    synthesis = await run_synthesis(
        findings=all_findings,
        existing_comments=existing_comments,
        pr_label=pr_label,
        specialists_run=specialists_run,
        triage_complexity=triage.complexity,
        file_classifications=triage.file_classifications,
    )

    # Save metrics
    save_metrics(synthesis.stats)

    # Post review and save learnings
    if not dry_run and synthesis.findings:
        log.info(f"Posting {synthesis.stats.total_findings_posted} findings to {pr_label}")
        post_review(repo, pr_number, synthesis)
        save_learnings(repo, pr_number, pr_data.title, synthesis.findings)
    elif dry_run:
        log.info("Dry run — skipping post")
        print(f"\n{synthesis.summary}")
        for f in synthesis.findings:
            print(f"\n--- {f.file}:{f.line or ''} [{f.severity.value}] {f.title}")
            print(f"    {f.body}")

    return synthesis


async def _verify_findings_in_repo(
    findings: list[Finding],
    repo_dir: str,
    settings,
) -> list[Finding]:
    """Run a dedicated agent to search the repo for evidence of diff-only findings.

    For each finding from diff-only specialists (e.g. "SQLAlchemy was upgraded"),
    this agent uses Grep/Read to find the actual code that's affected and reports
    concrete file:line evidence.
    """
    from pr_deep_review_bot.agents.sdk_client import extract_json_from_response, run_agent
    from pr_deep_review_bot.prompts.loader import load_prompt

    system_prompt = load_prompt("system_impact_verifier")

    # Build one focused search task per finding
    tasks = []
    for f in findings:
        tasks.append(f"### {f.title}\n{f.body}")

        if f.category.value == "dependency":
            # Extract library name from the title/body for concrete search terms
            tasks.append(
                "**Search the repo NOW**:\n"
                "1. Run `Grep` for import statements and direct usages of this library\n"
                "2. For each file found, `Read` the relevant lines\n"
                "3. Check if the code uses APIs that changed in the new version\n"
                "4. Report each affected file:line with the exact code that will break"
            )
        elif f.category.value == "security":
            tasks.append(
                "**Search the repo NOW**:\n"
                "1. Run `Grep` to find all callers of the affected function\n"
                "2. Trace the data flow — where does the input come from?\n"
                "3. Check if there's validation/sanitization before the vulnerable point\n"
                "4. Report whether this is actually exploitable with file:line evidence"
            )
        else:
            tasks.append(
                "**Search the repo NOW**:\n"
                "1. Run `Grep` to find code that references the changed APIs\n"
                "2. Report each affected file:line"
            )
        tasks.append("")

    user_prompt = (
        "Search the codebase for evidence of the following issues. "
        "You MUST use Grep and Read tools — do not guess.\n\n"
        + "\n".join(tasks)
    )

    log.info(f"Running impact verification for {len(findings)} findings")

    result = await run_agent(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        model=settings.specialist_model,
        allowed_tools=["Read", "Grep", "Glob"],
        max_turns=settings.max_turns,
        timeout_seconds=settings.timeout_seconds,
        cwd=repo_dir,
    )

    if result["error"]:
        log.error(f"Impact verifier failed: {result['error']}")
        return []

    parsed = extract_json_from_response(result["result"])
    if not parsed:
        log.warning("Impact verifier returned no JSON")
        return []

    findings_data = parsed.get("findings", [])
    if isinstance(parsed, list):
        findings_data = parsed

    verified: list[Finding] = []
    for f in findings_data:
        try:
            verified.append(Finding(
                category=FindingCategory(f.get("category", "bug")),
                severity=Severity(f.get("severity", "medium")),
                confidence=int(f.get("confidence", 80)),
                file=f.get("file", "unknown"),
                line=f.get("line"),
                title=f.get("title", "Impact verification"),
                body=f.get("body", ""),
                suggestion=f.get("suggestion"),
                specialist="impact_verifier",
            ))
        except (ValueError, KeyError) as e:
            log.warning(f"Skipping malformed verified finding: {e}")

    log.info(f"Impact verifier produced {len(verified)} findings")
    return verified


def _ensure_repo(repo: str, branch: str) -> str | None:
    """Locate the repo locally and create a git worktree for the PR branch.

    This never touches the user's working tree. Instead it creates an
    isolated worktree under ~/.deep-review/worktrees/.

    Resolution order:
    1. If DEEP_REVIEW_REPOS_DIR is set, look for the repo name there.
    2. Otherwise, look in the parent of the current working directory
       (assumes this tool is run from a sibling repo).
    3. Fall back to a shallow clone into ~/.deep-review/repos/.

    Returns the path to the worktree, or None on failure.
    """
    settings = get_settings()
    _owner, name = repo.split("/")

    # Try to find the repo in a local directory
    repo_path = _find_local_repo(name, settings.repos_dir)

    if repo_path:
        return _create_worktree(repo_path, branch, repo)

    # Fall back to clone, then create worktree from that
    clone_path = _clone_repo(repo, branch)
    if clone_path:
        return _create_worktree(Path(clone_path), branch, repo)
    return None


def _find_local_repo(name: str, repos_dir: str) -> Path | None:
    """Look for a local checkout of the repo by directory name."""
    search_dirs: list[Path] = []

    if repos_dir:
        search_dirs.append(Path(repos_dir))
    else:
        # Default: parent of cwd (sibling repos convention)
        search_dirs.append(Path.cwd().parent)

    for parent in search_dirs:
        candidate = parent / name
        if (candidate / ".git").is_dir():
            log.info(f"Found local repo at {candidate}")
            return candidate

    log.info(f"No local checkout found for {name}")
    return None


def _create_worktree(repo_path: Path, branch: str, repo: str) -> str | None:
    """Fetch the branch and create an isolated git worktree for it.

    The worktree is placed under ~/.deep-review/worktrees/<repo>-<branch>/
    so the user's working tree is never disturbed.
    """
    try:
        log.info(f"Fetching {branch} in {repo_path}")
        subprocess.run(
            ["git", "fetch", "origin", branch],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        log.warning(f"Failed to fetch {branch}: {e.stderr}")
        return None

    # Build a safe directory name for the worktree
    safe_name = f"{repo.replace('/', '-')}-{branch}"
    # Sanitise branch names that contain slashes or special chars
    safe_name = safe_name.replace("/", "-").replace(" ", "-")
    worktree_dir = Path.home() / ".deep-review" / "worktrees" / safe_name

    # If a stale worktree already exists, remove it
    if worktree_dir.exists():
        _cleanup_worktree(str(worktree_dir), str(repo_path))

    worktree_dir.parent.mkdir(parents=True, exist_ok=True)

    try:
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(worktree_dir), f"origin/{branch}"],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            check=True,
        )
        log.info(f"Created worktree at {worktree_dir}")
        return str(worktree_dir)
    except subprocess.CalledProcessError as e:
        log.warning(f"Failed to create worktree: {e.stderr}")
        return None


_WORKTREE_BASE = Path.home() / ".deep-review" / "worktrees"


def _is_worktree_path(path: str) -> bool:
    """Return True if path lives under the managed worktree directory."""
    try:
        return Path(path).resolve().is_relative_to(_WORKTREE_BASE.resolve())
    except (ValueError, OSError):
        return False


def _cleanup_worktree(worktree_dir: str, repo_path: str | None = None) -> None:
    """Remove a git worktree and its directory."""
    wt = Path(worktree_dir)
    if not wt.exists():
        return

    # Try to remove via git worktree remove (needs the parent repo)
    if repo_path:
        try:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(wt)],
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=10,
            )
            log.info(f"Removed worktree {wt}")
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            pass

    # Fallback: remove the directory and prune
    shutil.rmtree(wt, ignore_errors=True)
    if repo_path:
        subprocess.run(
            ["git", "worktree", "prune"],
            cwd=repo_path,
            capture_output=True,
            text=True,
        )
    log.info(f"Cleaned up worktree directory {wt}")


def _clone_repo(repo: str, branch: str) -> str | None:
    """Fall back to shallow-cloning into ~/.deep-review/repos/."""
    clone_dir = Path.home() / ".deep-review" / "repos" / repo.replace("/", "-")
    try:
        if not (clone_dir / ".git").exists():
            log.info(f"Cloning {repo}@{branch} to {clone_dir}")
            clone_dir.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["gh", "repo", "clone", repo, str(clone_dir), "--", "--depth=1", f"--branch={branch}"],
                capture_output=True,
                text=True,
                check=True,
            )
        return str(clone_dir)
    except subprocess.CalledProcessError as e:
        log.warning(f"Failed to clone repo: {e.stderr}. Tool-using specialists will run without repo access.")
        return None


# Patterns that indicate logic changes (not just renames/formatting)
_LOGIC_PATTERNS = re.compile(
    r"^\+\s*"  # Added line
    r"(?:"
    r"if\s*\(|if\s+\w|"           # if statements
    r"else\s*\{|else\s+if|"       # else/else-if
    r"return\s+|"                  # return statements (new returns = behavior change)
    r"throw\s+|"                   # throw statements
    r"catch\s*\(|"                 # catch blocks
    r"switch\s*\(|"               # switch statements
    r"while\s*\(|for\s*\(|"       # loops
    r"try\s*\{|"                   # try blocks
    r"\?\s*$|"                     # ternary on added line
    r"&&\s|"                       # logical AND (short-circuit logic)
    r"\|\|\s"                      # logical OR
    r")",
    re.MULTILINE,
)


def _diff_has_logic_changes(diff: str) -> bool:
    """Check if the diff contains added lines with logic changes.

    Scans `+` lines (additions) for control flow keywords like if, else,
    return, throw, try/catch, loops, ternaries. If any are found, the diff
    has logic changes that shouldn't be short-circuited.
    """
    # Only look at added lines (start with +, not +++ file header)
    for line in diff.split("\n"):
        if line.startswith("+++"):
            continue
        if _LOGIC_PATTERNS.search(line):
            return True
    return False
