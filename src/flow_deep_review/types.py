"""Core data models for the deep review pipeline."""

from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class Severity(str, Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class FindingCategory(str, Enum):
    SECURITY = "security"
    BUG = "bug"
    TEST_GAP = "test-gap"
    DEPENDENCY = "dependency"
    ARCHITECTURE = "architecture"
    PERFORMANCE = "performance"
    STYLE = "style"


class FileClassification(BaseModel):
    """A file classified by the triage phase."""

    path: str
    risk: Literal["high", "medium", "low", "skip"]
    reason: str


class TriageResult(BaseModel):
    """Output of Phase 1 (triage)."""

    complexity: int = Field(ge=1, le=10, description="Overall PR complexity 1-10")
    file_classifications: list[FileClassification]
    specialists_to_run: list[str] = Field(description="e.g. ['cross_file', 'security', 'test_gaps']")
    summary: str = Field(description="Brief triage summary")


class Evidence(BaseModel):
    """Concrete evidence backing a finding — forces specificity over speculation."""

    affected_file: str | None = Field(
        default=None,
        description="Source file (not manifest) affected by this issue, e.g. src/api/handler.ts",
    )
    affected_line: int | None = Field(
        default=None,
        description="Line number in affected_file where the issue manifests",
    )
    why: str | None = Field(
        default=None,
        description="One-sentence explanation of WHY this is a problem, with concrete details",
    )


class Finding(BaseModel):
    """A single review finding from a specialist."""

    category: FindingCategory
    severity: Severity
    confidence: int = Field(ge=0, le=100, description="Confidence 0-100")
    file: str = Field(description="File path")
    line: int | None = Field(default=None, description="Line number if applicable")
    title: str
    body: str = Field(description="Detailed explanation in markdown")
    suggestion: str | None = Field(default=None, description="Suggested fix if applicable")
    specialist: str = Field(description="Which specialist produced this finding")
    evidence: Evidence | None = Field(default=None, description="Concrete evidence backing this finding")


class PRFile(BaseModel):
    """A file changed in the PR."""

    path: str
    patch: str | None = None


class PRData(BaseModel):
    """PR metadata and diff data fetched from GitHub."""

    owner: str
    repo: str
    number: int
    title: str
    body: str
    author: str
    base_branch: str
    head_branch: str
    additions: int
    deletions: int
    changed_files: int
    files: list[PRFile]
    diff: str


class ExistingComment(BaseModel):
    """An existing review comment on the PR (for dedup)."""

    author: str
    path: str | None = None
    line: int | None = None
    body: str


class SynthesisResult(BaseModel):
    """Output of Phase 3 (synthesis)."""

    findings: list[Finding] = Field(description="Deduplicated, thresholded, sorted findings")
    summary: str = Field(description="Review summary in markdown")
    stats: "ReviewStats"


class ReviewStats(BaseModel):
    """Metrics for a single review run."""

    pr: str = Field(description="owner/repo#number")
    total_findings_raw: int
    total_findings_posted: int
    filtered_by_threshold: int
    filtered_by_dedup: int
    specialists_run: list[str]
    triage_complexity: int
    short_circuited: bool = False
