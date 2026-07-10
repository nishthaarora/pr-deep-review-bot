"""Fetch PR data via gh CLI commands."""

import json
import logging
import subprocess

from pr_deep_review_bot.types import PRData, PRFile

log = logging.getLogger(__name__)


def fetch_pr_data(repo: str, pr_number: int) -> PRData:
    """Fetch PR metadata and diff from GitHub using gh CLI.

    Args:
        repo: Repository in owner/repo format.
        pr_number: Pull request number.

    Returns:
        PRData with metadata and file patches.

    Raises:
        RuntimeError: If the gh CLI call fails.
    """
    owner, name = repo.split("/")

    log.info(f"Fetching PR data for {repo}#{pr_number}")

    # Fetch PR metadata via gh pr view
    try:
        result = subprocess.run(
            [
                "gh", "pr", "view", str(pr_number),
                "--repo", repo,
                "--json", "title,body,author,baseRefName,headRefName,additions,deletions,changedFiles,files",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        log.error(f"gh pr view failed: {e.stderr}")
        raise RuntimeError(f"Failed to fetch PR data: {e.stderr}") from e

    pr = json.loads(result.stdout)

    # Fetch the full diff via gh pr diff
    diff = _fetch_diff(repo, pr_number)

    # Parse per-file patches from the unified diff
    file_patches = _parse_patches_from_diff(diff)

    files = [
        PRFile(path=f["path"], patch=file_patches.get(f["path"]))
        for f in pr.get("files", [])
    ]

    return PRData(
        owner=owner,
        repo=name,
        number=pr_number,
        title=pr.get("title", ""),
        body=pr.get("body", "") or "",
        author=pr.get("author", {}).get("login", "unknown"),
        base_branch=pr.get("baseRefName", "main"),
        head_branch=pr.get("headRefName", ""),
        additions=pr.get("additions", 0),
        deletions=pr.get("deletions", 0),
        changed_files=pr.get("changedFiles", 0),
        files=files,
        diff=diff,
    )


def _parse_patches_from_diff(diff: str) -> dict[str, str]:
    """Parse a unified diff into per-file patches keyed by file path."""
    patches: dict[str, str] = {}
    if not diff:
        return patches

    # Split on "diff --git" boundaries
    chunks = diff.split("diff --git ")
    for chunk in chunks[1:]:  # skip empty first element
        lines = chunk.split("\n")
        # First line: "a/path/to/file b/path/to/file"
        parts = lines[0].split(" b/")
        if len(parts) >= 2:
            path = parts[-1].strip()
            # Find the start of the actual patch (from @@ onwards)
            patch_lines = []
            for line in lines[1:]:
                if line.startswith("@@") or patch_lines:
                    patch_lines.append(line)
            if patch_lines:
                patches[path] = "\n".join(patch_lines)

    return patches


def _fetch_diff(repo: str, pr_number: int) -> str:
    """Fetch the full unified diff via gh pr diff."""
    try:
        result = subprocess.run(
            ["gh", "pr", "diff", str(pr_number), "--repo", repo],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout
    except subprocess.CalledProcessError as e:
        log.warning(f"Failed to fetch diff: {e.stderr}")
        return ""
