"""Database schema and migration specialist (sonnet + repo tools + optional DB access)."""

import logging
import re

from pr_deep_review_bot.agents.sdk_client import extract_json_from_response, run_agent
from pr_deep_review_bot.config import get_settings
from pr_deep_review_bot.prompts.loader import load_prompt
from pr_deep_review_bot.types import Finding, FindingCategory, PRData, Severity, TriageResult

from .base import BaseSpecialist, _parse_evidence

log = logging.getLogger(__name__)

# Patterns that indicate schema/migration files
_SCHEMA_PATTERNS = re.compile(
    r"(\.sql$|migrat|liquibase|alembic|schema|flyway|changeset|changelog)",
    re.IGNORECASE,
)


def _is_schema_file(path: str) -> bool:
    """Check if a file path looks like a migration or schema file."""
    return bool(_SCHEMA_PATTERNS.search(path))


class SchemaSpecialist(BaseSpecialist):
    name = "schema"
    uses_tools = True

    async def analyze(
        self, pr_data: PRData, triage: TriageResult, repo_dir: str | None, learnings_context: str = "",
        mcp_servers: dict | str | None = None,
    ) -> list[Finding]:
        settings = get_settings()

        # Only run if PR touches migration/schema files
        schema_files = [f for f in self.relevant_files(triage) if _is_schema_file(f)]
        if not schema_files:
            log.info("No schema/migration files in PR, skipping schema specialist")
            return []

        system_prompt = load_prompt("system_schema")

        file_list = "\n".join(f"- {f}" for f in schema_files)

        instructions = (
            "Analyze the migration/schema files in this PR for safety issues.\n"
            "Read each migration file to understand the proposed changes.\n"
        )
        if mcp_servers:
            instructions += (
                "You have access to the staging database via the mcp__postgres-preprod__query tool.\n"
                "Use it to verify schema changes against the actual database state.\n"
                "Query information_schema to check FK constraints, column types, and indexes.\n"
            )
        else:
            instructions += (
                "No database access is available. Analyze migration files for potential issues "
                "and flag them at lower confidence.\n"
            )
        if learnings_context:
            instructions += f"\n\n{learnings_context}"

        user_prompt = load_prompt(
            "user_specialist",
            specialist="database schema and migration safety",
            title=pr_data.title,
            diff=pr_data.diff,
            file_list=file_list,
            instructions=instructions,
        )

        log.info(f"Running schema analysis on {len(schema_files)} files (db_access={bool(mcp_servers)})")

        allowed_tools = ["Read", "Grep", "Glob"]
        if mcp_servers:
            allowed_tools.append("mcp__postgres-preprod__query")

        result = await run_agent(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=settings.specialist_model,
            allowed_tools=allowed_tools,
            max_turns=settings.max_turns,
            timeout_seconds=settings.timeout_seconds,
            cwd=repo_dir,
            mcp_servers=mcp_servers,
        )

        if result["error"]:
            log.error(f"Schema specialist failed: {result['error']}")
            return []

        return self._parse_findings(result["result"])

    def _parse_findings(self, response: str) -> list[Finding]:
        parsed = extract_json_from_response(response)
        if not parsed:
            log.warning("Schema specialist returned no JSON")
            return []

        findings_data = parsed.get("findings", [])
        if isinstance(parsed, list):
            findings_data = parsed

        findings = []
        for f in findings_data:
            try:
                findings.append(Finding(
                    category=FindingCategory(f.get("category", "architecture")),
                    severity=Severity(f.get("severity", "medium")),
                    confidence=int(f.get("confidence", 70)),
                    file=f.get("file", "unknown"),
                    line=f.get("line"),
                    title=f.get("title", "Schema issue"),
                    body=f.get("body", ""),
                    suggestion=f.get("suggestion"),
                    specialist=self.name,
                    evidence=_parse_evidence(f.get("evidence")),
                ))
            except (ValueError, KeyError) as e:
                log.warning(f"Skipping malformed finding: {e}")

        log.info(f"Schema specialist produced {len(findings)} findings")
        return findings
