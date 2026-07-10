"""Tests for the peer dependency chain checker in deterministic.py."""

import json
from unittest.mock import mock_open, patch

import pytest

from pr_deep_review_bot.pipeline.deterministic import (
    _check_peer_dep_chain,
    _extract_removed_npm_packages,
    _get_remaining_packages,
    run_peer_dep_check,
)
from pr_deep_review_bot.types import FindingCategory, Severity


# -- Fixtures ----------------------------------------------------------------

PACKAGE_JSON_DIFF = """\
diff --git a/package.json b/package.json
index abc1234..def5678 100644
--- a/package.json
+++ b/package.json
@@ -10,8 +10,6 @@
     "react": "^17.0.2",
-    "@pluralsight/ps-design-system-normalize": "^7.0.4",
-    "@pluralsight/ps-design-system-theme": "^5.1.0",
     "@pluralsight/ps-design-system-drawer": "^13.1.2",
     "lodash": "^4.17.21"
"""

VERSION_CHANGE_DIFF = """\
diff --git a/package.json b/package.json
index abc1234..def5678 100644
--- a/package.json
+++ b/package.json
@@ -10,7 +10,7 @@
-    "lodash": "^4.17.20",
+    "lodash": "^4.17.21",
"""

NO_MANIFEST_DIFF = """\
diff --git a/src/app.js b/src/app.js
index abc1234..def5678 100644
--- a/src/app.js
+++ b/src/app.js
@@ -1,3 +1,4 @@
+import React from 'react';
 console.log('hello');
"""


# -- _extract_removed_npm_packages ------------------------------------------

def test_extract_npm_removals():
    """Parses package.json diff and finds removed packages."""
    removed = _extract_removed_npm_packages(PACKAGE_JSON_DIFF)
    names = {r["package"] for r in removed}
    assert "@pluralsight/ps-design-system-normalize" in names
    assert "@pluralsight/ps-design-system-theme" in names
    assert len(removed) == 2
    assert removed[0]["manifest"] == "package.json"


def test_version_change_not_flagged():
    """Same pkg in both - and + lines = version change, not removal."""
    removed = _extract_removed_npm_packages(VERSION_CHANGE_DIFF)
    assert removed == []


def test_no_removals_returns_empty():
    """Diff without manifest changes returns empty list."""
    removed = _extract_removed_npm_packages(NO_MANIFEST_DIFF)
    assert removed == []


# -- _get_remaining_packages -------------------------------------------------

def test_get_remaining_packages(tmp_path):
    pkg = {
        "dependencies": {"react": "^17.0.2", "@pluralsight/ps-design-system-drawer": "^13.1.2"},
        "devDependencies": {"jest": "^27.0.0"},
    }
    (tmp_path / "package.json").write_text(json.dumps(pkg))
    remaining = _get_remaining_packages(str(tmp_path))
    assert "react" in remaining
    assert "@pluralsight/ps-design-system-drawer" in remaining
    assert "jest" in remaining


def test_get_remaining_packages_missing_file(tmp_path):
    remaining = _get_remaining_packages(str(tmp_path))
    assert remaining == {}


# -- _check_peer_dep_chain --------------------------------------------------

def _mock_npm_view(pkg, ver, cache):
    """Simulate npm view returning peer deps for PSDS packages."""
    peer_map = {
        "@pluralsight/ps-design-system-drawer": {
            "@pluralsight/ps-design-system-normalize": "^7.0.0",
            "@pluralsight/ps-design-system-theme": "^5.0.0",
        },
        "@pluralsight/ps-design-system-dialog": {
            "@pluralsight/ps-design-system-normalize": "^7.0.0",
            "@pluralsight/ps-design-system-theme": "^5.0.0",
        },
        "react": {},
        "lodash": {},
    }
    result = peer_map.get(pkg, {})
    cache[f"{pkg}@{ver}"] = result
    return result


def test_peer_dep_chain_detected():
    """Mock npm view returns peer dep on removed pkg -> finding created."""
    removed = [
        {"package": "@pluralsight/ps-design-system-normalize", "version": "^7.0.4", "manifest": "package.json"},
    ]
    remaining = {
        "@pluralsight/ps-design-system-drawer": "^13.1.2",
        "react": "^17.0.2",
    }

    with patch(
        "pr_deep_review_bot.pipeline.deterministic._npm_view_peer_deps",
        side_effect=_mock_npm_view,
    ):
        findings = _check_peer_dep_chain(removed, remaining)

    assert len(findings) == 1
    f = findings[0]
    assert f.severity == Severity.HIGH
    assert f.confidence == 95
    assert "ps-design-system-drawer" in f.body
    assert f.specialist == "peer_dep_check"


def test_deduplicates_findings():
    """20 packages needing same peer dep produces 1 consolidated finding."""
    removed = [
        {"package": "@pluralsight/ps-design-system-normalize", "version": "^7.0.4", "manifest": "package.json"},
    ]
    # 20 packages that all peer-depend on normalize
    remaining = {f"@pluralsight/ps-design-system-pkg-{i}": "^1.0.0" for i in range(20)}

    def mock_npm(pkg, ver, cache):
        result = {"@pluralsight/ps-design-system-normalize": "^7.0.0"}
        cache[f"{pkg}@{ver}"] = result
        return result

    with patch(
        "pr_deep_review_bot.pipeline.deterministic._npm_view_peer_deps",
        side_effect=mock_npm,
    ):
        findings = _check_peer_dep_chain(removed, remaining)

    # Should be exactly 1 finding (deduplicated), listing all 20 packages
    assert len(findings) == 1
    assert "20" in findings[0].title


def test_no_npm_fallback():
    """If npm not available, returns empty list."""
    removed = [
        {"package": "@pluralsight/ps-design-system-normalize", "version": "^7.0.4", "manifest": "package.json"},
    ]
    remaining = {"@pluralsight/ps-design-system-drawer": "^13.1.2"}

    with patch("shutil.which", return_value=None):
        findings = _check_peer_dep_chain(removed, remaining)

    assert findings == []


# -- run_peer_dep_check (top-level) -----------------------------------------

def test_no_repo_dir_fallback():
    """If repo_dir is None, returns empty list."""
    findings = run_peer_dep_check(PACKAGE_JSON_DIFF, None)
    assert findings == []


def test_finding_format():
    """Correct severity=HIGH, confidence=95, specialist='peer_dep_check'."""
    removed = [
        {"package": "@pluralsight/ps-design-system-normalize", "version": "^7.0.4", "manifest": "package.json"},
    ]
    remaining = {"@pluralsight/ps-design-system-drawer": "^13.1.2"}

    with patch(
        "pr_deep_review_bot.pipeline.deterministic._npm_view_peer_deps",
        side_effect=_mock_npm_view,
    ):
        findings = _check_peer_dep_chain(removed, remaining)

    assert len(findings) == 1
    f = findings[0]
    assert f.category == FindingCategory.DEPENDENCY
    assert f.severity == Severity.HIGH
    assert f.confidence == 95
    assert f.specialist == "peer_dep_check"
    assert f.file == "package.json"
    assert f.suggestion is not None
