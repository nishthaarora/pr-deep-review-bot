"""Pending review approval workflow — save, list, approve, reject."""

import json
import logging
import subprocess
from pathlib import Path

from pr_deep_review_bot.github.comment_poster import post_review
from pr_deep_review_bot.learnings.store import save_learnings
from pr_deep_review_bot.types import Finding, ReviewStats, SynthesisResult
from pr_deep_review_bot.watcher.state import WatcherState

log = logging.getLogger(__name__)


def _pending_dir(state_dir: str) -> Path:
    return Path(state_dir) / "pending"


def _result_path(state_dir: str, repo: str, pr_number: int) -> str:
    safe_repo = repo.replace("/", "-")
    path = _pending_dir(state_dir) / f"{safe_repo}-{pr_number}.json"
    return str(path)


def save_pending_result(
    state_dir: str,
    repo: str,
    pr_number: int,
    result: SynthesisResult,
) -> str:
    """Serialize a SynthesisResult to the pending directory. Returns the file path."""
    pending = _pending_dir(state_dir)
    pending.mkdir(parents=True, exist_ok=True)

    path = _result_path(state_dir, repo, pr_number)
    Path(path).write_text(json.dumps(result.model_dump(), indent=2, default=str))
    log.info(f"Saved pending review to {path}")
    return path


def load_pending_result(path: str) -> SynthesisResult:
    """Load a SynthesisResult from a pending file."""
    raw = json.loads(Path(path).read_text())
    return SynthesisResult(
        findings=[Finding(**f) for f in raw["findings"]],
        summary=raw["summary"],
        stats=ReviewStats(**raw["stats"]),
    )


def list_pending(state: WatcherState) -> list[dict]:
    """Return summaries of all pending-approval reviews."""
    entries = state.get_pending_approvals()
    results = []
    for repo, pr_number, entry in entries:
        summary: dict = {
            "repo": repo,
            "pr_number": pr_number,
            "head_sha": entry.head_sha[:8],
            "reviewed_at": entry.reviewed_at,
        }
        if entry.result_file and Path(entry.result_file).exists():
            try:
                result = load_pending_result(entry.result_file)
                summary["finding_count"] = len(result.findings)
                summary["summary_preview"] = result.summary[:200]
            except Exception:
                summary["finding_count"] = "?"
                summary["summary_preview"] = "(could not load)"
        results.append(summary)
    return results


def approve_review(
    state: WatcherState,
    repo: str,
    pr_number: int,
) -> bool:
    """Post a pending review to GitHub and update state."""
    entry = state.get_entry(repo, pr_number)
    if not entry or not entry.result_file:
        log.error(f"No pending review found for {repo}#{pr_number}")
        return False

    result_path = Path(entry.result_file)
    if not result_path.exists():
        log.error(f"Result file missing: {entry.result_file}")
        return False

    result = load_pending_result(entry.result_file)
    posted = post_review(repo, pr_number, result)

    if not posted:
        log.error(f"Failed to post review for {repo}#{pr_number}, keeping pending file for retry")
        return False

    # Save findings to learnings for future reviews
    if result.findings:
        pr_title = _fetch_pr_title(repo, pr_number)
        save_learnings(repo, pr_number, pr_title, result.findings)

    state.mark_approved(repo, pr_number)
    result_path.unlink(missing_ok=True)
    log.info(f"Approved and posted review for {repo}#{pr_number}")
    return True


def _fetch_pr_title(repo: str, pr_number: int) -> str:
    """Fetch PR title from GitHub for learnings storage."""
    try:
        out = subprocess.run(
            ["gh", "pr", "view", str(pr_number), "--repo", repo, "--json", "title"],
            capture_output=True, text=True, check=True,
        )
        return json.loads(out.stdout).get("title", f"PR #{pr_number}")
    except Exception:
        return f"PR #{pr_number}"


def reject_review(
    state: WatcherState,
    repo: str,
    pr_number: int,
) -> bool:
    """Discard a pending review and update state."""
    entry = state.get_entry(repo, pr_number)
    if not entry:
        log.error(f"No pending review found for {repo}#{pr_number}")
        return False

    if entry.result_file:
        Path(entry.result_file).unlink(missing_ok=True)

    state.mark_skipped(repo, pr_number)
    log.info(f"Rejected review for {repo}#{pr_number}")
    return True
