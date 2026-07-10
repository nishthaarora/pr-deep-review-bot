"""Post review findings to a GitHub PR via gh api."""

import json
import logging
import subprocess

from pr_deep_review_bot.types import Finding, SynthesisResult

log = logging.getLogger(__name__)


def post_review(repo: str, pr_number: int, synthesis: SynthesisResult) -> bool:
    """Post a PR review with inline comments via gh api.

    Creates a single review with:
    - Inline comments for findings that have a file + line
    - The synthesis summary as the review body
    - Findings without a line go in the review body

    Args:
        repo: Repository in owner/repo format.
        pr_number: Pull request number.
        synthesis: The synthesis result with findings and summary.

    Returns:
        True if the review was posted successfully, False otherwise.
    """
    if not synthesis.findings:
        log.info("No findings to post")
        return True

    inline_comments = []
    body_findings: list[Finding] = []

    for finding in synthesis.findings:
        if finding.line:
            comment_body = _format_inline_comment(finding)
            inline_comments.append({
                "path": finding.file,
                "line": finding.line,
                "side": "RIGHT",
                "body": comment_body,
            })
        else:
            body_findings.append(finding)

    # Build the review body
    body_parts = [synthesis.summary]

    if body_findings:
        body_parts.append("")
        for f in body_findings:
            body_parts.append(f"- **{f.title}** (`{f.file}`) — {f.body[:300]}")
            if f.suggestion:
                body_parts.append(f"  - Suggestion: {f.suggestion}")

    review_body = "\n".join(body_parts)

    # Build the review payload
    payload: dict = {
        "body": review_body,
        "event": "COMMENT",
    }
    if inline_comments:
        payload["comments"] = inline_comments

    payload_json = json.dumps(payload)

    try:
        subprocess.run(
            [
                "gh", "api",
                f"repos/{repo}/pulls/{pr_number}/reviews",
                "--method", "POST",
                "--input", "-",
            ],
            input=payload_json,
            capture_output=True,
            text=True,
            check=True,
        )
        log.info(
            f"Posted review with {len(inline_comments)} inline comments "
            f"and {len(body_findings)} body findings"
        )
        return True
    except subprocess.CalledProcessError as e:
        log.error(f"Failed to post review: {e.stderr}")
        # Fall back to posting as a simple comment
        return _post_fallback_comment(repo, pr_number, review_body)


def approve_pr(repo: str, pr_number: int, body: str | None = None) -> bool:
    """Submit an APPROVE review on the PR via gh api.

    Used for small/clean PRs with no findings.
    """
    payload = json.dumps({
        "body": body or "**Deep Review** — Clean PR, no findings. Auto-approved.",
        "event": "APPROVE",
    })
    try:
        subprocess.run(
            [
                "gh", "api",
                f"repos/{repo}/pulls/{pr_number}/reviews",
                "--method", "POST",
                "--input", "-",
            ],
            input=payload,
            capture_output=True,
            text=True,
            check=True,
        )
        log.info(f"Approved {repo}#{pr_number} on GitHub")
        return True
    except subprocess.CalledProcessError as e:
        log.error(f"Failed to approve PR: {e.stderr}")
        return False


def _format_inline_comment(finding: Finding) -> str:
    """Format a finding as an inline comment body."""
    parts = [
        f"**{finding.title}**",
        "",
        finding.body,
    ]
    if finding.suggestion:
        parts.extend(["", f"**Suggestion:** {finding.suggestion}"])
    return "\n".join(parts)


def _severity_icon(severity: str) -> str:
    return {
        "critical": "\U0001f534",
        "high": "\U0001f7e0",
        "medium": "\U0001f7e1",
        "low": "\U0001f535",
        "info": "\u26aa",
    }.get(severity, "\u26aa")


def _post_fallback_comment(repo: str, pr_number: int, body: str) -> bool:
    """Post as a regular issue comment if the review API fails."""
    try:
        payload = json.dumps({"body": body})
        subprocess.run(
            [
                "gh", "api",
                f"repos/{repo}/issues/{pr_number}/comments",
                "--method", "POST",
                "--input", "-",
            ],
            input=payload,
            capture_output=True,
            text=True,
            check=True,
        )
        log.info("Posted fallback comment")
        return True
    except subprocess.CalledProcessError as e:
        log.error(f"Failed to post fallback comment: {e.stderr}")
        return False
