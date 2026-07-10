"""Security vulnerability specialist (sonnet, diff-only, no tools)."""

import logging

from pr_deep_review_bot.agents.sdk_client import extract_json_from_response, run_agent
from pr_deep_review_bot.config import get_settings
from pr_deep_review_bot.prompts.loader import load_prompt
from pr_deep_review_bot.types import Finding, FindingCategory, PRData, Severity, TriageResult

from .base import BaseSpecialist, _parse_evidence

log = logging.getLogger(__name__)


class SecuritySpecialist(BaseSpecialist):
    name = "security"
    uses_tools = False

    async def analyze(
        self, pr_data: PRData, triage: TriageResult, repo_dir: str | None, learnings_context: str = "",
        mcp_servers: dict | str | None = None,
    ) -> list[Finding]:
        settings = get_settings()

        changed_files = self.relevant_files(triage)
        if not changed_files:
            return []

        system_prompt = load_prompt("system_security")

        file_list = "\n".join(f"- {f}" for f in changed_files)
        instructions = (
            "Analyze the diff for security vulnerabilities. Focus on injection flaws, "
            "auth bypasses, hardcoded secrets, unsafe crypto, path traversal, unsafe deserialization, "
            "SSRF, and missing input validation. Only report real security issues."
        )
        if learnings_context:
            instructions += f"\n\n{learnings_context}"

        user_prompt = load_prompt(
            "user_specialist",
            specialist="security vulnerability analysis",
            title=pr_data.title,
            diff=pr_data.diff,
            file_list=file_list,
            instructions=instructions,
        )

        log.info(f"Running security analysis on {len(changed_files)} files")

        result = await run_agent(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=settings.specialist_model,
            allowed_tools=[],
            max_turns=1,
            timeout_seconds=settings.timeout_seconds,
        )

        if result["error"]:
            log.error(f"Security specialist failed: {result['error']}")
            return []

        return self._parse_findings(result["result"])

    def _parse_findings(self, response: str) -> list[Finding]:
        parsed = extract_json_from_response(response)
        if not parsed:
            log.warning("Security specialist returned no JSON")
            return []

        findings_data = parsed.get("findings", [])
        if isinstance(parsed, list):
            findings_data = parsed

        findings = []
        for f in findings_data:
            try:
                findings.append(Finding(
                    category=FindingCategory(f.get("category", "security")),
                    severity=Severity(f.get("severity", "medium")),
                    confidence=int(f.get("confidence", 70)),
                    file=f.get("file", "unknown"),
                    line=f.get("line"),
                    title=f.get("title", "Security issue"),
                    body=f.get("body", ""),
                    suggestion=f.get("suggestion"),
                    specialist=self.name,
                    evidence=_parse_evidence(f.get("evidence")),
                ))
            except (ValueError, KeyError) as e:
                log.warning(f"Skipping malformed finding: {e}")

        log.info(f"Security specialist produced {len(findings)} findings")
        return findings
