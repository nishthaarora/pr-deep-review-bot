"""Poll GitHub for open PRs via the gh CLI."""

import json
import logging
import re
import subprocess

from pydantic import BaseModel

log = logging.getLogger(__name__)


class OpenPR(BaseModel):
    number: int
    title: str
    author: str
    head_sha: str
    head_ref: str
    base_ref: str = "main"
    changed_files: int
    is_draft: bool
    created_at: str = ""


def list_open_prs(repo: str) -> list[OpenPR]:
    """Fetch open PRs for a repo using gh pr list."""
    try:
        result = subprocess.run(
            [
                "gh", "pr", "list",
                "--repo", repo,
                "--state", "open",
                "--json", "number,title,author,headRefOid,headRefName,baseRefName,changedFiles,isDraft,createdAt",
                "--limit", "50",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        log.error(f"Failed to list PRs for {repo}: {e.stderr}")
        return []

    try:
        raw = json.loads(result.stdout)
    except json.JSONDecodeError:
        log.error(f"Invalid JSON from gh pr list for {repo}")
        return []

    prs = []
    for item in raw:
        author = item.get("author", {})
        author_login = author.get("login", "") if isinstance(author, dict) else str(author)
        prs.append(OpenPR(
            number=item["number"],
            title=item.get("title", ""),
            author=author_login,
            head_sha=item.get("headRefOid", ""),
            head_ref=item.get("headRefName", ""),
            base_ref=item.get("baseRefName", "main"),
            changed_files=item.get("changedFiles", 0),
            is_draft=item.get("isDraft", False),
            created_at=item.get("createdAt", ""),
        ))
    # Newest PRs first (by creation date, falling back to PR number)
    prs.sort(key=lambda p: (p.created_at, p.number), reverse=True)
    return prs


# Branch prefixes and title patterns created by bots (Snyk, dependabot, etc.)
# that may not use a [bot] author account.
_BOT_BRANCH_PATTERNS = re.compile(
    r"^(snyk-fix-|snyk-upgrade-|dependabot/|renovate/)", re.IGNORECASE,
)
_BOT_TITLE_PATTERNS = re.compile(
    r"^\[(Snyk|Dependabot|Renovate)\]\s", re.IGNORECASE,
)

# PRs targeting these base branches are deployment/release merges, not feature work.
_IGNORED_BASE_BRANCHES = {"production", "staging"}


def filter_prs(
    prs: list[OpenPR],
    *,
    ignore_authors: list[str] | None = None,
    allowed_authors: list[str] | None = None,
    ignore_drafts: bool = True,
    min_changed_files: int = 0,
) -> list[OpenPR]:
    """Filter PRs based on configured rules.

    If allowed_authors is set, only PRs from those authors are kept
    (allowlist takes priority over ignore_authors).
    """
    ignore_authors = ignore_authors or []
    ignore_authors_lower = [a.lower() for a in ignore_authors]
    allowed_authors_lower = [a.lower() for a in allowed_authors] if allowed_authors else []

    result = []
    for pr in prs:
        if ignore_drafts and pr.is_draft:
            log.debug(f"Skipping draft PR #{pr.number}: {pr.title}")
            continue
        if allowed_authors_lower and pr.author.lower() not in allowed_authors_lower:
            log.debug(f"Skipping PR #{pr.number} by non-allowed author {pr.author}")
            continue
        if pr.author.lower() in ignore_authors_lower:
            log.debug(f"Skipping PR #{pr.number} by ignored author {pr.author}")
            continue
        if _BOT_BRANCH_PATTERNS.search(pr.head_ref):
            log.debug(f"Skipping bot PR #{pr.number}: branch {pr.head_ref}")
            continue
        if _BOT_TITLE_PATTERNS.search(pr.title):
            log.debug(f"Skipping bot PR #{pr.number}: title {pr.title}")
            continue
        if pr.base_ref.lower() in _IGNORED_BASE_BRANCHES:
            log.debug(f"Skipping PR #{pr.number}: base branch {pr.base_ref}")
            continue
        if min_changed_files and pr.changed_files < min_changed_files:
            log.debug(
                f"Skipping PR #{pr.number}: {pr.changed_files} files "
                f"< min {min_changed_files}"
            )
            continue
        result.append(pr)
    return result
