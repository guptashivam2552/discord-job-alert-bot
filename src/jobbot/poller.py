"""The hourly run: find new jobs for every enabled watch and hand them to a publisher."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

from .models import Job, Watch
from .service import JobService, sort_jobs
from .store import Store
from .util import utcnow

log = logging.getLogger(__name__)

MIN_WINDOW = timedelta(minutes=65)
MAX_WINDOW = timedelta(hours=24)
ENRICH_BUDGET_PER_RUN = 25
OUTAGE_NOTICE_AFTER = 3  # consecutive failed runs before the channels are told once


class Publisher(Protocol):
    async def post_jobs(self, watch: Watch, jobs: list[Job]) -> bool:
        """Send all the jobs to the watch's channel. False if it could not be delivered."""

    async def post_notice(self, channel_id: int, text: str) -> None: ...


class Emailer(Protocol):
    async def send_watch_email(self, watch: Watch, jobs: list[Job]) -> bool:
        """E-mail the jobs to the watch's addresses. Best effort."""


@dataclass
class RunReport:
    watches: int = 0
    posted: int = 0
    baselined: int = 0
    errors: dict[str, str] = field(default_factory=dict)
    db_ops: int = 0


def window_for(last_ok: datetime | None, now: datetime) -> timedelta:
    """How far back a source should be asked to look: since it last worked, within bounds."""
    if last_ok is None:
        return MIN_WINDOW
    gap = now - last_ok + timedelta(minutes=5)
    return max(MIN_WINDOW, min(MAX_WINDOW, gap))


class Poller:
    def __init__(
        self,
        service: JobService,
        store: Store,
        publisher: Publisher,
        emailer: Emailer | None = None,
    ) -> None:
        self.service = service
        self.store = store
        self.publisher = publisher
        self.emailer = emailer
        self._email_tasks: set[asyncio.Task[None]] = set()

    def _queue_email(self, watch: Watch, jobs: list[Job]) -> None:
        """Send the e-mail in the background so it can never hold up Discord or the next watch."""
        if self.emailer is None or not watch.emails or not jobs:
            return
        try:
            task = asyncio.create_task(self._send_email(watch, list(jobs)))
        except RuntimeError:  # no running loop; nothing sensible to do
            return
        self._email_tasks.add(task)
        task.add_done_callback(self._email_tasks.discard)

    async def _send_email(self, watch: Watch, jobs: list[Job]) -> None:
        try:
            assert self.emailer is not None
            await self.emailer.send_watch_email(watch, jobs)
        except Exception:  # noqa: BLE001
            log.exception("e-mail for watch %s failed", watch.id)

    async def drain_emails(self, timeout: float | None = None) -> None:
        """Wait for e-mails still being sent (used when shutting down and in tests)."""
        pending = list(self._email_tasks)
        if pending:
            await asyncio.wait(pending, timeout=timeout)

    async def run_once(self) -> RunReport:
        report = RunReport()
        ops_before = self.store.ops
        watches = self.store.enabled_watches()
        report.watches = len(watches)
        if not watches:
            return report

        now = utcnow()
        windows = {
            s.name: window_for(self.store.status(s.name).last_ok_at, now) for s in self.service.sources
        }
        attempted: set[str] = set()
        failed: dict[str, str] = {}
        budget = ENRICH_BUDGET_PER_RUN

        for watch in watches:
            try:
                budget = await self._run_watch(watch, windows, now, budget, attempted, failed, report)
            except Exception:  # noqa: BLE001 - one broken watch must not stop the others
                log.exception("watch %s failed", watch.id)

        await self._update_status(attempted, failed, now, watches)
        await self.store.prune_if_due()
        report.errors = failed
        report.db_ops = self.store.ops - ops_before
        return report

    async def _run_watch(
        self,
        watch: Watch,
        windows: dict[str, timedelta],
        now: datetime,
        budget: int,
        attempted: set[str],
        failed: dict[str, str],
        report: RunReport,
    ) -> int:
        collected = await self.service.collect(watch.query, windows, now=now)
        attempted |= collected.attempted
        for name, err in collected.errors.items():
            failed[name] = str(err)
        channel = watch.channel_id

        # Sources without timestamps: the first time we see one for this watch, just remember
        # what is already listed so the channel is not flooded with the whole catalogue.
        baseline_rows: list[tuple[int, str]] = []
        baseline_uids: list[str] = []
        for name in collected.ok_sources:
            source = self.service.source(name)
            if source is None or not source.undated or self.store.has_baseline(watch.id, name):
                continue
            baseline_rows.append((watch.id, name))
            baseline_uids += [j.uid for j in collected.jobs if j.source == name]
        if baseline_rows:
            await self.store.mark_seen(channel, baseline_uids)
            await self.store.add_baselines(baseline_rows)
            report.baselined += len(baseline_uids)
        baselined_sources = {name for _, name in baseline_rows}

        fresh = [
            j
            for j in collected.jobs
            if j.source not in baselined_sources and not self.store.is_seen(channel, j.uid)
        ]
        if not fresh:
            return budget

        needing = sum(1 for j in fresh if j.needs_detail)
        enriched = await self.service.enrich(fresh, watch.query, budget=budget, now=now)
        budget = max(0, budget - min(needing, budget))
        accepted = sort_jobs(enriched.accepted)
        decided = [j.uid for j in accepted] + [j.uid for j in enriched.rejected]

        if not accepted:
            await self.store.mark_seen(channel, decided)
            return budget

        delivered = await self.publisher.post_jobs(watch, accepted)
        if delivered:
            await self.store.mark_seen(channel, decided)
            report.posted += len(accepted)
            # Only after Discord has them, and from the same list: nothing is recomputed.
            self._queue_email(watch, accepted)
        else:
            log.warning("could not deliver jobs for watch %s; will retry next run", watch.id)
        return budget

    async def _update_status(
        self,
        attempted: set[str],
        failed: dict[str, str],
        now: datetime,
        watches: list[Watch],
    ) -> None:
        if not attempted:
            return
        for name in attempted:
            status = self.store.status(name)
            if name in failed:
                status.consecutive_failures += 1
                status.last_error = failed[name][:300]
                status.last_error_at = now
                if status.consecutive_failures >= OUTAGE_NOTICE_AFTER and not status.notified:
                    status.notified = True
                    await self._announce_outage(name, status.last_error, watches)
            else:
                status.last_ok_at = now
                status.consecutive_failures = 0
                status.last_error = None
                status.notified = False
        await self.store.save_statuses(attempted)

    async def _announce_outage(self, source: str, error: str | None, watches: list[Watch]) -> None:
        text = (
            f"Heads up: the **{source}** job source has failed {OUTAGE_NOTICE_AFTER} runs in a row "
            f"({error or 'unknown error'}). Other sources keep working and the bot will keep retrying."
        )
        for channel_id in sorted({w.channel_id for w in watches}):
            try:
                await self.publisher.post_notice(channel_id, text)
            except Exception:  # noqa: BLE001
                log.exception("could not send outage notice to %s", channel_id)
