"""Load and format external markdown prompt templates."""

import logging
from pathlib import Path

log = logging.getLogger(__name__)

# Prompts directory at the repo root (sibling of src/)
PROMPTS_DIR = Path(__file__).resolve().parent.parent.parent.parent / "prompts"


def load_prompt(name: str, **kwargs: str) -> str:
    """Load a prompt template from the prompts/ directory and format it.

    Args:
        name: Template name without extension, e.g. "system_triage".
        **kwargs: Placeholder values to substitute via str.format().

    Returns:
        The formatted prompt string.

    Raises:
        FileNotFoundError: If the template file doesn't exist.
    """
    path = PROMPTS_DIR / f"{name}.md"
    if not path.exists():
        raise FileNotFoundError(f"Prompt template not found: {path}")

    template = path.read_text(encoding="utf-8")

    if kwargs:
        # Use manual replacement instead of str.format() because templates
        # contain JSON examples with literal braces like {"findings": [...]}
        # that str.format() interprets as placeholders.
        result = template
        for key, value in kwargs.items():
            result = result.replace(f"{{{key}}}", str(value))
        return result

    return template


def list_prompts() -> list[str]:
    """List available prompt template names."""
    if not PROMPTS_DIR.exists():
        return []
    return sorted(p.stem for p in PROMPTS_DIR.glob("*.md"))
