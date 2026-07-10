"""Shared test fixtures for the deep review agent."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from pr_deep_review_bot.config import reset_settings
from pr_deep_review_bot.types import (
    ExistingComment,
    FileClassification,
    Finding,
    FindingCategory,
    PRData,
    PRFile,
    Severity,
    TriageResult,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _reset_settings():
    """Reset settings singleton between tests."""
    reset_settings()
    yield
    reset_settings()


@pytest.fixture
def sample_pr_data() -> PRData:
    """Load sample PR data from fixture."""
    data = json.loads((FIXTURES_DIR / "sample_pr_data.json").read_text())
    return PRData(**data)


@pytest.fixture
def sample_findings() -> list[Finding]:
    """Load sample findings from fixture."""
    data = json.loads((FIXTURES_DIR / "sample_findings.json").read_text())
    return [Finding(**f) for f in data]


@pytest.fixture
def sample_triage() -> TriageResult:
    """A realistic triage result."""
    return TriageResult(
        complexity=6,
        file_classifications=[
            FileClassification(path="src/middleware/auth.py", risk="high", reason="new auth logic"),
            FileClassification(path="src/api/users.py", risk="medium", reason="adds auth decorator"),
            FileClassification(path="src/api/orders.py", risk="medium", reason="adds auth decorator"),
            FileClassification(path="tests/test_auth.py", risk="low", reason="test file"),
            FileClassification(path="requirements.txt", risk="low", reason="dependency change"),
            FileClassification(path="package-lock.json", risk="skip", reason="lockfile"),
        ],
        specialists_to_run=["cross_file", "security", "test_gaps", "dependencies"],
        summary="PR adds JWT auth middleware and applies it to API handlers.",
    )


@pytest.fixture
def sample_existing_comments() -> list[ExistingComment]:
    """Sample existing PR comments for dedup testing."""
    return [
        ExistingComment(
            author="reviewer1",
            path="src/middleware/auth.py",
            line=4,
            body="The secret key should not be hardcoded. Use environment variables.",
        ),
        ExistingComment(
            author="reviewer2",
            path=None,
            line=None,
            body="Looks good overall, but please add more tests.",
        ),
    ]


@pytest.fixture
def mock_run_agent():
    """Mock the run_agent function to avoid real Claude calls."""
    with patch("pr_deep_review_bot.agents.sdk_client.run_agent", new_callable=AsyncMock) as mock:
        mock.return_value = {
            "result": "",
            "tools_used": [],
            "error": None,
        }
        yield mock
