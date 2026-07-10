"""Cross-file impact analysis specialist (sonnet + repo tools)."""

import logging

from pr_deep_review_bot.agents.sdk_client import extract_json_from_response, run_agent
from pr_deep_review_bot.config import get_settings
from pr_deep_review_bot.prompts.loader import load_prompt
from pr_deep_review_bot.types import Finding, FindingCategory, PRData, Severity, TriageResult

from .base import BaseSpecialist, _parse_evidence

log = logging.getLogger(__name__)


class CrossFileSpecialist(BaseSpecialist):
    name = "cross_file"
    uses_tools = True

    async def analyze(
        self, pr_data: PRData, triage: TriageResult, repo_dir: str | None, learnings_context: str = "",
        mcp_servers: dict | str | None = None,
    ) -> list[Finding]:
        settings = get_settings()

        changed_files = self.relevant_files(triage)
        if not changed_files:
            return []

        system_prompt = load_prompt("system_cross_file")

        file_list = "\n".join(f"- {f}" for f in changed_files)
        instructions = (
            "For each changed file in the diff:\n"
            "1. Identify what was renamed, removed, or had its signature changed\n"
            "2. Use Grep to find other files that import from or call the changed code\n"
            "3. Use Read (with offset/limit) to verify if callers are broken\n"
            "4. Report each broken caller with the exact file:line and code"
        )
        if learnings_context:
            instructions += f"\n\n{learnings_context}"

        user_prompt = load_prompt(
            "user_specialist",
            specialist="cross-file impact analysis",
            title=pr_data.title,
            diff=pr_data.diff,
            file_list=file_list,
            instructions=instructions,
        )

        log.info(f"Running cross-file analysis on {len(changed_files)} files")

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
            log.error(f"Cross-file specialist failed: {result['error']}")
            return []

        return self._parse_findings(result["result"])

    def _parse_findings(self, response: str) -> list[Finding]:
        parsed = extract_json_from_response(response)
        if not parsed:
            log.warning("Cross-file specialist returned no JSON")
            return []

        findings_data = parsed.get("findings", [])
        if isinstance(parsed, list):
            findings_data = parsed

        findings = []
        for f in findings_data:
            try:
                findings.append(Finding(
                    category=FindingCategory(f.get("category", "bug")),
                    severity=Severity(f.get("severity", "medium")),
                    confidence=int(f.get("confidence", 70)),
                    file=f.get("file", "unknown"),
                    line=f.get("line"),
                    title=f.get("title", "Cross-file issue"),
                    body=f.get("body", ""),
                    suggestion=f.get("suggestion"),
                    specialist=self.name,
                    evidence=_parse_evidence(f.get("evidence")),
                ))
            except (ValueError, KeyError) as e:
                log.warning(f"Skipping malformed finding: {e}")

        log.info(f"Cross-file specialist produced {len(findings)} findings")
        return findings
