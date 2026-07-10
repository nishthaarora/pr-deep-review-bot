"""Tests for the quality gate evidence filter and dedup."""

from pr_deep_review_bot.pipeline.quality_gate import run_quality_gate, _deduplicate_near_duplicates
from pr_deep_review_bot.types import Evidence, Finding, FindingCategory, Severity


def _make_finding(
    title: str = "Some issue that is quite detailed",
    body: str = "This is a detailed body with enough words to pass the vague filter easily",
    specialist: str = "dependencies",
    evidence: Evidence | None = None,
    category: FindingCategory = FindingCategory.DEPENDENCY,
    confidence: int = 80,
    file: str = "package.json",
) -> Finding:
    return Finding(
        category=category,
        severity=Severity.HIGH,
        confidence=confidence,
        file=file,
        title=title,
        body=body,
        specialist=specialist,
        evidence=evidence,
    )


class TestEvidenceFilter:
    """Test _filter_missing_evidence via run_quality_gate."""

    def test_finding_with_evidence_passes(self):
        f = _make_finding(evidence=Evidence(
            affected_file="src/api/handler.ts",
            why="lodash.merge is called with user input on line 42",
        ))
        result = run_quality_gate([f])
        assert len(result) == 1

    def test_finding_without_evidence_dropped(self):
        f = _make_finding(evidence=None)
        result = run_quality_gate([f])
        assert len(result) == 0

    def test_finding_with_empty_evidence_dropped(self):
        f = _make_finding(evidence=Evidence())
        result = run_quality_gate([f])
        assert len(result) == 0

    def test_finding_with_only_affected_file_passes(self):
        f = _make_finding(evidence=Evidence(affected_file="src/handler.ts"))
        result = run_quality_gate([f])
        assert len(result) == 1

    def test_finding_with_only_why_passes(self):
        f = _make_finding(evidence=Evidence(
            why="This breaks the SSR pipeline because BigInt is no longer serializable",
        ))
        result = run_quality_gate([f])
        assert len(result) == 1

    def test_finding_with_short_why_dropped(self):
        """why must be at least 10 chars to count."""
        f = _make_finding(evidence=Evidence(why="bad"))
        result = run_quality_gate([f])
        assert len(result) == 0

    def test_finding_with_whitespace_affected_file_dropped(self):
        f = _make_finding(evidence=Evidence(affected_file="  "))
        result = run_quality_gate([f])
        assert len(result) == 0

    def test_deterministic_specialist_always_kept(self):
        """Snyk and peer_dep_check findings don't need evidence."""
        for specialist in ["snyk_sca", "snyk_code", "peer_dep_check"]:
            f = _make_finding(specialist=specialist, evidence=None)
            result = run_quality_gate([f])
            assert len(result) == 1, f"{specialist} should be kept without evidence"

    def test_mixed_findings_filtered_correctly(self):
        findings = [
            _make_finding(
                title="Good finding with strong evidence and detail",
                evidence=Evidence(affected_file="src/api.ts", why="breaks SSR rendering pipeline"),
            ),
            _make_finding(
                title="Bad speculative finding without any evidence",
                evidence=None,
            ),
            _make_finding(
                title="Deterministic Snyk finding for known CVE",
                specialist="snyk_sca",
                evidence=None,
            ),
        ]
        result = run_quality_gate(findings)
        assert len(result) == 2
        assert result[0].title == "Good finding with strong evidence and detail"
        assert result[1].title == "Deterministic Snyk finding for known CVE"


class TestEvidenceModel:
    """Test the Evidence pydantic model."""

    def test_all_fields(self):
        e = Evidence(affected_file="src/api.ts", affected_line=42, why="breaks rendering")
        assert e.affected_file == "src/api.ts"
        assert e.affected_line == 42
        assert e.why == "breaks rendering"

    def test_all_optional(self):
        e = Evidence()
        assert e.affected_file is None
        assert e.affected_line is None
        assert e.why is None

    def test_finding_with_evidence(self):
        f = _make_finding(evidence=Evidence(affected_file="src/api.ts", why="breaks it"))
        assert f.evidence is not None
        assert f.evidence.affected_file == "src/api.ts"

    def test_finding_without_evidence(self):
        f = _make_finding()
        assert f.evidence is None


class TestCrossFileDedup:
    """Test cross-file near-duplicate detection."""

    def test_same_issue_different_files_deduped(self):
        """Same title keywords in pyproject.toml and poetry.lock → keep only highest confidence."""
        findings = [
            _make_finding(
                title="Slack transitive dependency bloat concerns",
                body="The slack SDK pulls in many transitive dependencies adding significant bloat",
                file="pyproject.toml",
                confidence=85,
                evidence=Evidence(affected_file="pyproject.toml", why="slack SDK adds 15 transitive deps"),
            ),
            _make_finding(
                title="Slack transitive dependency bloat in lockfile",
                body="The poetry lock shows slack transitive dependencies adding bloat to the project",
                file="poetry.lock",
                confidence=75,
                evidence=Evidence(affected_file="poetry.lock", why="slack SDK adds 15 transitive deps"),
            ),
        ]
        result = _deduplicate_near_duplicates(findings)
        assert len(result) == 1
        assert result[0].confidence == 85  # Keeps highest confidence

    def test_same_issue_same_file_deduped(self):
        """Two findings about same thing in same file → deduped."""
        findings = [
            _make_finding(
                title="Path traversal vulnerability in output handler",
                body="The output path is not sanitized allowing directory traversal attacks",
                file="src/handler.py",
                confidence=90,
                evidence=Evidence(affected_file="src/handler.py", why="unsanitized path"),
            ),
            _make_finding(
                title="Path traversal risk in output file handler",
                body="Output file path can be manipulated for directory traversal",
                file="src/handler.py",
                confidence=80,
                evidence=Evidence(affected_file="src/handler.py", why="unsanitized path"),
            ),
        ]
        result = _deduplicate_near_duplicates(findings)
        assert len(result) == 1
        assert result[0].confidence == 90

    def test_different_issues_different_files_kept(self):
        """Different topics in different files → both kept."""
        findings = [
            _make_finding(
                title="Missing authentication middleware on admin endpoint",
                body="The admin route has no auth check allowing unauthorized access",
                file="src/routes/admin.py",
                confidence=90,
                evidence=Evidence(affected_file="src/routes/admin.py", why="no auth"),
            ),
            _make_finding(
                title="SQL injection via string formatting in query",
                body="User input interpolated into SQL without parameterization",
                file="src/db/query.py",
                confidence=85,
                evidence=Evidence(affected_file="src/db/query.py", why="sql injection"),
            ),
        ]
        result = _deduplicate_near_duplicates(findings)
        assert len(result) == 2

    def test_pre_1_0_stability_warning_deduped_across_files(self):
        """Pre-1.0 stability warning for same package in two files → one finding."""
        findings = [
            _make_finding(
                title="Pre-1.0 strands-agents-evals stability warning",
                body="strands-agents-evals is pre-1.0 which means API may change without notice",
                file="pyproject.toml",
                confidence=70,
                evidence=Evidence(affected_file="pyproject.toml", why="pre-1.0 package"),
            ),
            _make_finding(
                title="Pre-1.0 strands-agents-evals stability concern",
                body="The strands-agents-evals package is pre-1.0 and may have breaking changes",
                file="poetry.lock",
                confidence=65,
                evidence=Evidence(affected_file="poetry.lock", why="pre-1.0 package"),
            ),
        ]
        result = _deduplicate_near_duplicates(findings)
        assert len(result) == 1
