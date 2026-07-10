"""Tests for the triage phase."""

import json

import pytest

from pr_deep_review_bot.pipeline.triage import _build_diff_summary, _fallback_triage, run_triage
from pr_deep_review_bot.types import PRData


class TestRunTriage:
    @pytest.mark.asyncio
    async def test_successful_triage(self, sample_pr_data, mock_run_agent):
        """Test triage with valid JSON response from agent."""
        mock_run_agent.return_value = {
            "result": '```json\n{\n  "complexity": 7,\n  "file_classifications": [\n    {"path": "src/middleware/auth.py", "risk": "high", "reason": "new auth logic"},\n    {"path": "package-lock.json", "risk": "skip", "reason": "lockfile"}\n  ],\n  "specialists_to_run": ["security", "cross_file"],\n  "summary": "Adds JWT auth"\n}\n```',
            "tools_used": [],
            "error": None,
        }

        # Patch run_agent at the module where it's imported
        import pr_deep_review_bot.pipeline.triage as triage_mod
        original = triage_mod.run_agent
        triage_mod.run_agent = mock_run_agent

        try:
            result = await run_triage(sample_pr_data)
            assert result.complexity == 7
            assert len(result.file_classifications) == 2
            assert "security" in result.specialists_to_run
        finally:
            triage_mod.run_agent = original

    @pytest.mark.asyncio
    async def test_triage_agent_error_falls_back(self, sample_pr_data, mock_run_agent):
        """Test fallback when agent returns an error."""
        mock_run_agent.return_value = {
            "result": "",
            "tools_used": [],
            "error": "timeout",
        }

        import pr_deep_review_bot.pipeline.triage as triage_mod
        original = triage_mod.run_agent
        triage_mod.run_agent = mock_run_agent

        try:
            result = await run_triage(sample_pr_data)
            # Should use fallback: all specialists, complexity 5
            assert result.complexity == 5
            assert len(result.specialists_to_run) == 5
            assert result.summary == "Triage failed, running all specialists as fallback."
        finally:
            triage_mod.run_agent = original

    @pytest.mark.asyncio
    async def test_triage_invalid_json_falls_back(self, sample_pr_data, mock_run_agent):
        """Test fallback when agent returns non-JSON."""
        mock_run_agent.return_value = {
            "result": "I couldn't parse the PR diff properly.",
            "tools_used": [],
            "error": None,
        }

        import pr_deep_review_bot.pipeline.triage as triage_mod
        original = triage_mod.run_agent
        triage_mod.run_agent = mock_run_agent

        try:
            result = await run_triage(sample_pr_data)
            assert result.complexity == 5
        finally:
            triage_mod.run_agent = original


class TestFallbackTriage:
    def test_fallback_classifies_all_files(self, sample_pr_data):
        result = _fallback_triage(sample_pr_data)
        assert result.complexity == 5
        assert len(result.file_classifications) == len(sample_pr_data.files)
        assert all(f.risk == "medium" for f in result.file_classifications)

    def test_fallback_runs_all_specialists(self, sample_pr_data):
        result = _fallback_triage(sample_pr_data)
        assert set(result.specialists_to_run) == {"cross_file", "security", "architecture", "test_gaps", "dependencies"}


class TestBuildDiffSummary:
    def test_truncates_long_patches(self, sample_pr_data):
        summary = _build_diff_summary(sample_pr_data)
        assert len(summary) <= 4100  # 4000 + " ... (truncated)" buffer

    def test_handles_binary_files(self):
        pr = PRData(
            owner="o", repo="r", number=1, title="t", body="", author="a",
            base_branch="main", head_branch="feat", additions=0, deletions=0,
            changed_files=1, files=[{"path": "image.png", "patch": None}],
            diff="",
        )
        summary = _build_diff_summary(pr)
        assert "(binary or no diff)" in summary
