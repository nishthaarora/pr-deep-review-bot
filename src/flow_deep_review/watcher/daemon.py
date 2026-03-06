"""Watcher daemon — poll repos and auto-review PRs."""

import asyncio
import logging
import signal

from flow_deep_review.config import Settings
from flow_deep_review.watcher.approval import save_pending_result
from flow_deep_review.watcher.poller import filter_prs, list_open_prs
from flow_deep_review.watcher.state import WatcherState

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

        mode = "auto-post" if self.settings.watch_auto_post else "approval"
        log.info(f"Watching {len(repos)} repo(s) in {mode} mode: {', '.join(repos)}")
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
        from flow_deep_review.pipeline.orchestrator import run_pipeline

        try:
            if self.settings.watch_auto_post:
                # Auto-post mode: run pipeline normally
                result = await run_pipeline(repo, pr_number, dry_run=False)
                self.state.mark_posted(repo, pr_number)
                log.info(
                    f"Posted review for {repo}#{pr_number}: "
                    f"{result.stats.total_findings_posted} findings"
                )
            else:
                # Approval mode: dry-run, save result for manual approval
                result = await run_pipeline(repo, pr_number, dry_run=True)

                # Auto-approve small PRs or clean reviews (no findings)
                if changed_files < 2 or not result.findings:
                    result_posted = await self._auto_approve(
                        repo, pr_number, pr_title, result,
                    )
                    if result_posted:
                        return

                result_file = save_pending_result(
                    self.settings.watch_state_dir, repo, pr_number, result,
                )
                self.state.mark_pending_approval(repo, pr_number, result_file)
                log.info(
                    f"Saved pending review for {repo}#{pr_number}: "
                    f"{len(result.findings)} findings → {result_file}"
                )
        except Exception:
            log.exception(f"Review failed for {repo}#{pr_number}")
            self.state.mark_failed(repo, pr_number)

    async def _auto_approve(
        self, repo: str, pr_number: int, pr_title: str, result,
    ) -> bool:
        """Auto-approve a clean review — approve on GitHub and skip pending state."""
        from flow_deep_review.github.comment_poster import approve_pr

        try:
            body = await _generate_approval_message(pr_title, result.summary)
            approved = approve_pr(repo, pr_number, body=body)
            if not approved:
                return False
            self.state.mark_posted(repo, pr_number)
            log.info(
                f"Auto-approved {repo}#{pr_number}: "
                f"small PR with no findings, approved on GitHub"
            )
            return True
        except Exception:
            log.warning(
                f"Auto-approve failed for {repo}#{pr_number}, "
                f"falling back to pending"
            )
            return False


async def _generate_approval_message(pr_title: str, summary: str) -> str:
    """Generate a short, positive approval message based on the PR title and summary."""
    from flow_deep_review.agents.sdk_client import run_agent

    result = await run_agent(
        system_prompt=(
            "You are a code reviewer writing a short PR approval comment. "
            "Rules:\n"
            "1. Write EXACTLY 2-3 sentences. No more.\n"
            "2. Reference the specific changes from the PR title.\n"
            "3. Be positive and professional — compliment the work.\n"
            "4. NEVER ask questions. NEVER request more information.\n"
            "5. No markdown headers or bullet points.\n"
            "6. Just output the approval text, nothing else."
        ),
        user_prompt=(
            f"PR title: {pr_title}\n"
            f"Review summary: {summary}\n\n"
            f"Write a 2-3 sentence approval comment for this PR."
        ),
        model="haiku",
        max_turns=1,
        timeout_seconds=15,
    )

    text = (result.get("result") or "").strip()

    # Guard: if the model asks a question or produces garbage, use fallback
    if result["error"] or not text or "?" in text or len(text) < 20:
        log.warning(f"Approval message generation failed or produced bad output, using fallback")
        return f"Clean PR — {pr_title}. LGTM!"

    return text
