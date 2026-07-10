"""Watcher daemon — poll repos and auto-review PRs."""

import asyncio
import logging
import signal
import subprocess

from pr_deep_review_bot.config import Settings
from pr_deep_review_bot.watcher.approval import save_pending_result
from pr_deep_review_bot.watcher.poller import filter_prs, list_open_prs
from pr_deep_review_bot.watcher.state import WatcherState

log = logging.getLogger(__name__)


class WatcherDaemon:
    """Long-running daemon that polls repos for new PRs and runs reviews."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.state = WatcherState(settings.watch_state_dir)
        self._shutdown = asyncio.Event()

    async def run(self) -> None:
        """Main loop — poll, filter, review, repeat."""
        repos = self.settings.watch_repos_list
        if not repos:
            log.error("No repos configured. Set DEEP_REVIEW_WATCH_REPOS.")
            return

        log.info(f"Watching {len(repos)} repo(s) in review-only mode: {', '.join(repos)}")
        log.info(f"Poll interval: {self.settings.watch_poll_interval}s")

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._handle_signal)

        while not self._shutdown.is_set():
            await self._poll_cycle()
            try:
                await asyncio.wait_for(
                    self._shutdown.wait(),
                    timeout=self.settings.watch_poll_interval,
                )
            except asyncio.TimeoutError:
                pass  # Normal: timeout means it's time to poll again

        log.info("Watcher stopped.")

    def _handle_signal(self) -> None:
        log.info("Shutdown signal received, finishing current cycle...")
        self._shutdown.set()

    async def _poll_cycle(self) -> None:
        """Run one poll cycle across all watched repos."""
        for repo in self.settings.watch_repos_list:
            if self._shutdown.is_set():
                break
            await self._poll_repo(repo)

    async def _poll_repo(self, repo: str) -> None:
        """Poll a single repo for PRs needing review."""
        log.debug(f"Polling {repo}...")

        prs = list_open_prs(repo)
        if not prs:
            log.debug(f"No open PRs for {repo}")
            return

        filtered = filter_prs(
            prs,
            ignore_authors=self.settings.watch_ignore_authors_list,
            allowed_authors=self.settings.watch_allowed_authors_list or None,
            ignore_drafts=self.settings.watch_ignore_drafts,
            min_changed_files=self.settings.min_changed_files,
        )

        for pr in filtered:
            if self._shutdown.is_set():
                break
            if not self.state.needs_review(repo, pr.number, pr.head_sha):
                log.debug(f"Skipping {repo}#{pr.number} (already reviewed, same SHA)")
                continue

            log.info(f"Reviewing {repo}#{pr.number}: {pr.title}")
            await self._review_pr(repo, pr.number, pr.head_sha, pr.changed_files, pr.title)

    async def _review_pr(
        self, repo: str, pr_number: int, head_sha: str,
        changed_files: int = 0, pr_title: str = "",
    ) -> None:
        """Run the review pipeline for a single PR."""
        self.state.mark_reviewing(repo, pr_number, head_sha)

        # Deferred import to avoid slow startup
        from pr_deep_review_bot.pipeline.orchestrator import run_pipeline

        try:
            # Review-only mode: always dry-run, save result locally (never post to GitHub)
            result = await run_pipeline(repo, pr_number, dry_run=True)

            result_file = save_pending_result(
                self.settings.watch_state_dir, repo, pr_number, result,
            )
            self.state.mark_pending_approval(repo, pr_number, result_file)
            log.info(
                f"Saved review for {repo}#{pr_number}: "
                f"{len(result.findings)} findings → {result_file}"
            )
            _notify(repo, pr_number, pr_title, len(result.findings))
        except Exception:
            log.exception(f"Review failed for {repo}#{pr_number}")
            self.state.mark_failed(repo, pr_number)
            _notify(repo, pr_number, pr_title, findings=None)


def _notify(repo: str, pr_number: int, pr_title: str, findings: int | None) -> None:
    """Send a macOS desktop notification when a review completes or fails."""
    if findings is None:
        title = f"Review failed: {repo}#{pr_number}"
        body = pr_title
    elif findings == 0:
        title = f"Clean PR: {repo}#{pr_number}"
        body = pr_title
    else:
        title = f"{findings} finding(s): {repo}#{pr_number}"
        body = pr_title

    try:
        subprocess.run(
            ["osascript", "-e",
             f'display notification "{body}" with title "{title}"'],
            timeout=5, capture_output=True,
        )
    except Exception:
        log.debug(f"Desktop notification failed for {repo}#{pr_number}")

