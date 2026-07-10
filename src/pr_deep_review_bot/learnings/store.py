"""Per-repo learnings store — JSON file-based persistence of past review findings.

Learnings accumulate over time, giving specialists context about patterns
previously flagged in a repo. This helps avoid re-flagging known issues
and lets specialists focus on genuinely new problems.

Maintenance:
- TTL-based expiry: records older than `learnings_ttl_days` are dropped on save.
- File-aware pruning: `load_learnings` can filter out records for files not in the
  current PR, so specialists only see relevant history.

Storage layout:
    {learnings_dir}/{owner}/{repo}.json

Each file contains a list of LearningRecord entries (most recent first).
"""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

from pr_deep_review_bot.config import get_settings
from pr_deep_review_bot.types import Finding, FindingCategory, Severity

log = logging.getLogger(__name__)

# Keep at most this many records per repo to bound file size
MAX_RECORDS_PER_REPO = 200


class LearningRecord(BaseModel):
    """A single learning from a past review."""

    # When and where
    timestamp: str = Field(description="ISO 8601 timestamp")
    pr_number: int
    pr_title: str

    # The finding itself (flattened for simpler storage)
    category: FindingCategory
    severity: Severity
    confidence: int
    file: str
    title: str
    body: str
    specialist: str


def save_learnings(
    repo: str,
    pr_number: int,
    pr_title: str,
    findings: list[Finding],
) -> None:
    """Persist posted findings as learnings for future reviews.

    Called after a review is posted. Only saves findings that were actually
    posted (i.e., survived threshold + dedup filtering).

    Expired records (older than learnings_ttl_days) are pruned on each save.

    Args:
        repo: Repository in owner/repo format.
        pr_number: Pull request number.
        pr_title: Pull request title.
        findings: The findings that were posted.
    """
    if not findings:
        return

    settings = get_settings()
    store_path = _repo_path(repo, settings.learnings_dir)

    # Load existing records and prune expired ones
    existing = _load_records(store_path)
    existing = _prune_expired(existing, settings.learnings_ttl_days)

    # Append new records
    now = datetime.now(timezone.utc).isoformat()
    new_records = [
        LearningRecord(
            timestamp=now,
            pr_number=pr_number,
            pr_title=pr_title,
            category=f.category,
            severity=f.severity,
            confidence=f.confidence,
            file=f.file,
            title=f.title,
            body=f.body,
            specialist=f.specialist,
        )
        for f in findings
    ]

    # Prepend new records (most recent first), then truncate
    all_records = new_records + existing
    all_records = all_records[:MAX_RECORDS_PER_REPO]

    # Write back
    try:
        store_path.parent.mkdir(parents=True, exist_ok=True)
        store_path.write_text(
            json.dumps([r.model_dump() for r in all_records], indent=2) + "\n",
            encoding="utf-8",
        )
        pruned = len(existing) + len(new_records) - len(all_records)
        log.info(f"Saved {len(new_records)} learnings for {repo} ({len(all_records)} total)")
        if pruned:
            log.info(f"Pruned {pruned} expired/overflow records")
    except OSError as e:
        log.warning(f"Failed to save learnings for {repo}: {e}")


def load_learnings(
    repo: str,
    specialist: str | None = None,
    changed_files: list[str] | None = None,
) -> str:
    """Load past learnings for a repo, formatted as context for specialists.

    Returns a markdown-formatted string summarizing past findings. Specialists
    can use this to avoid re-flagging known issues and understand the repo's
    history of problems.

    Args:
        repo: Repository in owner/repo format.
        specialist: If set, only return learnings from this specialist.
        changed_files: If set, only return learnings for files that appear in
            this list. This filters out stale learnings about files not touched
            by the current PR.

    Returns:
        Formatted string of past learnings, or empty string if none.
    """
    settings = get_settings()
    store_path = _repo_path(repo, settings.learnings_dir)
    records = _load_records(store_path)

    if not records:
        return ""

    # TTL filter on read too (in case save hasn't run recently)
    records = _prune_expired(records, settings.learnings_ttl_days)

    if specialist:
        records = [r for r in records if r.specialist == specialist]

    # File-aware pruning: only keep learnings about files in the current PR
    if changed_files is not None:
        changed_set = set(changed_files)
        records = [r for r in records if r.file in changed_set]

    if not records:
        return ""

    # Deduplicate by title (keep most recent)
    seen_titles: set[str] = set()
    unique: list[LearningRecord] = []
    for r in records:
        if r.title not in seen_titles:
            seen_titles.add(r.title)
            unique.append(r)

    # Format as context (cap at 20 most recent unique learnings)
    unique = unique[:20]

    lines = [
        "## Past Findings in This Repo",
        "The following issues were flagged in previous reviews. "
        "Do NOT re-report these unless the same pattern appears in NEW code in this PR.",
        "",
    ]
    for r in unique:
        lines.append(
            f"- [{r.severity.value}] **{r.title}** in `{r.file}` "
            f"(PR #{r.pr_number}, {r.category.value})"
        )

    return "\n".join(lines)


def clear_learnings(repo: str) -> None:
    """Clear all learnings for a repo.

    Args:
        repo: Repository in owner/repo format.
    """
    settings = get_settings()
    store_path = _repo_path(repo, settings.learnings_dir)
    if store_path.exists():
        store_path.unlink()
        log.info(f"Cleared learnings for {repo}")


def _prune_expired(records: list[LearningRecord], ttl_days: int) -> list[LearningRecord]:
    """Remove records older than ttl_days."""
    if ttl_days <= 0:
        return records

    now = datetime.now(timezone.utc)
    kept: list[LearningRecord] = []
    for r in records:
        try:
            ts = datetime.fromisoformat(r.timestamp)
            age_days = (now - ts).days
            if age_days <= ttl_days:
                kept.append(r)
        except (ValueError, TypeError):
            # Can't parse timestamp — keep the record to be safe
            kept.append(r)

    pruned = len(records) - len(kept)
    if pruned:
        log.debug(f"TTL pruned {pruned} records older than {ttl_days} days")
    return kept


def _repo_path(repo: str, learnings_dir: str) -> Path:
    """Get the JSON file path for a repo's learnings."""
    owner, name = repo.split("/")
    return Path(learnings_dir) / owner / f"{name}.json"


def _load_records(path: Path) -> list[LearningRecord]:
    """Load learning records from a JSON file."""
    if not path.exists():
        return []

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [LearningRecord(**r) for r in data]
    except (json.JSONDecodeError, OSError, ValueError) as e:
        log.warning(f"Failed to load learnings from {path}: {e}")
        return []
