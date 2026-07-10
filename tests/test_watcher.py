"""Tests for the watcher daemon modules."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from pr_deep_review_bot.types import (
    Finding,
    FindingCategory,
    ReviewStats,
    Severity,
    SynthesisResult,
)
from pr_deep_review_bot.watcher.approval import (
    approve_review,
    list_pending,
    load_pending_result,
    reject_review,
    save_pending_result,
)
from pr_deep_review_bot.watcher.poller import OpenPR, filter_prs
from pr_deep_review_bot.watcher.state import PRStatus, WatcherState


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def state_dir(tmp_path: Path) -> str:
    return str(tmp_path / "watcher")


@pytest.fixture
def state(state_dir: str) -> WatcherState:
    return WatcherState(state_dir)


@pytest.fixture
def sample_synthesis() -> SynthesisResult:
    return SynthesisResult(
        findings=[
            Finding(
                category=FindingCategory.SECURITY,
                severity=Severity.HIGH,
                confidence=85,
                file="src/auth.py",
                line=42,
                title="Hardcoded secret",
                body="The API key is hardcoded in source.",
                suggestion="Use environment variables.",
                specialist="security",
            ),
        ],
        summary="Found 1 security issue.",
        stats=ReviewStats(
            pr="owner/repo#42",
            total_findings_raw=3,
            total_findings_posted=1,
            filtered_by_threshold=1,
            filtered_by_dedup=1,
            specialists_run=["security"],
            triage_complexity=6,
        ),
    )


@pytest.fixture
def sample_prs() -> list[OpenPR]:
    return [
        OpenPR(
            number=1,
            title="Feature A",
            author="developer",
            head_sha="aaa111",
            head_ref="feature-a",
            changed_files=10,
            is_draft=False,
        ),
        OpenPR(
            number=2,
            title="Draft PR",
            author="developer",
            head_sha="bbb222",
            head_ref="draft-branch",
            changed_files=5,
            is_draft=True,
        ),
        OpenPR(
            number=3,
            title="Bot update",
            author="dependabot[bot]",
            head_sha="ccc333",
            head_ref="deps-update",
            changed_files=2,
            is_draft=False,
        ),
        OpenPR(
            number=4,
            title="Tiny fix",
            author="developer",
            head_sha="ddd444",
            head_ref="tiny-fix",
            changed_files=1,
            is_draft=False,
        ),
        OpenPR(
            number=5,
            title="[Snyk] Security upgrade immutable from 4.3.7 to 4.3.8",
            author="some-developer",
            head_sha="eee555",
            head_ref="snyk-fix-d842ff1cb72d25c221731701dbefa3c1",
            changed_files=2,
            is_draft=False,
        ),
        OpenPR(
            number=6,
            title="[Snyk] Upgrade lodash from 4.17.20 to 4.17.21",
            author="some-developer",
            head_sha="fff666",
            head_ref="snyk-upgrade-abc123",
            changed_files=1,
            is_draft=False,
        ),
    ]


# ---------------------------------------------------------------------------
# Poller: filter_prs
# ---------------------------------------------------------------------------

class TestFilterPrs:
    def test_filters_drafts(self, sample_prs: list[OpenPR]) -> None:
        result = filter_prs(sample_prs, ignore_drafts=True)
        assert all(not pr.is_draft for pr in result)
        assert len(result) == 3  # #1, #4 kept; #2 draft, #3 bot author, #5/#6 bot branch

    def test_keeps_drafts_when_disabled(self, sample_prs: list[OpenPR]) -> None:
        result = filter_prs(sample_prs, ignore_drafts=False)
        assert len(result) == 4  # #1, #3, #4 kept + #2 draft kept; #5/#6 bot branch filtered

    def test_filters_bot_authors(self, sample_prs: list[OpenPR]) -> None:
        result = filter_prs(
            sample_prs,
            ignore_authors=["dependabot[bot]"],
            ignore_drafts=False,
        )
        assert all(pr.author != "dependabot[bot]" for pr in result)
        assert len(result) == 3  # #1, #2, #4 kept; #3 bot author, #5/#6 bot branch

    def test_filters_by_min_changed_files(self, sample_prs: list[OpenPR]) -> None:
        result = filter_prs(
            sample_prs,
            ignore_drafts=False,
            min_changed_files=3,
        )
        assert all(pr.changed_files >= 3 for pr in result)
        assert len(result) == 2

    def test_combined_filters(self, sample_prs: list[OpenPR]) -> None:
        result = filter_prs(
            sample_prs,
            ignore_authors=["dependabot[bot]"],
            ignore_drafts=True,
            min_changed_files=5,
        )
        assert len(result) == 1
        assert result[0].number == 1

    def test_filters_snyk_branch(self, sample_prs: list[OpenPR]) -> None:
        result = filter_prs(sample_prs, ignore_drafts=False)
        numbers = [pr.number for pr in result]
        assert 5 not in numbers  # snyk-fix- branch
        assert 6 not in numbers  # snyk-upgrade- branch

    def test_filters_snyk_title(self) -> None:
        pr = OpenPR(
            number=99,
            title="[Snyk] Fix some vulnerability",
            author="human-dev",
            head_sha="xyz",
            head_ref="some-normal-branch",
            changed_files=3,
            is_draft=False,
        )
        result = filter_prs([pr], ignore_drafts=False)
        assert len(result) == 0

    def test_filters_renovate_branch(self) -> None:
        pr = OpenPR(
            number=99,
            title="Update dependency foo to v2",
            author="human-dev",
            head_sha="xyz",
            head_ref="renovate/foo-2.x",
            changed_files=3,
            is_draft=False,
        )
        result = filter_prs([pr], ignore_drafts=False)
        assert len(result) == 0

    def test_filters_dependabot_branch(self) -> None:
        pr = OpenPR(
            number=99,
            title="Bump lodash from 4.17.20 to 4.17.21",
            author="human-dev",
            head_sha="xyz",
            head_ref="dependabot/npm_and_yarn/lodash-4.17.21",
            changed_files=1,
            is_draft=False,
        )
        result = filter_prs([pr], ignore_drafts=False)
        assert len(result) == 0

    def test_filters_production_base_branch(self) -> None:
        pr = OpenPR(
            number=99,
            title="Release merge",
            author="developer",
            head_sha="xyz",
            head_ref="release-1.0",
            base_ref="production",
            changed_files=10,
            is_draft=False,
        )
        result = filter_prs([pr], ignore_drafts=False)
        assert len(result) == 0

    def test_filters_staging_base_branch(self) -> None:
        pr = OpenPR(
            number=99,
            title="Staging deploy",
            author="developer",
            head_sha="xyz",
            head_ref="feature-x",
            base_ref="staging",
            changed_files=5,
            is_draft=False,
        )
        result = filter_prs([pr], ignore_drafts=False)
        assert len(result) == 0

    def test_allows_main_base_branch(self) -> None:
        pr = OpenPR(
            number=99,
            title="Feature",
            author="developer",
            head_sha="xyz",
            head_ref="feature-x",
            base_ref="main",
            changed_files=5,
            is_draft=False,
        )
        result = filter_prs([pr], ignore_drafts=False)
        assert len(result) == 1

    def test_allowed_authors_keeps_only_listed(self, sample_prs: list[OpenPR]) -> None:
        result = filter_prs(
            sample_prs,
            allowed_authors=["developer"],
            ignore_drafts=False,
        )
        # Only PRs by "developer" kept: #1, #2, #4 (not #3 dependabot, #5/#6 bot branch)
        assert all(pr.author == "developer" for pr in result)
        assert len(result) == 3

    def test_allowed_authors_case_insensitive(self) -> None:
        pr = OpenPR(
            number=1,
            title="Feature",
            author="JohnDoe",
            head_sha="abc",
            head_ref="feat",
            changed_files=5,
            is_draft=False,
        )
        result = filter_prs([pr], allowed_authors=["johndoe"], ignore_drafts=False)
        assert len(result) == 1

    def test_allowed_authors_empty_means_no_filter(self, sample_prs: list[OpenPR]) -> None:
        result_with_none = filter_prs(sample_prs, allowed_authors=None, ignore_drafts=False)
        result_with_empty = filter_prs(sample_prs, allowed_authors=[], ignore_drafts=False)
        assert len(result_with_none) == len(result_with_empty)

    def test_allowed_authors_rejects_unlisted(self) -> None:
        pr = OpenPR(
            number=1,
            title="Feature",
            author="outsider",
            head_sha="abc",
            head_ref="feat",
            changed_files=5,
            is_draft=False,
        )
        result = filter_prs([pr], allowed_authors=["insider"], ignore_drafts=False)
        assert len(result) == 0


# ---------------------------------------------------------------------------
# State: needs_review
# ---------------------------------------------------------------------------

class TestStateNeedsReview:
    def test_new_pr_needs_review(self, state: WatcherState) -> None:
        assert state.needs_review("owner/repo", 42, "abc123") is True

    def test_same_sha_skip(self, state: WatcherState) -> None:
        state.mark_reviewing("owner/repo", 42, "abc123")
        assert state.needs_review("owner/repo", 42, "abc123") is False

    def test_different_sha_rereview(self, state: WatcherState) -> None:
        state.mark_reviewing("owner/repo", 42, "abc123")
        assert state.needs_review("owner/repo", 42, "def456") is True

    def test_posted_same_sha_skip(self, state: WatcherState) -> None:
        state.mark_reviewing("owner/repo", 42, "abc123")
        state.mark_posted("owner/repo", 42)
        assert state.needs_review("owner/repo", 42, "abc123") is False

    def test_posted_new_sha_rereview(self, state: WatcherState) -> None:
        state.mark_reviewing("owner/repo", 42, "abc123")
        state.mark_posted("owner/repo", 42)
        assert state.needs_review("owner/repo", 42, "def456") is True

    def test_failed_retries(self, state: WatcherState) -> None:
        state.mark_reviewing("owner/repo", 42, "abc123")
        state.mark_failed("owner/repo", 42)
        assert state.needs_review("owner/repo", 42, "abc123") is True

    def test_state_persists_to_disk(self, state_dir: str) -> None:
        state1 = WatcherState(state_dir)
        state1.mark_reviewing("owner/repo", 42, "abc123")

        state2 = WatcherState(state_dir)
        assert state2.needs_review("owner/repo", 42, "abc123") is False


# ---------------------------------------------------------------------------
# Approval: save/load round-trip
# ---------------------------------------------------------------------------

class TestSaveLoadPending:
    def test_round_trip(
        self, state_dir: str, sample_synthesis: SynthesisResult,
    ) -> None:
        path = save_pending_result(state_dir, "owner/repo", 42, sample_synthesis)
        loaded = load_pending_result(path)

        assert len(loaded.findings) == len(sample_synthesis.findings)
        assert loaded.findings[0].title == sample_synthesis.findings[0].title
        assert loaded.findings[0].confidence == sample_synthesis.findings[0].confidence
        assert loaded.summary == sample_synthesis.summary
        assert loaded.stats.pr == sample_synthesis.stats.pr

    def test_file_path_format(self, state_dir: str, sample_synthesis: SynthesisResult) -> None:
        path = save_pending_result(state_dir, "owner/repo", 42, sample_synthesis)
        assert "owner-repo-42.json" in path


# ---------------------------------------------------------------------------
# Approval: approve posts and cleans up
# ---------------------------------------------------------------------------

class TestApproveReview:
    def test_approve_posts_and_cleans_up(
        self,
        state_dir: str,
        state: WatcherState,
        sample_synthesis: SynthesisResult,
    ) -> None:
        # Set up a pending review
        state.mark_reviewing("owner/repo", 42, "abc123")
        result_file = save_pending_result(state_dir, "owner/repo", 42, sample_synthesis)
        state.mark_pending_approval("owner/repo", 42, result_file)

        with patch("pr_deep_review_bot.watcher.approval.post_review") as mock_post:
            success = approve_review(state, "owner/repo", 42)

        assert success is True
        mock_post.assert_called_once()
        # Verify the repo and pr_number args
        call_args = mock_post.call_args
        assert call_args[0][0] == "owner/repo"
        assert call_args[0][1] == 42
        # Verify file was cleaned up
        assert not Path(result_file).exists()
        # Verify state updated
        entry = state.get_entry("owner/repo", 42)
        assert entry.status == PRStatus.APPROVED

    def test_approve_nonexistent(self, state: WatcherState) -> None:
        assert approve_review(state, "owner/repo", 999) is False


# ---------------------------------------------------------------------------
# Approval: reject cleans up
# ---------------------------------------------------------------------------

class TestRejectReview:
    def test_reject_cleans_up(
        self,
        state_dir: str,
        state: WatcherState,
        sample_synthesis: SynthesisResult,
    ) -> None:
        state.mark_reviewing("owner/repo", 42, "abc123")
        result_file = save_pending_result(state_dir, "owner/repo", 42, sample_synthesis)
        state.mark_pending_approval("owner/repo", 42, result_file)

        success = reject_review(state, "owner/repo", 42)

        assert success is True
        assert not Path(result_file).exists()
        entry = state.get_entry("owner/repo", 42)
        assert entry.status == PRStatus.SKIPPED

    def test_reject_nonexistent(self, state: WatcherState) -> None:
        assert reject_review(state, "owner/repo", 999) is False


# ---------------------------------------------------------------------------
# Approval: list_pending
# ---------------------------------------------------------------------------

class TestListPending:
    def test_lists_pending_reviews(
        self,
        state_dir: str,
        state: WatcherState,
        sample_synthesis: SynthesisResult,
    ) -> None:
        state.mark_reviewing("owner/repo", 42, "abc123")
        result_file = save_pending_result(state_dir, "owner/repo", 42, sample_synthesis)
        state.mark_pending_approval("owner/repo", 42, result_file)

        items = list_pending(state)
        assert len(items) == 1
        assert items[0]["repo"] == "owner/repo"
        assert items[0]["pr_number"] == 42
        assert items[0]["finding_count"] == 1

    def test_empty_when_none_pending(self, state: WatcherState) -> None:
        assert list_pending(state) == []
