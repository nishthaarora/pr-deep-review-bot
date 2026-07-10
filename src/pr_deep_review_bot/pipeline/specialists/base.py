"""Base class for specialist agents."""

import logging
from abc import ABC, abstractmethod

from pr_deep_review_bot.types import Evidence, Finding, PRData, TriageResult

log = logging.getLogger(__name__)


def _parse_evidence(raw: dict | None) -> Evidence | None:
    """Parse an evidence dict from the LLM JSON output into an Evidence object."""
    if not raw or not isinstance(raw, dict):
        return None
    return Evidence(
        affected_file=raw.get("affected_file"),
        affected_line=raw.get("affected_line"),
        why=raw.get("why"),
    )


class BaseSpecialist(ABC):
    """Abstract base for all specialist review agents."""

    # Subclasses must set these
    name: str = ""
    uses_tools: bool = False

    @abstractmethod
    async def analyze(
        self,
        pr_data: PRData,
        triage: TriageResult,
        repo_dir: str | None,
        learnings_context: str = "",
        mcp_servers: dict | str | None = None,
    ) -> list[Finding]:
        """Run analysis and return findings.

        Args:
            pr_data: The PR metadata and diff.
            triage: Triage result with file classifications.
            repo_dir: Local repo checkout path (for tool-using specialists). None if no tools.
            learnings_context: Formatted string of past findings in this repo.
            mcp_servers: MCP server config for DB access — a dict, file path, or None.

        Returns:
            List of findings with confidence scores.
        """
        ...

    def relevant_files(self, triage: TriageResult) -> list[str]:
        """Get non-skipped files from triage."""
        return [f.path for f in triage.file_classifications if f.risk != "skip"]

    def high_risk_files(self, triage: TriageResult) -> list[str]:
        """Get high-risk files from triage."""
        return [f.path for f in triage.file_classifications if f.risk == "high"]
