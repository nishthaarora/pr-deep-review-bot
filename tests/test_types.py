"""Tests for core data models."""

import pytest
from pydantic import ValidationError

from pr_deep_review_bot.types import (
    FileClassification,
    Finding,
    FindingCategory,
    PRData,
    ReviewStats,
    Severity,
    SynthesisResult,
    TriageResult,
)


class TestSeverity:
    def test_all_values(self):
        assert Severity("critical") == Severity.CRITICAL
        assert Severity("high") == Severity.HIGH
        assert Severity("medium") == Severity.MEDIUM
        assert Severity("low") == Severity.LOW
        assert Severity("info") == Severity.INFO

    def test_invalid_value(self):
        with pytest.raises(ValueError):
            Severity("unknown")


class TestFindingCategory:
    def test_all_values(self):
        assert FindingCategory("security") == FindingCategory.SECURITY
        assert FindingCategory("bug") == FindingCategory.BUG
        assert FindingCategory("test-gap") == FindingCategory.TEST_GAP
        assert FindingCategory("dependency") == FindingCategory.DEPENDENCY
        assert FindingCategory("architecture") == FindingCategory.ARCHITECTURE
        assert FindingCategory("performance") == FindingCategory.PERFORMANCE
        assert FindingCategory("style") == FindingCategory.STYLE


class TestFinding:
    def test_valid_finding(self):
        f = Finding(
            category=FindingCategory.SECURITY,
            severity=Severity.HIGH,
            confidence=85,
            file="src/api.py",
            line=10,
            title="SQL injection",
            body="User input is interpolated into SQL query.",
            suggestion="Use parameterized queries.",
            specialist="security",
        )
        assert f.confidence == 85
        assert f.line == 10

    def test_optional_fields(self):
        f = Finding(
            category=FindingCategory.BUG,
            severity=Severity.MEDIUM,
            confidence=70,
            file="src/foo.py",
            title="Bug",
            body="Description",
            specialist="cross_file",
        )
        assert f.line is None
        assert f.suggestion is None

    def test_confidence_bounds(self):
        with pytest.raises(ValidationError):
            Finding(
                category=FindingCategory.BUG,
                severity=Severity.LOW,
                confidence=101,
                file="f.py",
                title="t",
                body="b",
                specialist="s",
            )

        with pytest.raises(ValidationError):
            Finding(
                category=FindingCategory.BUG,
                severity=Severity.LOW,
                confidence=-1,
                file="f.py",
                title="t",
                body="b",
                specialist="s",
            )


class TestTriageResult:
    def test_complexity_bounds(self):
        with pytest.raises(ValidationError):
            TriageResult(
                complexity=0,
                file_classifications=[],
                specialists_to_run=[],
                summary="test",
            )

        with pytest.raises(ValidationError):
            TriageResult(
                complexity=11,
                file_classifications=[],
                specialists_to_run=[],
                summary="test",
            )

    def test_valid_triage(self, sample_triage):
        assert sample_triage.complexity == 6
        assert len(sample_triage.file_classifications) == 6
        assert "security" in sample_triage.specialists_to_run


class TestReviewStats:
    def test_defaults(self):
        stats = ReviewStats(
            pr="org/repo#1",
            total_findings_raw=10,
            total_findings_posted=5,
            filtered_by_threshold=3,
            filtered_by_dedup=2,
            specialists_run=["security"],
            triage_complexity=5,
        )
        assert stats.short_circuited is False
