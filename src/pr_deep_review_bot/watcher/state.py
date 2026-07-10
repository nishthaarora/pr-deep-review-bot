"""JSON-backed state management for the watcher daemon."""

import json
import logging
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from pydantic import BaseModel

log = logging.getLogger(__name__)


class PRStatus(str, Enum):
    PENDING_REVIEW = "pending_review"
    REVIEWING = "reviewing"
    PENDING_APPROVAL = "pending_approval"
    POSTED = "posted"
    APPROVED = "approved"
    SKIPPED = "skipped"
    FAILED = "failed"


class PRState(BaseModel):
    status: PRStatus
    first_seen: str
    reviewed_at: str | None = None
    head_sha: str
    result_file: str | None = None
    pr_url: str | None = None


class WatcherState:
    """Manages watcher state persisted to a JSON file.

    State structure: { "owner/repo": { "42": PRState, ... }, ... }
    """

    def __init__(self, state_dir: str) -> None:
        self._dir = Path(state_dir)
        self._file = self._dir / "state.json"
        self._data: dict[str, dict[str, PRState]] = {}
        self._load()

    def _load(self) -> None:
        if self._file.exists():
            try:
                raw = json.loads(self._file.read_text())
                self._data = {
                    repo: {
                        pr_num: PRState(**entry)
                        for pr_num, entry in prs.items()
                    }
                    for repo, prs in raw.items()
                }
            except (json.JSONDecodeError, Exception) as e:
                log.warning(f"Corrupt state file, starting fresh: {e}")
                self._data = {}
        else:
            self._data = {}

    def _save(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        raw = {
            repo: {
                pr_num: entry.model_dump()
                for pr_num, entry in prs.items()
            }
            for repo, prs in self._data.items()
        }
        self._file.write_text(json.dumps(raw, indent=2, default=str))

    def needs_review(self, repo: str, pr_number: int, head_sha: str) -> bool:
        """Return True if this PR needs a review (new or updated)."""
        pr_key = str(pr_number)
        repo_state = self._data.get(repo, {})
        entry = repo_state.get(pr_key)

        if entry is None:
            return True

        # Re-review if SHA changed (new commits pushed)
        if entry.head_sha != head_sha:
            return True

        # If pending approval but result file is missing, re-review
        if entry.status == PRStatus.PENDING_APPROVAL:
            if entry.result_file and not Path(entry.result_file).exists():
                log.warning(f"Result file missing for {repo}#{pr_number}, marking for re-review")
                return True
            return False

        # Don't re-review if already reviewed/posted
        if entry.status in (
            PRStatus.REVIEWING,
            PRStatus.POSTED,
            PRStatus.APPROVED,
        ):
            return False

        # Re-review failed PRs
        return entry.status == PRStatus.FAILED

    def mark_reviewing(self, repo: str, pr_number: int, head_sha: str) -> None:
        pr_key = str(pr_number)
        repo_state = self._data.setdefault(repo, {})
        existing = repo_state.get(pr_key)
        now = datetime.now(timezone.utc).isoformat()

        repo_state[pr_key] = PRState(
            status=PRStatus.REVIEWING,
            first_seen=existing.first_seen if existing else now,
            head_sha=head_sha,
            pr_url=f"https://github.com/{repo}/pull/{pr_number}",
        )
        self._save()

    def mark_pending_approval(
        self, repo: str, pr_number: int, result_file: str,
    ) -> None:
        pr_key = str(pr_number)
        entry = self._data[repo][pr_key]
        entry.status = PRStatus.PENDING_APPROVAL
        entry.reviewed_at = datetime.now(timezone.utc).isoformat()
        entry.result_file = result_file
        self._save()

    def mark_posted(self, repo: str, pr_number: int) -> None:
        pr_key = str(pr_number)
        entry = self._data[repo][pr_key]
        entry.status = PRStatus.POSTED
        entry.reviewed_at = datetime.now(timezone.utc).isoformat()
        entry.result_file = None
        self._save()

    def mark_approved(self, repo: str, pr_number: int) -> None:
        pr_key = str(pr_number)
        entry = self._data[repo][pr_key]
        entry.status = PRStatus.APPROVED
        entry.result_file = None
        self._save()

    def mark_skipped(self, repo: str, pr_number: int) -> None:
        pr_key = str(pr_number)
        entry = self._data[repo][pr_key]
        entry.status = PRStatus.SKIPPED
        entry.result_file = None
        self._save()

    def mark_failed(self, repo: str, pr_number: int) -> None:
        pr_key = str(pr_number)
        entry = self._data[repo][pr_key]
        entry.status = PRStatus.FAILED
        entry.reviewed_at = datetime.now(timezone.utc).isoformat()
        self._save()

    def get_entry(self, repo: str, pr_number: int) -> PRState | None:
        return self._data.get(repo, {}).get(str(pr_number))

    def get_pending_approvals(self) -> list[tuple[str, int, PRState]]:
        """Return all entries with PENDING_APPROVAL status."""
        results = []
        for repo, prs in self._data.items():
            for pr_num, entry in prs.items():
                if entry.status == PRStatus.PENDING_APPROVAL:
                    results.append((repo, int(pr_num), entry))
        return results
