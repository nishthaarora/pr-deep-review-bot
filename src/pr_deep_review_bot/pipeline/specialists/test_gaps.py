"""Test coverage gap specialist (sonnet + repo tools)."""

import logging

from pr_deep_review_bot.agents.sdk_client import extract_json_from_response, run_agent
from pr_deep_review_bot.config import get_settings
from pr_deep_review_bot.prompts.loader import load_prompt
from pr_deep_review_bot.types import Finding, FindingCategory, PRData, Severity, TriageResult

from .base import BaseSpecialist, _parse_evidence

log = logging.getLogger(__name__)


class TestGapsSpecialist(BaseSpecialist):
    name = "test_gaps"
    uses_tools = True

    async def analyze(
        self, pr_data: PRData, triage: TriageResult, repo_dir: str | None, learnings_context: str = "",
        mcp_servers: dict | str | None = None,
    ) -> list[Finding]:
        settings = get_settings()

        changed_files = self.relevant_files(triage)
        if not changed_files:
            return []

        system_prompt = load_prompt("system_test_gaps")

        high_risk = self.high_risk_files(triage)
        file_list_items = []
        for f in changed_files:
            marker = " ⚠️ HIGH RISK" if f in high_risk else ""
            file_list_items.append(f"- {f}{marker}")
        file_list = "\n".join(file_list_items)

        instructions = (
            "Check whether the changed files have corresponding test updates. Focus on HIGH RISK files first.\n"
            "Use Grep to search for existing tests by function name (more efficient than reading whole files).\n"
            "Use Read with offset/limit for specific sections — do NOT read entire large test files.\n"
            "Flag new public functions without tests, changed behavior without test updates, "
            "and edge cases that aren't covered. Only flag meaningful gaps."
        )
        if learnings_context:
            instructions += f"\n\n{learnings_context}"

        user_prompt = load_prompt(
            "user_specialist",
            specialist="test coverage gap analysis",
            title=pr_data.title,
            diff=pr_data.diff,
            file_list=file_list,
            instructions=instructions,
        )

        log.info(f"Running test gap analysis on {len(changed_files)} files")

        result = await run_agent(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=settings.specialist_model,
            allowed_tools=["Read", "Grep", "Glob"],
            max_turns=settings.max_turns,
            timeout_seconds=settings.timeout_seconds,
            cwd=repo_dir,
        )

        if result["error"]:
            log.error(f"Test gaps specialist failed: {result['error']}")
            return []

        return self._parse_findings(result["result"])

    def _parse_findings(self, response: str) -> list[Finding]:
        parsed = extract_json_from_response(response)
        if not parsed:
            log.warning("Test gaps specialist returned no JSON")
            return []

        findings_data = parsed.get("findings", [])
        if isinstance(parsed, list):
            findings_data = parsed

        findings = []
        for f in findings_data:
            try:
                findings.append(Finding(
                    category=FindingCategory(f.get("category", "test-gap")),
                    severity=Severity(f.get("severity", "medium")),
                    confidence=int(f.get("confidence", 70)),
                    file=f.get("file", "unknown"),
                    line=f.get("line"),
                    title=f.get("title", "Test gap"),
                    body=f.get("body", ""),
                    suggestion=f.get("suggestion"),
                    specialist=self.name,
                    evidence=_parse_evidence(f.get("evidence")),
                ))
            except (ValueError, KeyError) as e:
                log.warning(f"Skipping malformed finding: {e}")

        log.info(f"Test gaps specialist produced {len(findings)} findings")
        return findings
