"""Typer CLI for the deep review agent."""

import asyncio
import logging
import re
import sys

import typer
from rich.console import Console

from pr_deep_review_bot import __version__
from pr_deep_review_bot.config import get_settings

app = typer.Typer(name="pr-deep-review", help="Multi-agent deep PR reviewer.")
console = Console()


# ANSI color codes for terminal output
_RESET = "\033[0m"
_BOLD = "\033[1m"
_CYAN = "\033[36m"
_GREEN = "\033[32m"
_YELLOW = "\033[33m"
_MAGENTA = "\033[35m"
_DIM = "\033[2m"


class _ColorFormatter(logging.Formatter):
    """Log formatter that highlights key pipeline events with ANSI colors."""

    _REVIEWING_RE = re.compile(r"Reviewing .+#\d+:.+")

    _PHASE_PATTERNS = [
        "DEEP REVIEW START",
        "--- Phase 1:",
        "--- Phase 2:",
        "--- Phase 3:",
        "Phase 2a",
        "Phase 2b",
        "Phase 2c",
        "=== DONE",
    ]

    def format(self, record: logging.LogRecord) -> str:
        msg = super().format(record)
        text = record.getMessage()

        # "Reviewing owner/repo#123: PR title" → bold cyan
        if self._REVIEWING_RE.search(text):
            return f"{_BOLD}{_CYAN}{msg}{_RESET}"

        # Phase transitions → bold yellow
        for pattern in self._PHASE_PATTERNS:
            if pattern in text:
                return f"{_BOLD}{_YELLOW}{msg}{_RESET}"

        # Banner lines (=====) → bold green
        if text.startswith("=") and text.endswith("="):
            return f"{_BOLD}{_GREEN}{msg}{_RESET}"

        return msg


def _setup_logging(verbose: bool) -> None:
    settings = get_settings()
    level = "DEBUG" if verbose else settings.log_level

    handler = logging.StreamHandler()
    handler.setFormatter(_ColorFormatter(
        fmt="%(asctime)s %(levelname)-8s %(name)s — %(message)s",
        datefmt="%H:%M:%S",
    ))

    logging.basicConfig(
        level=getattr(logging, level),
        handlers=[handler],
    )


@app.command()
def review(
    repo: str = typer.Argument(help="Repository in owner/repo format"),
    pr_number: int = typer.Argument(help="Pull request number"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print findings without posting"),
    save_pending: bool = typer.Option(False, "--save-pending", help="Save results to pending folder for later approval"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable debug logging"),
) -> None:
    """Run a deep review on a pull request."""
    _setup_logging(verbose)
    log = logging.getLogger(__name__)

    # Accept full GitHub URLs: https://github.com/owner/repo or https://github.com/owner/repo/
    if repo.startswith(("https://", "http://")):
        parts = repo.rstrip("/").split("/")
        if len(parts) >= 5 and "github" in parts[2]:
            repo = f"{parts[3]}/{parts[4]}"
        else:
            console.print(f"[red]Could not parse repo URL: {repo}[/red]")
            raise typer.Exit(code=1)

    if "/" not in repo:
        console.print(f"[red]Invalid repo format: {repo}. Expected owner/repo[/red]")
        raise typer.Exit(code=1)

    # --save-pending implies dry-run (don't post, just save)
    if save_pending:
        dry_run = True

    console.print(f"[bold]Deep reviewing {repo}#{pr_number}[/bold]")
    if save_pending:
        console.print("[yellow]Results will be saved to pending folder[/yellow]")
    elif dry_run:
        console.print("[yellow]Dry run — findings will not be posted[/yellow]")

    # Pipeline import deferred to avoid slow startup for --help
    from pr_deep_review_bot.pipeline.orchestrator import run_pipeline

    try:
        result = asyncio.run(run_pipeline(repo, pr_number, dry_run=dry_run))
    except Exception as e:
        log.exception("Pipeline failed")
        console.print(f"[red]Pipeline failed: {e}[/red]")
        raise typer.Exit(code=1)

    if save_pending:
        _save_to_pending(repo, pr_number, result)
    else:
        console.print(f"\n[green]Done — {result.stats.total_findings_posted} findings posted[/green]")

    if result.stats.filtered_by_threshold:
        console.print(f"[dim]{result.stats.filtered_by_threshold} filtered by threshold[/dim]")
    if result.stats.filtered_by_dedup:
        console.print(f"[dim]{result.stats.filtered_by_dedup} filtered by dedup[/dim]")
    if result.stats.short_circuited:
        console.print("[dim]Short-circuited (low complexity)[/dim]")


def _save_to_pending(repo: str, pr_number: int, result) -> None:
    """Save review result to the watcher pending folder and update state."""
    import json
    import subprocess

    from pr_deep_review_bot.watcher.approval import save_pending_result
    from pr_deep_review_bot.watcher.state import WatcherState

    settings = get_settings()

    # Fetch head SHA from GitHub
    try:
        out = subprocess.run(
            ["gh", "pr", "view", str(pr_number), "--repo", repo, "--json", "headRefOid"],
            capture_output=True, text=True, check=True,
        )
        head_sha = json.loads(out.stdout).get("headRefOid", "unknown")
    except Exception:
        head_sha = "unknown"

    state = WatcherState(settings.watch_state_dir)
    state.mark_reviewing(repo, pr_number, head_sha)

    result_file = save_pending_result(settings.watch_state_dir, repo, pr_number, result)
    state.mark_pending_approval(repo, pr_number, result_file)

    console.print(
        f"\n[green]Saved {len(result.findings)} findings to pending folder[/green]"
    )
    console.print(f"[dim]{result_file}[/dim]")
    console.print(f"[dim]Approve with: pr-deep-review approve {repo} {pr_number}[/dim]")


@app.command()
def watch(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable debug logging"),
) -> None:
    """Start the watcher daemon to auto-review PRs."""
    _setup_logging(verbose)
    settings = get_settings()

    if not settings.watch_repos_list:
        console.print("[red]No repos configured. Set DEEP_REVIEW_WATCH_REPOS.[/red]")
        raise typer.Exit(code=1)

    mode = "auto-post" if settings.watch_auto_post else "approval"
    console.print(f"[bold]Starting watcher daemon ({mode} mode)[/bold]")
    console.print(f"Watching: {', '.join(settings.watch_repos_list)}")
    console.print(f"Poll interval: {settings.watch_poll_interval}s")
    console.print("[dim]Press Ctrl+C to stop[/dim]\n")

    from pr_deep_review_bot.watcher.daemon import WatcherDaemon

    daemon = WatcherDaemon(settings)
    try:
        asyncio.run(daemon.run())
    except KeyboardInterrupt:
        console.print("\n[yellow]Watcher stopped.[/yellow]")


@app.command()
def pending() -> None:
    """List pending reviews awaiting approval."""
    settings = get_settings()

    from pr_deep_review_bot.watcher.approval import list_pending
    from pr_deep_review_bot.watcher.state import WatcherState

    state = WatcherState(settings.watch_state_dir)
    items = list_pending(state)

    if not items:
        console.print("[dim]No pending reviews.[/dim]")
        return

    for item in items:
        count = item.get("finding_count", "?")
        preview = item.get("summary_preview", "")
        console.print(
            f"[bold]{item['repo']}#{item['pr_number']}[/bold] "
            f"({item['head_sha']}) — {count} findings"
        )
        if preview:
            console.print(f"  [dim]{preview}[/dim]")


@app.command()
def approve(
    repo: str = typer.Argument(help="Repository in owner/repo format"),
    pr_number: int = typer.Argument(help="Pull request number"),
) -> None:
    """Post a pending review to GitHub."""
    settings = get_settings()

    from pr_deep_review_bot.watcher.approval import approve_review
    from pr_deep_review_bot.watcher.state import WatcherState

    state = WatcherState(settings.watch_state_dir)
    if approve_review(state, repo, pr_number):
        console.print(f"[green]Posted review for {repo}#{pr_number}[/green]")
    else:
        console.print(f"[red]No pending review for {repo}#{pr_number}[/red]")
        raise typer.Exit(code=1)


@app.command()
def reject(
    repo: str = typer.Argument(help="Repository in owner/repo format"),
    pr_number: int = typer.Argument(help="Pull request number"),
) -> None:
    """Discard a pending review."""
    settings = get_settings()

    from pr_deep_review_bot.watcher.approval import reject_review
    from pr_deep_review_bot.watcher.state import WatcherState

    state = WatcherState(settings.watch_state_dir)
    if reject_review(state, repo, pr_number):
        console.print(f"[yellow]Rejected review for {repo}#{pr_number}[/yellow]")
    else:
        console.print(f"[red]No pending review for {repo}#{pr_number}[/red]")
        raise typer.Exit(code=1)


@app.command()
def version() -> None:
    """Print version info."""
    console.print(f"pr-deep-review v{__version__}")
