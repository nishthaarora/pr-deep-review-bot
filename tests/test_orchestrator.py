"""Tests for the pipeline orchestrator."""

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pr_deep_review_bot.pipeline.orchestrator import SPECIALISTS, run_pipeline
from pr_deep_review_bot.types import (
    FileClassification,
    Finding,
    FindingCategory,
    ReviewStats,
    Severity,
    SynthesisResult,
    TriageResult,
)


@pytest.fixture
def low_complexity_triage():
    return TriageResult(
        complexity=1,
        file_classifications=[
            FileClassification(path="README.md", risk="skip", reason="docs"),
        ],
        specialists_to_run=[],
        summary="Trivial docs change",
    )


@pytest.fixture
def medium_complexity_triage():
    return TriageResult(
        complexity=6,
        file_classifications=[
            FileClassification(path="src/auth.py", risk="high", reason="auth logic"),
        ],
        specialists_to_run=["security", "cross_file"],
        summary="Auth changes",
    )


class TestShortCircuit:
    @pytest.mark.asyncio
    async def test_short_circuits_low_complexity(self, sample_pr_data, low_complexity_triage):
        """Pipeline should short-circuit when complexity <= threshold and no logic changes."""
        # Override the diff to be purely trivial (no logic changes)
        sample_pr_data.diff = (
            "diff --git a/README.md b/README.md\n"
            "--- a/README.md\n"
            "+++ b/README.md\n"
            "@@ -1 +1 @@\n"
            "-# Old Title\n"
            "+# New Title\n"
        )
        with (
            patch("pr_deep_review_bot.pipeline.orchestrator.fetch_pr_data", return_value=sample_pr_data),
            patch("pr_deep_review_bot.pipeline.orchestrator.fetch_existing_comments", return_value=[]),
            patch("pr_deep_review_bot.pipeline.orchestrator.run_triage", new_callable=AsyncMock, return_value=low_complexity_triage),
            patch("pr_deep_review_bot.pipeline.orchestrator.save_metrics"),
        ):
            result = await run_pipeline("org/repo", 1, dry_run=True)
            assert result.stats.short_circuited is True
            assert result.findings == []
            assert result.stats.total_findings_raw == 0

    @pytest.mark.asyncio
    async def test_overrides_short_circuit_when_logic_changes(self, sample_pr_data, low_complexity_triage):
        """Pipeline should NOT short-circuit when diff has logic changes, even if triage says low complexity."""
        # sample_pr_data has a diff with if/return/try — should override short-circuit
        with (
            patch("pr_deep_review_bot.pipeline.orchestrator.fetch_pr_data", return_value=sample_pr_data),
            patch("pr_deep_review_bot.pipeline.orchestrator.fetch_existing_comments", return_value=[]),
            patch("pr_deep_review_bot.pipeline.orchestrator.run_triage", new_callable=AsyncMock, return_value=low_complexity_triage),
            patch("pr_deep_review_bot.pipeline.orchestrator.save_metrics"),
        ):
            result = await run_pipeline("org/repo", 1, dry_run=True)
            assert result.stats.short_circuited is False


class TestSpecialistDispatch:
    @pytest.mark.asyncio
    async def test_runs_recommended_specialists(self, sample_pr_data, medium_complexity_triage):
        """Pipeline should run only triage-recommended specialists."""
        mock_finding = Finding(
            category=FindingCategory.SECURITY,
            severity=Severity.HIGH,
            confidence=90,
            file="src/auth.py",
            line=10,
            title="Test finding",
            body="Test body",
            specialist="security",
        )

        # Mock each specialist's analyze method
        security_mock = AsyncMock(return_value=[mock_finding])
        cross_file_mock = AsyncMock(return_value=[])

        with (
            patch("pr_deep_review_bot.pipeline.orchestrator.fetch_pr_data", return_value=sample_pr_data),
            patch("pr_deep_review_bot.pipeline.orchestrator.fetch_existing_comments", return_value=[]),
            patch("pr_deep_review_bot.pipeline.orchestrator.run_triage", new_callable=AsyncMock, return_value=medium_complexity_triage),
            patch("pr_deep_review_bot.pipeline.orchestrator.run_synthesis", new_callable=AsyncMock) as mock_synthesis,
            patch("pr_deep_review_bot.pipeline.orchestrator.save_metrics"),
            patch("pr_deep_review_bot.pipeline.orchestrator._ensure_repo", return_value="/tmp/fake-repo"),
            patch.object(SPECIALISTS["security"], "analyze", security_mock),
            patch.object(SPECIALISTS["cross_file"], "analyze", cross_file_mock),
        ):
            mock_synthesis.return_value = SynthesisResult(
                findings=[mock_finding],
                summary="Test summary",
                stats=ReviewStats(
                    pr="org/repo#1",
                    total_findings_raw=1,
                    total_findings_posted=1,
                    filtered_by_threshold=0,
                    filtered_by_dedup=0,
                    specialists_run=["security", "cross_file"],
                    triage_complexity=6,
                ),
            )

            result = await run_pipeline("org/repo", 1, dry_run=True)

            security_mock.assert_called_once()
            cross_file_mock.assert_called_once()
            assert result.stats.total_findings_posted == 1


class TestSpecialistRegistry:
    def test_all_specialists_registered(self):
        expected = {"cross_file", "security", "architecture", "test_gaps", "dependencies", "schema"}
        assert set(SPECIALISTS.keys()) == expected

    def test_tool_using_specialists(self):
        tool_users = {name for name, s in SPECIALISTS.items() if s.uses_tools}
        assert tool_users == {"cross_file", "architecture", "test_gaps", "schema"}

    def test_diff_only_specialists(self):
        diff_only = {name for name, s in SPECIALISTS.items() if not s.uses_tools}
        assert diff_only == {"security", "dependencies"}
