"""Tests for the schema specialist."""

import json

import pytest

from pr_deep_review_bot.pipeline.specialists.schema import SchemaSpecialist, _is_schema_file
from pr_deep_review_bot.pipeline.triage import _fallback_triage
from pr_deep_review_bot.types import (
    FileClassification,
    Finding,
    PRData,
    PRFile,
    TriageResult,
)


class TestIsSchemaFile:
    def test_sql_files(self):
        assert _is_schema_file("migrations/V001__create_users.sql")
        assert _is_schema_file("db/schema.sql")
        assert _is_schema_file("src/main.sql")

    def test_migration_paths(self):
        assert _is_schema_file("alembic/versions/abc123_add_column.py")
        assert _is_schema_file("src/migrations/0001_initial.py")
        assert _is_schema_file("liquibase/changelog.xml")
        assert _is_schema_file("flyway/V1__init.sql")

    def test_schema_in_path(self):
        assert _is_schema_file("db/schema/tables.py")

    def test_non_schema_files(self):
        assert not _is_schema_file("src/api/users.py")
        assert not _is_schema_file("tests/test_auth.py")
        assert not _is_schema_file("package.json")
        assert not _is_schema_file("README.md")


class TestSchemaSpecialist:
    @pytest.fixture
    def specialist(self):
        return SchemaSpecialist()

    @pytest.fixture
    def migration_triage(self):
        return TriageResult(
            complexity=6,
            file_classifications=[
                FileClassification(path="migrations/V42__add_fk.sql", risk="high", reason="schema change"),
                FileClassification(path="src/api/users.py", risk="medium", reason="uses affected table"),
            ],
            specialists_to_run=["schema", "cross_file"],
            summary="PR adds a foreign key migration.",
        )

    @pytest.fixture
    def no_migration_triage(self):
        return TriageResult(
            complexity=4,
            file_classifications=[
                FileClassification(path="src/api/users.py", risk="medium", reason="API change"),
                FileClassification(path="tests/test_users.py", risk="low", reason="test file"),
            ],
            specialists_to_run=["cross_file"],
            summary="PR updates user API.",
        )

    @pytest.fixture
    def migration_pr_data(self):
        return PRData(
            owner="testorg",
            repo="testrepo",
            number=99,
            title="Add foreign key to user_roles",
            body="Adds FK from user_roles.org_id to organizations.id",
            author="devuser",
            base_branch="main",
            head_branch="feature/add-fk",
            additions=10,
            deletions=0,
            changed_files=1,
            files=[
                PRFile(
                    path="migrations/V42__add_fk.sql",
                    patch="@@ -0,0 +1,3 @@\n+ALTER TABLE user_roles\n+ADD CONSTRAINT fk_user_roles_org\n+FOREIGN KEY (org_id) REFERENCES organizations(id);",
                ),
            ],
            diff="diff --git a/migrations/V42__add_fk.sql b/migrations/V42__add_fk.sql\n+ALTER TABLE user_roles ADD CONSTRAINT fk_user_roles_org FOREIGN KEY (org_id) REFERENCES organizations(id);",
        )

    @pytest.mark.asyncio
    async def test_skips_when_no_schema_files(self, specialist, no_migration_triage, sample_pr_data):
        """Schema specialist should return empty when no schema files in triage."""
        result = await specialist.analyze(sample_pr_data, no_migration_triage, "/tmp/repo")
        assert result == []

    @pytest.mark.asyncio
    async def test_runs_on_schema_files(self, specialist, migration_triage, migration_pr_data, mock_run_agent):
        """Schema specialist should run when migration files are present."""
        mock_run_agent.return_value = {
            "result": json.dumps({
                "findings": [
                    {
                        "category": "architecture",
                        "severity": "high",
                        "confidence": 90,
                        "file": "migrations/V42__add_fk.sql",
                        "line": 3,
                        "title": "Missing index on FK column",
                        "body": "Column `user_roles.org_id` has a new FK constraint but no index.",
                        "suggestion": "CREATE INDEX idx_user_roles_org_id ON user_roles(org_id);",
                    }
                ]
            }),
            "tools_used": ["Read", "mcp__postgres-preprod__query"],
            "error": None,
        }

        import pr_deep_review_bot.pipeline.specialists.schema as schema_mod
        original = schema_mod.run_agent
        schema_mod.run_agent = mock_run_agent

        try:
            result = await specialist.analyze(
                migration_pr_data, migration_triage, "/tmp/repo",
                mcp_servers="/path/to/mcp.json",
            )
            assert len(result) == 1
            assert result[0].title == "Missing index on FK column"
            assert result[0].specialist == "schema"
            assert result[0].confidence == 90

            # Verify mcp_servers was passed through
            call_kwargs = mock_run_agent.call_args.kwargs
            assert call_kwargs["mcp_servers"] == "/path/to/mcp.json"
            assert "mcp__postgres-preprod__query" in call_kwargs["allowed_tools"]
        finally:
            schema_mod.run_agent = original

    @pytest.mark.asyncio
    async def test_runs_without_db_access(self, specialist, migration_triage, migration_pr_data, mock_run_agent):
        """Schema specialist should still run without MCP servers (lower confidence)."""
        mock_run_agent.return_value = {
            "result": json.dumps({
                "findings": [
                    {
                        "category": "architecture",
                        "severity": "medium",
                        "confidence": 60,
                        "file": "migrations/V42__add_fk.sql",
                        "line": 1,
                        "title": "FK references unverified table",
                        "body": "Cannot verify that organizations.id exists without DB access.",
                    }
                ]
            }),
            "tools_used": ["Read"],
            "error": None,
        }

        import pr_deep_review_bot.pipeline.specialists.schema as schema_mod
        original = schema_mod.run_agent
        schema_mod.run_agent = mock_run_agent

        try:
            result = await specialist.analyze(
                migration_pr_data, migration_triage, "/tmp/repo",
                mcp_servers=None,
            )
            assert len(result) == 1
            assert result[0].confidence == 60

            # Verify DB tool NOT in allowed_tools when no mcp_servers
            call_kwargs = mock_run_agent.call_args.kwargs
            assert call_kwargs["mcp_servers"] is None
            assert "mcp__postgres-preprod__query" not in call_kwargs["allowed_tools"]
        finally:
            schema_mod.run_agent = original

    @pytest.mark.asyncio
    async def test_handles_agent_error(self, specialist, migration_triage, migration_pr_data, mock_run_agent):
        """Schema specialist should return empty on agent error."""
        mock_run_agent.return_value = {
            "result": "",
            "tools_used": [],
            "error": "timeout",
        }

        import pr_deep_review_bot.pipeline.specialists.schema as schema_mod
        original = schema_mod.run_agent
        schema_mod.run_agent = mock_run_agent

        try:
            result = await specialist.analyze(migration_pr_data, migration_triage, "/tmp/repo")
            assert result == []
        finally:
            schema_mod.run_agent = original

    @pytest.mark.asyncio
    async def test_handles_no_json_response(self, specialist, migration_triage, migration_pr_data, mock_run_agent):
        """Schema specialist should return empty when agent returns no JSON."""
        mock_run_agent.return_value = {
            "result": "I analyzed the migration but found no issues.",
            "tools_used": ["Read"],
            "error": None,
        }

        import pr_deep_review_bot.pipeline.specialists.schema as schema_mod
        original = schema_mod.run_agent
        schema_mod.run_agent = mock_run_agent

        try:
            result = await specialist.analyze(migration_pr_data, migration_triage, "/tmp/repo")
            assert result == []
        finally:
            schema_mod.run_agent = original


class TestFallbackTriageWithSchema:
    def test_includes_schema_when_sql_files_present(self):
        """Fallback triage should include schema specialist for SQL files."""
        pr = PRData(
            owner="o", repo="r", number=1, title="t", body="", author="a",
            base_branch="main", head_branch="feat", additions=5, deletions=0,
            changed_files=2,
            files=[
                PRFile(path="migrations/V1__init.sql", patch="+CREATE TABLE foo(id int);"),
                PRFile(path="src/api.py", patch="+pass"),
            ],
            diff="",
        )
        result = _fallback_triage(pr)
        assert "schema" in result.specialists_to_run

    def test_excludes_schema_when_no_sql_files(self, sample_pr_data):
        """Fallback triage should NOT include schema specialist for non-SQL PRs."""
        result = _fallback_triage(sample_pr_data)
        assert "schema" not in result.specialists_to_run
