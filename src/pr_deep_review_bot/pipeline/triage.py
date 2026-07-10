"""Phase 1: Triage — classify files and pick specialists (haiku, no tools)."""

import logging

from pr_deep_review_bot.agents.sdk_client import extract_json_from_response, run_agent
from pr_deep_review_bot.config import get_settings
from pr_deep_review_bot.prompts.loader import load_prompt
from pr_deep_review_bot.types import FileClassification, PRData, TriageResult

log = logging.getLogger(__name__)


async def run_triage(pr_data: PRData) -> TriageResult:
    """Run the triage phase to classify files and decide which specialists to invoke.

    Uses a cheap/fast model (haiku) with no tools. Outputs structured JSON.

    Args:
        pr_data: The PR metadata and diff.

    Returns:
        TriageResult with file classifications and specialist recommendations.
    """
    settings = get_settings()

    system_prompt = load_prompt("system_triage")

    file_list = "\n".join(f"- {f.path}" for f in pr_data.files)
    diff_summary = _build_diff_summary(pr_data)

    user_prompt = load_prompt(
        "user_triage",
        title=pr_data.title,
        body=pr_data.body or "(no description)",
        author=pr_data.author,
        base_branch=pr_data.base_branch,
        head_branch=pr_data.head_branch,
        additions=str(pr_data.additions),
        deletions=str(pr_data.deletions),
        changed_files=str(pr_data.changed_files),
        file_list=file_list,
        diff_summary=diff_summary,
    )

    log.info(f"Running triage with {settings.triage_model} ({pr_data.changed_files} files)")

    result = await run_agent(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        model=settings.triage_model,
        allowed_tools=[],
        max_turns=1,
        timeout_seconds=30,
    )

    if result["error"]:
        log.error(f"Triage agent failed: {result['error']}")
        return _fallback_triage(pr_data)

    parsed = extract_json_from_response(result["result"])
    if not parsed:
        log.warning("Triage agent returned no JSON, using fallback")
        return _fallback_triage(pr_data)

    try:
        return TriageResult(**parsed)
    except Exception as e:
        log.warning(f"Failed to parse triage result: {e}, using fallback")
        return _fallback_triage(pr_data)


def _build_diff_summary(pr_data: PRData) -> str:
    """Build a truncated diff summary for triage (keep it small for haiku)."""
    lines = []
    for f in pr_data.files:
        if f.patch:
            # Take first 30 lines of each patch
            patch_lines = f.patch.split("\n")[:30]
            lines.append(f"### {f.path}\n```diff\n{chr(10).join(patch_lines)}\n```")
        else:
            lines.append(f"### {f.path}\n(binary or no diff)")
    # Cap total at ~4000 chars to stay well within haiku's sweet spot
    summary = "\n\n".join(lines)
    if len(summary) > 4000:
        summary = summary[:4000] + "\n\n... (truncated)"
    return summary


def _fallback_triage(pr_data: PRData) -> TriageResult:
    """Fallback triage when the agent fails — run all specialists on all files."""
    specialists = ["cross_file", "security", "architecture", "test_gaps", "dependencies"]

    # Include schema specialist if any file looks like a migration/schema file
    has_schema_files = any(
        f.path.endswith(".sql") or any(kw in f.path.lower() for kw in ("migrat", "liquibase", "alembic", "schema", "flyway"))
        for f in pr_data.files
    )
    if has_schema_files:
        specialists.append("schema")

    return TriageResult(
        complexity=5,
        file_classifications=[
            FileClassification(path=f.path, risk="medium", reason="fallback — triage failed")
            for f in pr_data.files
        ],
        specialists_to_run=specialists,
        summary="Triage failed, running all specialists as fallback.",
    )
