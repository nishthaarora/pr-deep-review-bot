"""Tests for the synthesis phase."""

import pytest

from pr_deep_review_bot.config import get_settings
from pr_deep_review_bot.pipeline.synthesis import (
    _deterministic_dedup,
    _generate_summary,
    _model_dedup,
    run_synthesis,
)
from pr_deep_review_bot.types import Evidence, ExistingComment, Finding, FindingCategory, Severity


class TestRunSynthesis:
    @pytest.mark.asyncio
    async def test_empty_findings(self):
        result = await run_synthesis(
            findings=[],
            existing_comments=[],
            pr_label="org/repo#1",
            specialists_run=["security"],
            triage_complexity=5,
        )
        assert result.findings == []
        assert result.stats.total_findings_raw == 0
        assert result.stats.total_findings_posted == 0

    @pytest.mark.asyncio
    async def test_threshold_filtering(self, sample_findings):
        """Findings below their category threshold should be filtered out."""
        # Add a low-confidence finding that should definitely be filtered
        low_confidence = Finding(
            category=FindingCategory.STYLE,
            severity=Severity.INFO,
            confidence=40,
            file="src/utils.py",
            line=1,
            title="Minor style issue",
            body="Inconsistent naming.",
            specialist="architecture",
        )
        findings_with_low = sample_findings + [low_confidence]

        result = await run_synthesis(
            findings=findings_with_low,
            existing_comments=[],  # No existing comments → skip dedup
            pr_label="org/repo#42",
            specialists_run=["security", "cross_file", "test_gaps"],
            triage_complexity=6,
        )
        settings = get_settings()

        # The architecture finding has confidence 70 < threshold 75 → filtered
        # The style finding with confidence 40 < threshold 90 → filtered
        for f in result.findings:
            threshold = settings.get_threshold(f.category.value)
            assert f.confidence >= threshold, f"{f.title} should have been filtered"

        assert result.stats.filtered_by_threshold > 0

    @pytest.mark.asyncio
    async def test_category_priority_sorting(self, sample_findings):
        """Findings should be sorted by (category_priority, severity)."""
        result = await run_synthesis(
            findings=sample_findings,
            existing_comments=[],
            pr_label="org/repo#42",
            specialists_run=["security"],
            triage_complexity=6,
        )
        # Category priority: security/bug=0, architecture/cross_file=1, dependency=2, test-gap/style=3
        category_priority = {
            "security": 0, "bug": 0, "architecture": 1,
            "cross_file": 1, "dependency": 2, "test-gap": 3,
            "performance": 3, "style": 3,
        }
        severity_order = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
        for i in range(len(result.findings) - 1):
            a = result.findings[i]
            b = result.findings[i + 1]
            a_key = (category_priority.get(a.category.value, 99), severity_order.get(a.severity.value, 99))
            b_key = (category_priority.get(b.category.value, 99), severity_order.get(b.severity.value, 99))
            assert a_key <= b_key, f"{a.title} should come before {b.title}"

    @pytest.mark.asyncio
    async def test_max_comments_truncation(self, sample_findings):
        """Should truncate findings to max_comments."""
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, {"DEEP_REVIEW_MAX_COMMENTS": "2"}):
            from pr_deep_review_bot.config import reset_settings
            reset_settings()
            result = await run_synthesis(
                findings=sample_findings,
                existing_comments=[],
                pr_label="org/repo#42",
                specialists_run=["security"],
                triage_complexity=6,
            )
            assert len(result.findings) <= 2


class TestModelDedup:
    @pytest.mark.asyncio
    async def test_skips_when_no_existing_comments(self, sample_findings):
        """Should skip dedup when there are no existing comments."""
        deduped, count = await _model_dedup(sample_findings, [])
        assert deduped == sample_findings
        assert count == 0

    @pytest.mark.asyncio
    async def test_skips_when_no_findings(self, sample_existing_comments):
        """Should skip dedup when there are no findings."""
        deduped, count = await _model_dedup([], sample_existing_comments)
        assert deduped == []
        assert count == 0


class TestDeterministicDedup:
    def _make_finding(self, title: str, body: str, file: str = "src/api.py", line: int | None = None) -> Finding:
        return Finding(
            category=FindingCategory.SECURITY,
            severity=Severity.HIGH,
            confidence=90,
            file=file,
            line=line,
            title=title,
            body=body,
            specialist="security",
            evidence=Evidence(affected_file=file, why="test"),
        )

    def _make_comment(self, body: str, path: str | None = "src/api.py", line: int | None = None, author: str = "reviewer1") -> ExistingComment:
        return ExistingComment(author=author, path=path, line=line, body=body)

    def test_drops_duplicate_same_file_overlapping_keywords(self):
        """Finding about same topic in same file as existing comment should be dropped."""
        finding = self._make_finding(
            title="SQL injection via string formatting in query builder",
            body="User input from request.params is interpolated directly into the SQL query.",
            file="src/api.py",
        )
        comment = self._make_comment(
            body="This SQL query is vulnerable to injection. The user input from request params is used directly in the string formatting.",
            path="src/api.py",
        )
        result, count = _deterministic_dedup([finding], [comment])
        assert count == 1
        assert len(result) == 0

    def test_drops_finding_different_file_high_overlap(self):
        """Finding about different file should be dropped if keyword overlap is very high."""
        finding = self._make_finding(
            title="SQL injection via string formatting in query builder",
            body="User input from request params is interpolated directly into the SQL query.",
            file="src/api/orders.py",
        )
        comment = self._make_comment(
            body="SQL injection vulnerability — user input from request params is interpolated directly into the SQL query string.",
            path="src/api/users.py",
        )
        result, count = _deterministic_dedup([finding], [comment])
        assert count == 1
        assert len(result) == 0

    def test_keeps_finding_different_file_low_overlap(self):
        """Finding about different file with low keyword overlap should be kept."""
        finding = self._make_finding(
            title="Missing authentication check on admin endpoint",
            body="The admin route handler has no auth middleware applied.",
            file="src/api/orders.py",
        )
        comment = self._make_comment(
            body="SQL injection vulnerability, user input used directly in query.",
            path="src/api/users.py",
        )
        result, count = _deterministic_dedup([finding], [comment])
        assert count == 0
        assert len(result) == 1

    def test_keeps_finding_no_keyword_overlap(self):
        """Finding with completely different topic should be kept."""
        finding = self._make_finding(
            title="Missing authentication check on admin endpoint",
            body="The /admin route has no authentication middleware.",
            file="src/api.py",
        )
        comment = self._make_comment(
            body="The CSS file needs to be minified for production.",
            path="src/api.py",
        )
        result, count = _deterministic_dedup([finding], [comment])
        assert count == 0
        assert len(result) == 1

    def test_general_comment_matches_any_file(self):
        """Existing general comments (no path) should match against any finding."""
        finding = self._make_finding(
            title="Hardcoded secret key in configuration module",
            body="The secret key is hardcoded instead of using environment variables.",
            file="src/config.py",
        )
        comment = self._make_comment(
            body="The secret key is hardcoded. Please use environment variables instead.",
            path=None,  # General comment
        )
        result, count = _deterministic_dedup([finding], [comment])
        assert count == 1
        assert len(result) == 0

    def test_no_existing_comments_skips(self):
        finding = self._make_finding(title="Some issue here", body="Details about the issue")
        result, count = _deterministic_dedup([finding], [])
        assert count == 0
        assert len(result) == 1

    def test_no_findings_skips(self):
        comment = self._make_comment(body="Some comment here")
        result, count = _deterministic_dedup([], [comment])
        assert count == 0
        assert len(result) == 0

    def test_mixed_keeps_and_drops(self):
        """Should drop duplicates and keep unique findings."""
        findings = [
            self._make_finding(
                title="SQL injection via string formatting in handler",
                body="User input interpolated directly into SQL query builder.",
                file="src/api.py",
            ),
            self._make_finding(
                title="Missing rate limiting on authentication endpoint",
                body="The login endpoint has no rate limiting configured.",
                file="src/api.py",
            ),
        ]
        comments = [
            self._make_comment(
                body="The SQL query here is vulnerable to injection, user input is interpolated directly.",
                path="src/api.py",
            ),
        ]
        result, count = _deterministic_dedup(findings, comments)
        assert count == 1
        assert len(result) == 1
        assert "rate limiting" in result[0].title.lower()


class TestGenerateSummary:
    @pytest.mark.asyncio
    async def test_no_findings_summary(self):
        summary = await _generate_summary([], "org/repo#1", 0)
        assert "no significant findings" in summary

    @pytest.mark.asyncio
    async def test_findings_summary(self, sample_findings):
        summary = await _generate_summary(sample_findings[:3], "org/repo#42", 6)
        assert "3" in summary  # 3 findings
        assert "findings" in summary
