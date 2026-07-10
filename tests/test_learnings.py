"""Tests for the learnings store."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from pr_deep_review_bot.learnings.store import (
    LearningRecord,
    MAX_RECORDS_PER_REPO,
    _prune_expired,
    clear_learnings,
    load_learnings,
    save_learnings,
)
from pr_deep_review_bot.types import Finding, FindingCategory, Severity


@pytest.fixture
def tmp_learnings_dir(tmp_path):
    """Use a temp directory for learnings."""
    learnings_dir = str(tmp_path / "learnings")
    with patch.dict(os.environ, {"DEEP_REVIEW_LEARNINGS_DIR": learnings_dir}):
        from pr_deep_review_bot.config import reset_settings
        reset_settings()
        yield learnings_dir
        reset_settings()


@pytest.fixture
def sample_posted_findings():
    return [
        Finding(
            category=FindingCategory.SECURITY,
            severity=Severity.CRITICAL,
            confidence=95,
            file="src/auth.py",
            line=10,
            title="Hardcoded secret key",
            body="JWT secret is hardcoded.",
            specialist="security",
        ),
        Finding(
            category=FindingCategory.BUG,
            severity=Severity.HIGH,
            confidence=90,
            file="src/api/users.py",
            line=42,
            title="Broken import after rename",
            body="Import references old module name.",
            specialist="cross_file",
        ),
    ]


def _make_record(title: str = "Issue", file: str = "f.py", days_ago: int = 0) -> LearningRecord:
    """Helper to create a LearningRecord with a timestamp N days ago."""
    ts = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return LearningRecord(
        timestamp=ts.isoformat(),
        pr_number=1,
        pr_title="Test PR",
        category=FindingCategory.BUG,
        severity=Severity.MEDIUM,
        confidence=80,
        file=file,
        title=title,
        body="Body",
        specialist="security",
    )


class TestSaveLearnings:
    def test_saves_findings_to_json(self, tmp_learnings_dir, sample_posted_findings):
        save_learnings("org/repo", 42, "Add auth", sample_posted_findings)

        path = Path(tmp_learnings_dir) / "org" / "repo.json"
        assert path.exists()

        data = json.loads(path.read_text())
        assert len(data) == 2
        assert data[0]["title"] == "Hardcoded secret key"
        assert data[0]["pr_number"] == 42

    def test_appends_to_existing(self, tmp_learnings_dir, sample_posted_findings):
        save_learnings("org/repo", 1, "First PR", sample_posted_findings[:1])
        save_learnings("org/repo", 2, "Second PR", sample_posted_findings[1:])

        path = Path(tmp_learnings_dir) / "org" / "repo.json"
        data = json.loads(path.read_text())
        # Most recent first
        assert len(data) == 2
        assert data[0]["pr_number"] == 2
        assert data[1]["pr_number"] == 1

    def test_skips_empty_findings(self, tmp_learnings_dir):
        save_learnings("org/repo", 1, "Empty PR", [])
        path = Path(tmp_learnings_dir) / "org" / "repo.json"
        assert not path.exists()

    def test_truncates_at_max(self, tmp_learnings_dir):
        finding = Finding(
            category=FindingCategory.BUG,
            severity=Severity.LOW,
            confidence=80,
            file="f.py",
            title="Issue",
            body="Body",
            specialist="security",
        )
        # Save more than MAX_RECORDS_PER_REPO
        for i in range(MAX_RECORDS_PER_REPO + 50):
            save_learnings("org/repo", i, f"PR {i}", [finding])

        path = Path(tmp_learnings_dir) / "org" / "repo.json"
        data = json.loads(path.read_text())
        assert len(data) == MAX_RECORDS_PER_REPO

    def test_prunes_expired_on_save(self, tmp_learnings_dir):
        """Expired records are removed when new learnings are saved."""
        # Manually write an old record (100 days ago, TTL is 90)
        path = Path(tmp_learnings_dir) / "org" / "repo.json"
        path.parent.mkdir(parents=True)
        old_record = _make_record(title="Old issue", days_ago=100)
        path.write_text(json.dumps([old_record.model_dump()], indent=2))

        # Save a new finding — the old one should be pruned
        new_finding = Finding(
            category=FindingCategory.BUG,
            severity=Severity.LOW,
            confidence=80,
            file="f.py",
            title="New issue",
            body="Body",
            specialist="security",
        )
        save_learnings("org/repo", 2, "New PR", [new_finding])

        data = json.loads(path.read_text())
        assert len(data) == 1
        assert data[0]["title"] == "New issue"


class TestLoadLearnings:
    def test_returns_empty_when_no_file(self, tmp_learnings_dir):
        result = load_learnings("org/nonexistent")
        assert result == ""

    def test_returns_formatted_context(self, tmp_learnings_dir, sample_posted_findings):
        save_learnings("org/repo", 42, "Add auth", sample_posted_findings)
        result = load_learnings("org/repo")

        assert "Past Findings" in result
        assert "Hardcoded secret key" in result
        assert "Broken import after rename" in result
        assert "Do NOT re-report" in result

    def test_filters_by_specialist(self, tmp_learnings_dir, sample_posted_findings):
        save_learnings("org/repo", 42, "Add auth", sample_posted_findings)

        security_only = load_learnings("org/repo", specialist="security")
        assert "Hardcoded secret key" in security_only
        assert "Broken import" not in security_only

    def test_deduplicates_by_title(self, tmp_learnings_dir, sample_posted_findings):
        # Save same findings twice
        save_learnings("org/repo", 1, "PR 1", sample_posted_findings)
        save_learnings("org/repo", 2, "PR 2", sample_posted_findings)

        result = load_learnings("org/repo")
        # Should only appear once each despite being in 2 PRs
        assert result.count("Hardcoded secret key") == 1

    def test_filters_by_changed_files(self, tmp_learnings_dir, sample_posted_findings):
        """Only learnings about files in the current PR are returned."""
        save_learnings("org/repo", 42, "Add auth", sample_posted_findings)

        # Only ask for learnings about src/auth.py
        result = load_learnings("org/repo", changed_files=["src/auth.py"])
        assert "Hardcoded secret key" in result
        assert "Broken import" not in result  # src/api/users.py is not in changed_files

    def test_changed_files_empty_list_returns_empty(self, tmp_learnings_dir, sample_posted_findings):
        """If changed_files is an empty list, no learnings match."""
        save_learnings("org/repo", 42, "Add auth", sample_posted_findings)
        result = load_learnings("org/repo", changed_files=[])
        assert result == ""

    def test_changed_files_none_returns_all(self, tmp_learnings_dir, sample_posted_findings):
        """If changed_files is None (default), all learnings are returned."""
        save_learnings("org/repo", 42, "Add auth", sample_posted_findings)
        result = load_learnings("org/repo", changed_files=None)
        assert "Hardcoded secret key" in result
        assert "Broken import" in result

    def test_ttl_filters_on_read(self, tmp_learnings_dir):
        """Expired records are filtered out on load even without a save."""
        path = Path(tmp_learnings_dir) / "org" / "repo.json"
        path.parent.mkdir(parents=True)

        fresh = _make_record(title="Fresh issue", days_ago=10)
        stale = _make_record(title="Stale issue", days_ago=100)
        path.write_text(json.dumps([fresh.model_dump(), stale.model_dump()], indent=2))

        result = load_learnings("org/repo")
        assert "Fresh issue" in result
        assert "Stale issue" not in result


class TestPruneExpired:
    def test_keeps_recent_records(self):
        records = [_make_record(days_ago=5), _make_record(days_ago=30)]
        result = _prune_expired(records, ttl_days=90)
        assert len(result) == 2

    def test_removes_old_records(self):
        records = [_make_record(days_ago=5), _make_record(days_ago=100)]
        result = _prune_expired(records, ttl_days=90)
        assert len(result) == 1

    def test_ttl_zero_disables_expiry(self):
        records = [_make_record(days_ago=999)]
        result = _prune_expired(records, ttl_days=0)
        assert len(result) == 1

    def test_keeps_records_with_bad_timestamp(self):
        record = _make_record()
        record.timestamp = "not-a-date"
        result = _prune_expired([record], ttl_days=90)
        assert len(result) == 1

    def test_boundary_exactly_at_ttl(self):
        record = _make_record(days_ago=90)
        result = _prune_expired([record], ttl_days=90)
        assert len(result) == 1  # exactly at boundary = kept

    def test_boundary_one_day_past_ttl(self):
        record = _make_record(days_ago=91)
        result = _prune_expired([record], ttl_days=90)
        assert len(result) == 0


class TestClearLearnings:
    def test_removes_file(self, tmp_learnings_dir, sample_posted_findings):
        save_learnings("org/repo", 42, "Add auth", sample_posted_findings)
        path = Path(tmp_learnings_dir) / "org" / "repo.json"
        assert path.exists()

        clear_learnings("org/repo")
        assert not path.exists()

    def test_noop_when_no_file(self, tmp_learnings_dir):
        # Should not raise
        clear_learnings("org/nonexistent")
