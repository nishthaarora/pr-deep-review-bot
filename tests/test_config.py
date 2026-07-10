"""Tests for configuration settings."""

import os
from unittest.mock import patch

from pr_deep_review_bot.config import Settings, get_settings, reset_settings


class TestSettings:
    def test_defaults(self):
        settings = Settings()
        assert settings.triage_model == "sonnet"
        assert settings.specialist_model == "sonnet"
        assert settings.synthesis_model == "haiku"
        assert settings.max_turns == 25
        assert settings.timeout_seconds == 240
        assert settings.max_concurrent_specialists == 2
        assert settings.max_comments == 15
        assert settings.short_circuit_complexity == 2

    def test_threshold_lookup(self):
        settings = Settings()
        assert settings.get_threshold("security") == 60
        assert settings.get_threshold("bug") == 70
        assert settings.get_threshold("test-gap") == 85
        assert settings.get_threshold("dependency") == 65
        assert settings.get_threshold("architecture") == 65
        assert settings.get_threshold("performance") == 75
        assert settings.get_threshold("style") == 90

    def test_threshold_unknown_category(self):
        settings = Settings()
        assert settings.get_threshold("unknown") == 60

    def test_env_override(self):
        with patch.dict(os.environ, {"DEEP_REVIEW_MAX_COMMENTS": "25"}):
            reset_settings()
            settings = get_settings()
            assert settings.max_comments == 25

    def test_get_settings_singleton(self):
        s1 = get_settings()
        s2 = get_settings()
        assert s1 is s2

    def test_reset_settings(self):
        s1 = get_settings()
        reset_settings()
        s2 = get_settings()
        assert s1 is not s2
