"""Fetch existing review comments on a PR for dedup."""

import json
import logging
import subprocess

from pr_deep_review_bot.types import ExistingComment

log = logging.getLogger(__name__)


def fetch_existing_comments(repo: str, pr_number: int) -> list[ExistingComment]:
    """Fetch all review comments and issue comments on a PR.

    Used to avoid duplicating findings already posted by pr-review-agent or humans.

    Args:
        repo: Repository in owner/repo format.
        pr_number: Pull request number.

    Returns:
        List of existing comments.
    """
    comments: list[ExistingComment] = []

    # Fetch review comments (inline code comments)
    comments.extend(_fetch_review_comments(repo, pr_number))

    # Fetch issue comments (top-level PR comments)
    comments.extend(_fetch_issue_comments(repo, pr_number))

    log.info(f"Found {len(comments)} existing comments on {repo}#{pr_number}")
    return comments


def _fetch_review_comments(repo: str, pr_number: int) -> list[ExistingComment]:
    """Fetch inline review comments via gh api."""
    try:
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}/pulls/{pr_number}/comments",
             "--paginate"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        log.warning(f"Failed to fetch review comments: {e.stderr}")
        return []

    items = json.loads(result.stdout)
    return [
        ExistingComment(
            author=(c.get("user") or {}).get("login", "unknown"),
            path=c.get("path"),
            line=c.get("line") or c.get("original_line"),
            body=c.get("body", ""),
        )
        for c in items
    ]


def _fetch_issue_comments(repo: str, pr_number: int) -> list[ExistingComment]:
    """Fetch top-level PR comments via gh api."""
    try:
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}/issues/{pr_number}/comments",
             "--paginate"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        log.warning(f"Failed to fetch issue comments: {e.stderr}")
        return []

    items = json.loads(result.stdout)
    return [
        ExistingComment(
            author=(c.get("user") or {}).get("login", "unknown"),
            path=None,
            line=None,
            body=c.get("body", ""),
        )
        for c in items
    ]
