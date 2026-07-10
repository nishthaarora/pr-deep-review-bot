"""Phase 3: Synthesis — dedup, threshold, format (haiku for dedup, Python for filtering)."""

import logging
import re

from pr_deep_review_bot.agents.sdk_client import extract_json_from_response, run_agent
from pr_deep_review_bot.config import get_settings
from pr_deep_review_bot.prompts.loader import load_prompt
from pr_deep_review_bot.types import (
    ExistingComment,
    FileClassification,
    Finding,
    FindingCategory,
    ReviewStats,
    SynthesisResult,
)

log = logging.getLogger(__name__)

# Severity sort order (higher = more severe = shown first)
_SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}

# Category priority (lower = higher priority = shown first)
_CATEGORY_PRIORITY = {
    "security": 0,
    "bug": 0,
    "architecture": 1,
    "cross_file": 1,
    "dependency": 2,
    "test-gap": 3,
    "performance": 3,
    "style": 3,
}

# Maximum number of test-gap findings to keep per review
_MAX_TEST_GAP_FINDINGS = 2


async def run_synthesis(
    findings: list[Finding],
    existing_comments: list[ExistingComment],
    pr_label: str,
    specialists_run: list[str],
    triage_complexity: int,
    file_classifications: list[FileClassification] | None = None,
) -> SynthesisResult:
    """Run the synthesis phase: dedup, threshold, sort, and generate summary.

    Steps:
    1. Model deduplicates findings and removes already-covered ones (haiku).
    2. Python applies per-category confidence thresholds.
    3. Risk-weighted test-gap suppression.
    4. Python sorts by (severity, category_priority).
    5. Cap test-gap findings to max 2.
    6. Python truncates to max_comments.
    7. Model generates summary markdown (haiku).

    Args:
        findings: Raw findings from all specialists.
        existing_comments: Comments already on the PR.
        pr_label: PR identifier like "owner/repo#123".
        specialists_run: List of specialist names that ran.
        triage_complexity: Complexity score from triage.
        file_classifications: File risk classifications from triage (for risk-weighted suppression).

    Returns:
        SynthesisResult with filtered findings and summary.
    """
    settings = get_settings()
    total_raw = len(findings)

    # Step 1a: Deterministic dedup — drop findings with keyword overlap against existing comments
    deduped, deterministic_dedup_count = _deterministic_dedup(findings, existing_comments)

    # Step 1b: Model-based dedup for remaining findings
    deduped, model_dedup_count = await _model_dedup(deduped, existing_comments)

    dedup_count = deterministic_dedup_count + model_dedup_count

    # Step 2: Apply confidence thresholds per category
    thresholded = []
    threshold_count = 0
    for f in deduped:
        threshold = settings.get_threshold(f.category.value)
        if f.confidence >= threshold:
            thresholded.append(f)
        else:
            threshold_count += 1
            log.info(f"Filtered: {f.title} ({f.category.value}: confidence {f.confidence} < threshold {threshold})")

    # Step 3: Risk-weighted test-gap suppression
    if file_classifications:
        thresholded = _suppress_low_risk_test_gaps(thresholded, file_classifications)

    # Step 4: Sort by (severity, category_priority)
    thresholded.sort(key=lambda f: (
        _CATEGORY_PRIORITY.get(f.category.value, 99),
        _SEVERITY_ORDER.get(f.severity.value, 99),
    ))

    # Step 5: Cap test-gap findings
    thresholded = _cap_test_gap_findings(thresholded)

    # Step 6: Truncate to max_comments
    truncated = thresholded[: settings.max_comments]

    # Step 7: Generate summary markdown
    summary = await _generate_summary(truncated, pr_label, total_raw)

    stats = ReviewStats(
        pr=pr_label,
        total_findings_raw=total_raw,
        total_findings_posted=len(truncated),
        filtered_by_threshold=threshold_count,
        filtered_by_dedup=dedup_count,
        specialists_run=specialists_run,
        triage_complexity=triage_complexity,
    )

    return SynthesisResult(findings=truncated, summary=summary, stats=stats)


def _suppress_low_risk_test_gaps(
    findings: list[Finding],
    file_classifications: list[FileClassification],
) -> list[Finding]:
    """Auto-suppress test-gap findings for low-risk files unless severity is high/critical."""
    risk_by_file = {fc.path: fc.risk for fc in file_classifications}

    result = []
    for f in findings:
        if f.category == FindingCategory.TEST_GAP:
            file_risk = risk_by_file.get(f.file, "medium")
            if file_risk in ("low", "skip") and f.severity.value not in ("high", "critical"):
                log.info(
                    f"Suppressed test-gap '{f.title}' — file risk is '{file_risk}' and severity is '{f.severity.value}'"
                )
                continue
        result.append(f)
    return result


def _cap_test_gap_findings(findings: list[Finding]) -> list[Finding]:
    """Keep only the top N test-gap findings by confidence. Preserves sort order."""
    test_gap_count = 0
    result = []
    for f in findings:
        if f.category == FindingCategory.TEST_GAP:
            test_gap_count += 1
            if test_gap_count > _MAX_TEST_GAP_FINDINGS:
                log.info(f"Capped test-gap finding: '{f.title}' (over limit of {_MAX_TEST_GAP_FINDINGS})")
                continue
        result.append(f)
    return result


def _deterministic_dedup(
    findings: list[Finding],
    existing_comments: list[ExistingComment],
) -> tuple[list[Finding], int]:
    """Drop findings that have significant keyword overlap with existing comments.

    A finding is considered a duplicate if an existing comment shares enough
    meaningful keywords — regardless of which file the comment is on.
    The primary signal is text/keyword similarity, not file matching.

    Thresholds:
    - Same file (or general comment): 30% keyword overlap → duplicate
    - Different file: 40% keyword overlap → duplicate (higher bar since different context)
    """
    if not existing_comments or not findings:
        return findings, 0

    # Pre-compute keyword sets for all existing comments
    comment_keywords: list[tuple[ExistingComment, set[str]]] = [
        (c, _extract_keywords(c.body))
        for c in existing_comments
    ]

    result = []
    removed = 0
    for f in findings:
        # Include title, body, AND suggestion for broader keyword coverage
        finding_text = f"{f.title} {f.body}"
        if f.suggestion:
            finding_text += f" {f.suggestion}"
        finding_keywords = _extract_keywords(finding_text)
        if len(finding_keywords) < 3:
            # Too few keywords to compare meaningfully
            result.append(f)
            continue

        is_dup = False
        for c, c_kws in comment_keywords:
            if len(c_kws) < 2:
                continue

            # Keyword overlap
            overlap = finding_keywords & c_kws
            min_keywords = min(len(finding_keywords), len(c_kws))
            overlap_ratio = len(overlap) / min_keywords

            # Lower threshold if same file or general comment — higher if different file
            same_file = c.path is None or c.path == f.file
            threshold = 0.30 if same_file else 0.40

            if overlap_ratio >= threshold:
                log.info(
                    f"Deterministic dedup: dropped '{f.title}' — "
                    f"{overlap_ratio:.0%} keyword overlap with comment by {c.author} "
                    f"on {c.path or '(general)'} "
                    f"(shared: {', '.join(sorted(overlap)[:5])})"
                )
                is_dup = True
                break

        if not is_dup:
            result.append(f)
        else:
            removed += 1

    if removed:
        log.info(f"Deterministic dedup removed {removed} findings already covered by existing comments")
    return result, removed


_STOPWORDS = {
    "a", "an", "the", "is", "in", "to", "for", "of", "and", "or", "not", "no",
    "with", "from", "by", "on", "at", "it", "be", "as", "this", "that", "are",
    "was", "were", "been", "has", "have", "had", "do", "does", "did", "will",
    "would", "could", "should", "may", "might", "can", "but", "if", "so",
    "than", "too", "very", "just", "about", "also", "into", "its", "here",
}


def _extract_keywords(text: str) -> set[str]:
    """Extract meaningful keywords from text (lowercase, no stopwords, min 3 chars)."""
    words = re.findall(r"[a-z][a-z0-9_]+", text.lower())
    return {w for w in words if w not in _STOPWORDS and len(w) >= 3}


async def _model_dedup(
    findings: list[Finding],
    existing_comments: list[ExistingComment],
) -> tuple[list[Finding], int]:
    """Use haiku to deduplicate findings against existing comments.

    Returns (deduped_findings, count_removed).
    """
    if not existing_comments or not findings:
        return findings, 0

    settings = get_settings()

    existing_summary = "\n".join(
        f"- [{c.author}] {c.path or '(general)'}:{c.line or ''} — {c.body[:300]}"
        for c in existing_comments
    )

    findings_summary = "\n".join(
        f"- [{i}] {f.file}:{f.line or ''} — {f.title}: {f.body[:200]}"
        for i, f in enumerate(findings)
    )

    system_prompt = load_prompt("system_synthesis")
    user_prompt = load_prompt(
        "user_synthesis",
        existing_comments=existing_summary,
        findings=findings_summary,
    )

    result = await run_agent(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        model=settings.synthesis_model,
        allowed_tools=[],
        max_turns=1,
        timeout_seconds=30,
    )

    if result["error"]:
        log.warning(f"Dedup agent failed: {result['error']}, skipping dedup")
        return findings, 0

    parsed = extract_json_from_response(result["result"])
    if not parsed or "keep_indices" not in parsed:
        log.warning("Dedup agent returned no valid JSON, skipping dedup")
        return findings, 0

    keep_indices = set(parsed["keep_indices"])
    deduped = [f for i, f in enumerate(findings) if i in keep_indices]
    removed = len(findings) - len(deduped)

    log.info(f"Dedup removed {removed} findings already covered by existing comments")
    return deduped, removed


async def _generate_summary(findings: list[Finding], pr_label: str, total_raw: int) -> str:
    """Generate a review summary in markdown. Falls back to a simple template."""
    if not findings:
        return f"Reviewed {pr_label} — no significant findings."

    severity_counts: dict[str, int] = {}
    for f in findings:
        severity_counts[f.severity.value] = severity_counts.get(f.severity.value, 0) + 1

    counts = ", ".join(f"{count} {sev}" for sev, count in sorted(severity_counts.items()))

    lines = [
        f"**{len(findings)}** findings ({counts}).",
        "",
    ]

    for f in findings:
        icon = {"critical": "🔴", "high": "🟠", "medium": "🟡", "low": "🔵", "info": "⚪"}.get(f.severity.value, "⚪")
        lines.append(f"- {icon} **{f.title}** (`{f.file}`)")

    return "\n".join(lines)
