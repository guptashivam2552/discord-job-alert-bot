"""The hourly run: find new jobs for every enabled watch and hand them to a publisher.

Channel watches post to Discord (and optionally e-mail). Company watches deliver by e-mail,
Discord, or both, as chosen per watch. Both kinds share the same fetch, filter and seen logic."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

from .companies import job_in_companies
from .models import Job, Watch
from .service import CollectResult, JobService, sort_jobs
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

    def _runnable(self, watch: Watch) -> bool:
        # An e-mail-only company watch cannot deliver anything without an e-mailer. Skipping it keeps
        # its jobs unseen, so they are delivered once e-mail is configured.
        if watch.is_company_watch and watch.delivery == "email" and self.emailer is None:
            return False
        return True

    async def run_once(self) -> RunReport:
        report = RunReport()
        ops_before = self.store.ops
        watches = [w for w in self.store.enabled_watches() if self._runnable(w)]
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
        # Compute once per run: watches with the same search share one collect, and a job's
        # detail page is read at most once, however many watches it matches.
        collect_memo: dict[tuple[str, tuple[str, ...]], CollectResult] = {}
        enrich_memo: dict[str, Job | None] = {}

        for watch in watches:
            try:
                budget = await self._run_watch(
                    watch, windows, now, budget, attempted, failed, report, collect_memo, enrich_memo
                )
            except Exception:  # noqa: BLE001 - one broken watch must not stop the others
                log.exception("watch %s failed", watch.id)

        channel_watches = [w for w in watches if not w.is_company_watch]
        await self._update_status(attempted, failed, now, channel_watches)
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
        collect_memo: dict[tuple[str, tuple[str, ...]], CollectResult],
        enrich_memo: dict[str, Job | None],
    ) -> int:
        memo_key = (watch.query.cache_key, tuple(watch.query.companies))
        collected = collect_memo.get(memo_key)
        if collected is None:
            collected = await self.service.collect(watch.query, windows, now=now)
            collect_memo[memo_key] = collected
        attempted |= collected.attempted
        for name, err in collected.errors.items():
            if err.cooldown and not err.partial:
                log.info(
                    "watch %s: %s skipped during cooldown",
                    watch.id, name
                )
                if name not in failed:
                    failed[name] = str(err)
            else:
                failed[name] = str(err)

        scope = watch.seen_scope
        # A company watch keeps only jobs from its companies. Channel watches keep everything.
        candidates = [
            j for j in collected.jobs
            if not watch.is_company_watch or job_in_companies(j.company, watch.companies)
        ]

        # Sources without timestamps: the first time we see one for this watch, just remember
        # what is already listed so nothing old is posted or e-mailed.
        baseline_rows: list[tuple[int, str]] = []
        baseline_uids: list[str] = []
        for name in collected.ok_sources:
            source = self.service.source(name)
            if source is None or not source.undated or self.store.has_baseline(watch.id, name):
                continue
            baseline_rows.append((watch.id, name))
            baseline_uids += [j.uid for j in candidates if j.source == name]
        if baseline_rows:
            await self.store.mark_seen(scope, baseline_uids)
            await self.store.add_baselines(baseline_rows)
            report.baselined += len(baseline_uids)
        baselined_sources = {name for _, name in baseline_rows}

        fresh = [
            j
            for j in candidates
            if j.source not in baselined_sources and not self.store.is_seen(scope, j.uid)
        ]
        log.info(
            "watch_stats watch=%s locations=%s collected=%d "
            "candidates=%d baselined=%d already_seen=%d fresh=%d",
            watch.id, watch.query.locations, len(collected.jobs),
            len(candidates), len(baseline_uids),
            sum(
                1 for j in candidates
                if j.source not in baselined_sources
                and self.store.is_seen(scope, j.uid)
            ),
            len(fresh),
        )

        if not fresh:
            return budget

        needing = sum(1 for j in fresh if j.needs_detail and j.uid not in enrich_memo)
        enriched = await self.service.enrich(
            fresh, watch.query, budget=budget, now=now, memo=enrich_memo
        )
        budget = max(0, budget - min(needing, budget))
        accepted = sort_jobs(enriched.accepted)
        decided = [j.uid for j in accepted] + [j.uid for j in enriched.rejected]

        log.info(
            "enrich_stats watch=%s locations=%s fresh=%d "
            "accepted=%d rejected=%d deferred=%d budget_remaining=%d",
            watch.id, watch.query.locations, len(fresh),
            len(accepted), len(enriched.rejected),
            len(enriched.deferred), budget,
        )

        if not accepted:
            await self.store.mark_seen(scope, decided)
            return budget

        wants_discord = watch.delivers_to_discord
        wants_email = watch.delivers_by_email

        to_post: list[Job] = []
        if wants_discord:
            # A company watch skips jobs its channel already got from a channel watch.
            to_post = [j for j in accepted if not self.store.is_seen(watch.channel_id, j.uid)]
            if to_post:
                delivered = await self.publisher.post_jobs(watch, to_post)
                if not delivered:
                    # Nothing is marked and no e-mail is sent, so the retry next hour delivers both.
                    log.warning("could not deliver jobs for watch %s; will retry next run", watch.id)
                    return budget
                report.posted += len(to_post)

                delivered_at = utcnow()
                for job in to_post:
                    if job.source != "linkedin":
                        continue

                    age_minutes = (
                        max(0, int(
                            (delivered_at - job.posted_at).total_seconds() / 60
                        ))
                        if job.posted_at is not None else None
                    )

                    log.info(
                        "freshness_stats source=linkedin watch=%s "
                        "job_id=%s age_minutes=%s",
                        watch.id, job.job_id,
                        age_minutes if age_minutes is not None else "unknown",
                    )
                log.info(
                    "delivery_stats watch=%s locations=%s posted=%d",
                    watch.id, watch.query.locations, len(to_post)
                )

        await self.store.mark_seen(scope, decided)
        if wants_discord and watch.is_company_watch and to_post:
            await self.store.mark_seen(watch.channel_id, [j.uid for j in to_post])
        if wants_email:
            # Only after the Discord step, and from the same list: nothing is recomputed.
            self._queue_email(watch, accepted)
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
                if failed[name].startswith(f"{name}: COOLDOWN:"):
                    continue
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
        for channel_id in sorted({w.channel_id for w in watches if not w.is_company_watch}):
            try:
                await self.publisher.post_notice(channel_id, text)
            except Exception:  # noqa: BLE001
                log.exception("could not send outage notice to %s", channel_id)
