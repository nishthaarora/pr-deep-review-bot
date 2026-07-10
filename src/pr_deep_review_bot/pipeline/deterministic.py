"""Deterministic scans — Snyk SCA + SAST wrappers and peer dep checker that bypass the LLM."""

import json
import logging
import os
import re
import shutil
import subprocess

from pr_deep_review_bot.types import Finding, FindingCategory, Severity

log = logging.getLogger(__name__)


def run_snyk_sca(repo_dir: str) -> list[Finding]:
    """Run Snyk SCA scan on the repo directory.

    Returns Finding objects for each vulnerability found.
    Falls back gracefully if Snyk is not available.
    """
    if not _snyk_available():
        log.info("Snyk CLI not available, skipping SCA scan")
        return []

    try:
        result = subprocess.run(
            ["snyk", "test", "--json", str(repo_dir)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        # Snyk returns exit code 1 when vulns found, 0 when clean, 2+ on error
        if result.returncode >= 2:
            log.warning(f"Snyk SCA scan failed: {result.stderr[:200]}")
            return []

        if not result.stdout.strip():
            return []

        data = json.loads(result.stdout)
        return _parse_sca_results(data)

    except subprocess.TimeoutExpired:
        log.warning("Snyk SCA scan timed out")
        return []
    except (json.JSONDecodeError, Exception) as e:
        log.warning(f"Snyk SCA scan error: {e}")
        return []


def run_snyk_code(repo_dir: str) -> list[Finding]:
    """Run Snyk Code (SAST) scan on the repo directory.

    Returns Finding objects for each vulnerability found.
    Falls back gracefully if Snyk is not available.
    """
    if not _snyk_available():
        log.info("Snyk CLI not available, skipping code scan")
        return []

    try:
        result = subprocess.run(
            ["snyk", "code", "test", "--json", str(repo_dir)],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode >= 2:
            log.warning(f"Snyk code scan failed: {result.stderr[:200]}")
            return []

        if not result.stdout.strip():
            return []

        data = json.loads(result.stdout)
        return _parse_code_results(data)

    except subprocess.TimeoutExpired:
        log.warning("Snyk code scan timed out")
        return []
    except (json.JSONDecodeError, Exception) as e:
        log.warning(f"Snyk code scan error: {e}")
        return []


def _snyk_available() -> bool:
    """Check if the Snyk CLI is installed and accessible."""
    return shutil.which("snyk") is not None


def _severity_map(snyk_severity: str) -> Severity:
    """Map Snyk severity to our Severity enum."""
    mapping = {
        "critical": Severity.CRITICAL,
        "high": Severity.HIGH,
        "medium": Severity.MEDIUM,
        "low": Severity.LOW,
    }
    return mapping.get(snyk_severity.lower(), Severity.MEDIUM)


def _parse_sca_results(data: dict) -> list[Finding]:
    """Parse Snyk SCA JSON output into Finding objects."""
    findings = []
    vulns = data.get("vulnerabilities", [])

    # Deduplicate by CVE/ID since Snyk reports per-path
    seen_ids: set[str] = set()

    for vuln in vulns:
        vuln_id = vuln.get("id", "")
        if vuln_id in seen_ids:
            continue
        seen_ids.add(vuln_id)

        title = vuln.get("title", "Unknown vulnerability")
        package_name = vuln.get("packageName", "unknown")
        severity = vuln.get("severity", "medium")
        version = vuln.get("version", "")
        fixed_in = vuln.get("fixedIn", [])

        body = f"**{vuln_id}** in `{package_name}@{version}`. {title}."
        if fixed_in:
            body += f" Fixed in: {', '.join(str(v) for v in fixed_in[:3])}."

        suggestion = None
        if fixed_in:
            suggestion = f"Upgrade `{package_name}` to {fixed_in[0]}"

        # Map to the manifest file if available
        file_path = vuln.get("from", [""])[0] if vuln.get("from") else "package.json"
        if isinstance(file_path, list):
            file_path = file_path[0] if file_path else "package.json"

        findings.append(Finding(
            category=FindingCategory.DEPENDENCY,
            severity=_severity_map(severity),
            confidence=95,  # Deterministic scan — high confidence
            file=str(file_path),
            line=None,
            title=f"CVE: {title} in {package_name}",
            body=body,
            suggestion=suggestion,
            specialist="snyk_sca",
        ))

    log.info(f"Snyk SCA found {len(findings)} vulnerabilities")
    return findings


def _parse_code_results(data: dict) -> list[Finding]:
    """Parse Snyk Code (SAST) JSON output into Finding objects."""
    findings = []
    runs = data.get("runs", [])

    for run in runs:
        for result in run.get("results", []):
            rule_id = result.get("ruleId", "")
            message = result.get("message", {}).get("text", "")
            severity_level = result.get("level", "warning")

            # Map SARIF levels to our severity
            level_map = {"error": Severity.HIGH, "warning": Severity.MEDIUM, "note": Severity.LOW}
            severity = level_map.get(severity_level, Severity.MEDIUM)

            # Get file location
            locations = result.get("locations", [])
            file_path = "unknown"
            line = None
            if locations:
                phys = locations[0].get("physicalLocation", {})
                artifact = phys.get("artifactLocation", {})
                file_path = artifact.get("uri", "unknown")
                region = phys.get("region", {})
                line = region.get("startLine")

            findings.append(Finding(
                category=FindingCategory.SECURITY,
                severity=severity,
                confidence=90,  # SAST scan — high confidence
                file=file_path,
                line=line,
                title=f"SAST: {rule_id}",
                body=message[:300] if message else "Security issue detected by static analysis.",
                suggestion=None,
                specialist="snyk_code",
            ))

    log.info(f"Snyk Code found {len(findings)} issues")
    return findings


# ---------------------------------------------------------------------------
# Peer dependency chain check
# ---------------------------------------------------------------------------

_PKG_LINE_RE = re.compile(r'"(@[\w\-]+/[\w\-\.]+|[\w\-\.]+)"\s*:\s*"([^"]+)"')


def _extract_removed_npm_packages(diff: str) -> list[dict]:
    """Parse a unified diff for npm packages removed from package.json files.

    Returns list of {"package": name, "version": ver, "manifest": filename}.
    """
    sections = re.split(r"(?=diff --git )", diff)
    removed: list[dict] = []

    for section in sections:
        # Only look at package.json changes
        header_match = re.search(r"diff --git a/(.*package\.json) b/", section)
        if not header_match:
            continue
        manifest = header_match.group(1)

        minus_pkgs: dict[str, str] = {}
        plus_pkgs: dict[str, str] = {}

        for line in section.splitlines():
            if line.startswith("-") and not line.startswith("---"):
                m = _PKG_LINE_RE.search(line)
                if m:
                    minus_pkgs[m.group(1)] = m.group(2)
            elif line.startswith("+") and not line.startswith("+++"):
                m = _PKG_LINE_RE.search(line)
                if m:
                    plus_pkgs[m.group(1)] = m.group(2)

        # A package is truly removed only if it's in minus but not in plus
        for pkg, ver in minus_pkgs.items():
            if pkg not in plus_pkgs:
                removed.append({"package": pkg, "version": ver, "manifest": manifest})

    return removed


def _get_remaining_packages(repo_dir: str) -> dict[str, str]:
    """Read package.json from repo_dir and return {name: version} of all deps."""
    pkg_path = os.path.join(repo_dir, "package.json")
    try:
        with open(pkg_path) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError) as e:
        log.warning(f"Could not read {pkg_path}: {e}")
        return {}

    remaining: dict[str, str] = {}
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        remaining.update(data.get(section, {}))
    return remaining


def _check_peer_dep_chain(
    removed: list[dict],
    remaining: dict[str, str],
) -> list[Finding]:
    """For each remaining package, check if it peer-depends on any removed package.

    Uses `npm view <pkg>@<ver> peerDependencies --json`.
    Deduplicates: one finding per removed package listing all dependents.
    """
    if not shutil.which("npm"):
        log.info("npm not available, skipping peer dep chain check")
        return []

    removed_names = {r["package"] for r in removed}
    # Map: removed_pkg -> list of remaining pkgs that peer-depend on it
    affected: dict[str, list[str]] = {name: [] for name in removed_names}
    npm_cache: dict[str, dict] = {}

    for pkg, ver in remaining.items():
        # Skip checking packages that were themselves removed
        if pkg in removed_names:
            continue

        peer_deps = _npm_view_peer_deps(pkg, ver, npm_cache)
        for peer_name in peer_deps:
            if peer_name in removed_names:
                affected[peer_name].append(pkg)

    findings: list[Finding] = []
    for removed_pkg, dependents in affected.items():
        if not dependents:
            continue

        # Find the manifest from the removed list
        manifest = "package.json"
        for r in removed:
            if r["package"] == removed_pkg:
                manifest = r["manifest"]
                break

        short_name = removed_pkg.split("/")[-1]
        dep_list = ", ".join(f"`{d.split('/')[-1]}`" for d in sorted(dependents))

        findings.append(Finding(
            category=FindingCategory.DEPENDENCY,
            severity=Severity.HIGH,
            confidence=95,
            file=manifest,
            line=None,
            title=f"Removed `{short_name}` still required as peer dep by {len(dependents)} package(s)",
            body=(
                f"This PR removes `{removed_pkg}` but these remaining packages "
                f"peer-depend on it: {dep_list} ({len(dependents)} total). "
                f"This will cause unmet peer dependency warnings/errors."
            ),
            suggestion=(
                f"Keep `{removed_pkg}` in dependencies, or remove all packages "
                f"that peer-depend on it."
            ),
            specialist="peer_dep_check",
        ))

    return findings


def _npm_view_peer_deps(pkg: str, version: str, cache: dict[str, dict]) -> dict:
    """Run `npm view <pkg>@<version> peerDependencies --json` with caching."""
    cache_key = f"{pkg}@{version}"
    if cache_key in cache:
        return cache[cache_key]

    try:
        result = subprocess.run(
            ["npm", "view", f"{pkg}@{version}", "peerDependencies", "--json"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            peer_deps = json.loads(result.stdout)
            if isinstance(peer_deps, dict):
                cache[cache_key] = peer_deps
                return peer_deps
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as e:
        log.debug(f"npm view failed for {cache_key}: {e}")

    cache[cache_key] = {}
    return {}


def run_peer_dep_check(diff: str, repo_dir: str | None) -> list[Finding]:
    """Top-level peer dependency chain check.

    When packages are removed from package.json, checks if any remaining
    installed packages peer-depend on them.
    """
    if not repo_dir:
        log.info("No repo dir, skipping peer dep check")
        return []

    removed = _extract_removed_npm_packages(diff)
    if not removed:
        return []

    log.info(f"Peer dep check: {len(removed)} removed packages to check")
    remaining = _get_remaining_packages(repo_dir)
    if not remaining:
        log.info("No remaining packages found, skipping peer dep chain check")
        return []

    findings = _check_peer_dep_chain(removed, remaining)
    log.info(f"Peer dep check: {len(findings)} findings")
    return findings
