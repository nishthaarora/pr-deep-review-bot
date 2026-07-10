"""Write ReviewStats to a JSON file after each run."""

import json
import logging
from pathlib import Path

from pr_deep_review_bot.config import get_settings
from pr_deep_review_bot.types import ReviewStats

log = logging.getLogger(__name__)


def save_metrics(stats: ReviewStats) -> None:
    """Save review stats to the configured metrics output file.

    Args:
        stats: The review stats to persist.
    """
    settings = get_settings()
    output_path = Path(settings.metrics_output)

    try:
        output_path.write_text(
            json.dumps(stats.model_dump(), indent=2) + "\n",
            encoding="utf-8",
        )
        log.info(f"Metrics written to {output_path}")
    except OSError as e:
        log.warning(f"Failed to write metrics to {output_path}: {e}")
