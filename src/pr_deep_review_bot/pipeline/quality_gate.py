"""Quality gate — filters out vague or incomplete findings before synthesis."""

import logging
import re

from pr_deep_review_bot.types import Finding, FindingCategory

log = logging.getLogger(__name__)

# Required evidence fields for test-gap findings
_TEST_GAP_REQUIRED_FIELDS = {"changed_function", "searched_paths", "missing_scenario"}

# Minimum word counts for quality
_MIN_TITLE_WORDS = 5
_MIN_BODY_WORDS = 10


def run_quality_gate(findings: list[Finding]) -> list[Finding]:
    """Filter findings that don't meet quality standards.

    Drops:
    - Test-gap findings missing required evidence fields (searched_paths, missing_scenario)
    - Findings with vague titles (< 5 words) or vague bodies (< 10 words)
    - Near-duplicate findings (same file + overlapping title keywords)

    Args:
        findings: Raw findings from all specialists.

    Returns:
        Filtered findings that pass quality checks.
    """
    original_count = len(findings)

    # Step 1: Drop test-gap findings missing evidence
    findings = _filter_test_gap_evidence(findings)

    # Step 2: Drop findings without structured evidence
    findings = _filter_missing_evidence(findings)

    # Step 3: Drop vague findings
    findings = _filter_vague_findings(findings)

    # Step 4: Deduplicate near-duplicates
    findings = _deduplicate_near_duplicates(findings)

    dropped = original_count - len(findings)
    if dropped:
        log.info(f"Quality gate dropped {dropped}/{original_count} findings")

    return findings


def _filter_test_gap_evidence(findings: list[Finding]) -> list[Finding]:
    """Drop test-gap findings that lack required evidence fields."""
    result = []
    for f in findings:
        if f.category == FindingCategory.TEST_GAP:
            # Check if the body/suggestion contain evidence markers
            # The specialist embeds these in the JSON, but they get mapped to
            # body/suggestion/title in the Finding model. We check the text
            # for evidence of searched paths and scenarios.
            has_searched = (
                "searched" in f.body.lower()
                or "test" in f.body.lower()
                and "/" in f.body  # path-like reference
            )
            has_scenario = (
                f.suggestion is not None
                and len(f.suggestion) >= 20
                and any(kw in f.suggestion.lower() for kw in ["given", "when", "then", "/"])
            )

            if not has_searched:
                log.info(f"Quality gate: dropped test-gap '{f.title}' — no searched paths evidence")
                continue
            if not has_scenario:
                log.info(f"Quality gate: dropped test-gap '{f.title}' — no concrete scenario in suggestion")
                continue

        result.append(f)
    return result


_DETERMINISTIC_SPECIALISTS = {"snyk_sca", "snyk_code", "peer_dep_check"}


def _filter_missing_evidence(findings: list[Finding]) -> list[Finding]:
    """Drop LLM-produced findings that lack structured evidence.

    Every LLM finding must have an `evidence` object with at least one of:
    - `affected_file`: a source file (not manifest) impacted by the issue
    - `why`: a concrete one-sentence explanation of the impact

    Deterministic findings (Snyk, peer dep check) are always kept — they're
    evidence-based by nature and don't produce the evidence field.
    """
    result = []
    for f in findings:
        # Deterministic findings are evidence-based — always keep
        if f.specialist in _DETERMINISTIC_SPECIALISTS:
            result.append(f)
            continue

        # Check for structured evidence
        if not f.evidence:
            log.info(f"Quality gate: dropped '{f.title}' from {f.specialist} — no evidence object")
            continue

        has_affected_file = bool(f.evidence.affected_file and f.evidence.affected_file.strip())
        has_why = bool(f.evidence.why and len(f.evidence.why.strip()) >= 10)

        if not has_affected_file and not has_why:
            log.info(f"Quality gate: dropped '{f.title}' from {f.specialist} — evidence empty (no affected_file or why)")
            continue

        result.append(f)
    return result


def _filter_vague_findings(findings: list[Finding]) -> list[Finding]:
    """Drop findings with vague titles or bodies."""
    result = []
    for f in findings:
        title_words = len(f.title.split())
        body_words = len(f.body.split())

        if title_words < _MIN_TITLE_WORDS:
            log.info(f"Quality gate: dropped '{f.title}' — title too short ({title_words} words)")
            continue
        if body_words < _MIN_BODY_WORDS:
            log.info(f"Quality gate: dropped '{f.title}' — body too short ({body_words} words)")
            continue

        result.append(f)
    return result


def _deduplicate_near_duplicates(findings: list[Finding]) -> list[Finding]:
    """Remove near-duplicate findings based on title keyword overlap.

    Two passes:
    1. Same-file dedup (40% title keyword overlap threshold)
    2. Cross-file dedup (50% title keyword overlap threshold) — catches the same
       issue reported against different files (e.g., dependency concern in
       pyproject.toml vs poetry.lock, or path traversal in two handlers)

    Keeps the finding with highest confidence in each group.
    """
    if len(findings) <= 1:
        return findings

    # Pass 1: Same-file dedup (lower threshold — same file means higher chance of real dup)
    by_file: dict[str, list[Finding]] = {}
    for f in findings:
        by_file.setdefault(f.file, []).append(f)

    after_same_file = []
    for file_path, group in by_file.items():
        if len(group) <= 1:
            after_same_file.extend(group)
            continue

        kept: list[Finding] = []
        for f in sorted(group, key=lambda x: x.confidence, reverse=True):
            f_keywords = _title_keywords(f.title)
            is_duplicate = False
            for existing in kept:
                existing_keywords = _title_keywords(existing.title)
                overlap = f_keywords & existing_keywords
                if len(overlap) >= min(len(f_keywords), len(existing_keywords)) * 0.4:
                    log.info(
                        f"Quality gate: dropped near-duplicate '{f.title}' "
                        f"(overlaps with '{existing.title}' in {file_path})"
                    )
                    is_duplicate = True
                    break
            if not is_duplicate:
                kept.append(f)
        after_same_file.extend(kept)

    # Pass 2: Cross-file dedup (higher threshold — different files need stronger overlap)
    kept_global: list[Finding] = []
    for f in sorted(after_same_file, key=lambda x: x.confidence, reverse=True):
        f_keywords = _title_keywords(f.title)
        if len(f_keywords) < 3:
            kept_global.append(f)
            continue

        is_duplicate = False
        for existing in kept_global:
            if existing.file == f.file:
                continue  # Same-file already handled above
            existing_keywords = _title_keywords(existing.title)
            if len(existing_keywords) < 3:
                continue
            overlap = f_keywords & existing_keywords
            overlap_ratio = len(overlap) / min(len(f_keywords), len(existing_keywords))
            if overlap_ratio >= 0.5:
                log.info(
                    f"Quality gate: dropped cross-file duplicate '{f.title}' ({f.file}) "
                    f"— overlaps with '{existing.title}' ({existing.file})"
                )
                is_duplicate = True
                break
        if not is_duplicate:
            kept_global.append(f)

    return kept_global


def _title_keywords(title: str) -> set[str]:
    """Extract meaningful keywords from a title (lowercase, no stopwords)."""
    stopwords = {"a", "an", "the", "is", "in", "to", "for", "of", "and", "or", "not", "no", "with", "from", "by"}
    words = re.findall(r"[a-z_]+", title.lower())
    return {w for w in words if w not in stopwords and len(w) > 2}
