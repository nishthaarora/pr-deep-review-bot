"""Architecture and convention enforcement specialist (sonnet + repo tools)."""

import logging

from pr_deep_review_bot.agents.sdk_client import extract_json_from_response, run_agent
from pr_deep_review_bot.config import get_settings
from pr_deep_review_bot.prompts.loader import load_prompt
from pr_deep_review_bot.types import Finding, FindingCategory, PRData, Severity, TriageResult

from .base import BaseSpecialist, _parse_evidence

log = logging.getLogger(__name__)


class ArchitectureSpecialist(BaseSpecialist):
    name = "architecture"
    uses_tools = True

    async def analyze(
        self, pr_data: PRData, triage: TriageResult, repo_dir: str | None, learnings_context: str = "",
        mcp_servers: dict | str | None = None,
    ) -> list[Finding]:
        settings = get_settings()

        changed_files = self.relevant_files(triage)
        if not changed_files:
            return []

        system_prompt = load_prompt("system_architecture")

        high_risk = self.high_risk_files(triage)
        file_list_items = []
        for f in changed_files:
            marker = " ⚠️ HIGH RISK" if f in high_risk else ""
            file_list_items.append(f"- {f}{marker}")
        file_list = "\n".join(file_list_items)

        instructions = (
            "Check the changed files against the codebase's existing patterns. Focus on HIGH RISK files first.\n"
            "Use Grep to search for patterns (more efficient than reading whole files).\n"
            "Use Read with offset/limit for specific sections — do NOT read entire large files.\n"
            "Flag pattern violations, circular dependencies, layer violations, "
            "and naming inconsistencies — but only things you can verify by reading the existing code."
        )
        if learnings_context:
            instructions += f"\n\n{learnings_context}"

        user_prompt = load_prompt(
            "user_specialist",
            specialist="architecture and convention enforcement",
            title=pr_data.title,
            diff=pr_data.diff,
            file_list=file_list,
            instructions=instructions,
        )

        log.info(f"Running architecture analysis on {len(changed_files)} files")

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
            log.error(f"Architecture specialist failed: {result['error']}")
            return []

        return self._parse_findings(result["result"])

    def _parse_findings(self, response: str) -> list[Finding]:
        parsed = extract_json_from_response(response)
        if not parsed:
            log.warning("Architecture specialist returned no JSON")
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
                    title=f.get("title", "Architecture issue"),
                    body=f.get("body", ""),
                    suggestion=f.get("suggestion"),
                    specialist=self.name,
                    evidence=_parse_evidence(f.get("evidence")),
                ))
            except (ValueError, KeyError) as e:
                log.warning(f"Skipping malformed finding: {e}")

        log.info(f"Architecture specialist produced {len(findings)} findings")
        return findings
