"""Configuration settings for the deep review agent."""

from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent.parent)
_DEFAULT_DATA_DIR = str(Path(_PROJECT_ROOT) / ".data")


class Settings(BaseSettings):
    """Deep review agent configuration."""

    model_config = SettingsConfigDict(
        env_prefix="DEEP_REVIEW_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Model settings
    triage_model: str = Field(default="sonnet", description="Model for triage phase (cheap/fast)")
    specialist_model: str = Field(default="sonnet", description="Model for specialist analysis (powerful)")
    synthesis_model: str = Field(default="haiku", description="Model for synthesis phase (cheap/fast)")

    # Agent settings
    max_turns: int = Field(default=25, description="Max turns per tool-using specialist agent")
    timeout_seconds: int = Field(default=240, description="Timeout per agent call in seconds")
    max_concurrent_specialists: int = Field(default=2, description="Max specialists running in parallel")

    # Confidence thresholds (0-100) — findings below threshold are filtered out
    # Wave 1 (diff-only) findings get verified by Wave 2 (tool-using) specialists,
    # so the final posted findings should have solid repo-level evidence.
    threshold_security: int = Field(default=60, description="Security findings threshold")
    threshold_bug: int = Field(default=70, description="Bug findings threshold")
    threshold_test_gap: int = Field(default=85, description="Test gap findings threshold")
    threshold_dependency: int = Field(default=65, description="Dependency findings threshold")
    threshold_architecture: int = Field(default=65, description="Architecture findings threshold")
    threshold_performance: int = Field(default=75, description="Performance findings threshold")
    threshold_style: int = Field(default=90, description="Style findings threshold")

    # Review settings
    max_comments: int = Field(default=15, description="Max inline comments to post")
    min_changed_files: int = Field(default=2, description="Min changed files for auto-trigger")
    short_circuit_complexity: int = Field(default=2, description="Skip specialists if complexity <= this")

    # GitHub settings
    github_username: str = Field(default="pr-deep-review[bot]", description="Bot username for dedup")

    # Output settings
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(default="INFO", description="Logging level")
    metrics_output: str = Field(default="metrics.json", description="Metrics output file path")
    repos_dir: str = Field(default="", description="Parent directory containing local repo checkouts. If empty, falls back to cloning.")
    learnings_dir: str = Field(default_factory=lambda: f"{_DEFAULT_DATA_DIR}/learnings", description="Directory for per-repo learnings")
    learnings_ttl_days: int = Field(default=90, description="Drop learnings older than this many days (0 = no expiry)")

    # Staging DB settings
    staging_db_enabled: bool = Field(default=False, description="Enable DB-aware schema reviews via MCP postgres-preprod")
    mcp_config_path: str = Field(default="~/.claude/.mcp.json", description="Path to MCP server config file")

    # Watcher settings
    watch_repos: str = Field(default="", description="Comma-separated repos to watch, e.g. 'owner/repo1,owner/repo2'")
    watch_poll_interval: int = Field(default=120, description="Seconds between poll cycles")
    watch_auto_post: bool = Field(default=False, description="False = approval mode, True = auto-post reviews")
    watch_state_dir: str = Field(default_factory=lambda: f"{_DEFAULT_DATA_DIR}/watcher", description="Directory for watcher state and pending reviews")
    watch_ignore_authors: str = Field(default="dependabot[bot],renovate[bot]", description="Comma-separated PR authors to ignore")
    watch_allowed_authors: str = Field(default="", description="Comma-separated PR authors to allow (allowlist). If set, only these authors' PRs are reviewed.")
    watch_ignore_drafts: bool = Field(default=True, description="Skip draft PRs")

    @property
    def watch_repos_list(self) -> list[str]:
        return [s.strip() for s in self.watch_repos.split(",") if s.strip()]

    @property
    def watch_ignore_authors_list(self) -> list[str]:
        return [s.strip() for s in self.watch_ignore_authors.split(",") if s.strip()]

    @property
    def watch_allowed_authors_list(self) -> list[str]:
        return [s.strip() for s in self.watch_allowed_authors.split(",") if s.strip()]

    def get_threshold(self, category: str) -> int:
        """Get confidence threshold for a finding category."""
        thresholds = {
            "security": self.threshold_security,
            "bug": self.threshold_bug,
            "test-gap": self.threshold_test_gap,
            "dependency": self.threshold_dependency,
            "architecture": self.threshold_architecture,
            "performance": self.threshold_performance,
            "style": self.threshold_style,
        }
        return thresholds.get(category, 60)


_settings: Settings | None = None


def get_settings() -> Settings:
    """Get the global settings instance."""
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def reset_settings() -> None:
    """Reset settings (useful for testing)."""
    global _settings
    _settings = None
