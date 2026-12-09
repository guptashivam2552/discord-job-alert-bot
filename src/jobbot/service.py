"""Runs a SearchQuery against every source and returns the jobs that match."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .filters import matches
from .http import BlockedError, HttpError
from .models import Job, SearchQuery
from .sources.base import JobSource, SourceError
from .util import utcnow

log = logging.getLogger(__name__)

RESULT_TTL = 10 * 60
ERROR_TTL = 5 * 60


@dataclass
class CollectResult:
    jobs: list[Job] = field(default_factory=list)
    ok_sources: set[str] = field(default_factory=set)
    errors: dict[str, SourceError] = field(default_factory=dict)
    attempted: set[str] = field(default_factory=set)


@dataclass
class EnrichResult:
    accepted: list[Job] = field(default_factory=list)
    rejected: list[Job] = field(default_factory=list)  # looked at and not a match
    deferred: list[Job] = field(default_factory=list)  # not looked at (budget or error)


def sort_jobs(jobs: list[Job]) -> list[Job]:
    """Newest first; jobs with no date go last."""
    return sorted(
        jobs, key=lambda j: (j.posted_at is None, -j.posted_at.timestamp() if j.posted_at else 0.0)
    )


class JobService:
    def __init__(self, sources: list[JobSource]) -> None:
        self.sources = sources
        self._by_name = {s.name: s for s in sources}
        self._cache: dict[tuple[str, str, int], tuple[float, list[Job] | None, SourceError | None]] = {}
        self._locks: dict[tuple[str, str, int], asyncio.Lock] = defaultdict(asyncio.Lock)

    def source(self, name: str) -> JobSource | None:
        return self._by_name.get(name)

    async def _fetch(self, source: JobSource, query: SearchQuery, window: timedelta) -> list[Job]:
        search = query.cache_key
        if source.uses_companies and query.companies:
            # Only sources that search by company need the company list in the cache key.
            search += "|companies=" + ",".join(query.companies).casefold()
        key = (source.name, search, int(window.total_seconds() // 900))
        async with self._locks[key]:
            cached = self._cache.get(key)
            if cached and cached[0] > time.monotonic():
                if cached[2]:
                    raise cached[2]
                return cached[1] or []
            try:
                jobs = await source.fetch(query, window)
            except SourceError as exc:
                self._remember(key, None, exc, ERROR_TTL)
                raise
            except BlockedError as exc:
                err = SourceError(source.name, f"blocked ({exc.status})", blocked=True)
                self._remember(key, None, err, ERROR_TTL)
                raise err from exc
            except (HttpError, ValueError, KeyError, TypeError, AttributeError) as exc:
                err = SourceError(source.name, str(exc)[:200])
                log.warning("source %s failed: %s", source.name, exc)
                self._remember(key, None, err, ERROR_TTL)
                raise err from exc
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one broken parser must not stop the others
                log.exception("source %s crashed", source.name)
                err = SourceError(source.name, f"unexpected error: {exc.__class__.__name__}")
                self._remember(key, None, err, ERROR_TTL)
                raise err from exc
            self._remember(key, jobs, None, RESULT_TTL)
            return jobs

    def _remember(
        self,
        key: tuple[str, str, int],
        jobs: list[Job] | None,
        error: SourceError | None,
        ttl: float,
    ) -> None:
        now = time.monotonic()
        if len(self._cache) > 400:
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
            self._locks = defaultdict(
                asyncio.Lock, {k: lock for k, lock in self._locks.items() if lock.locked()}
            )
        self._cache[key] = (now + ttl, jobs, error)

    async def collect(
        self,
        query: SearchQuery,
        windows: dict[str, timedelta] | timedelta,
        *,
        now: datetime | None = None,
        include_undated: bool = True,
    ) -> CollectResult:
        now = now or utcnow()
        result = CollectResult()
        active = [
            s for s in self.sources if s.supports(query) and (include_undated or not s.undated)
        ]

        def window_for(source: JobSource) -> timedelta:
            return windows if isinstance(windows, timedelta) else windows.get(source.name, timedelta(hours=1, minutes=5))

        async def run(source: JobSource) -> tuple[JobSource, list[Job] | SourceError]:
            try:
                return source, await self._fetch(source, query, window_for(source))
            except SourceError as exc:
                return source, exc

        outcomes = await asyncio.gather(*(run(s) for s in active))
        collected: dict[tuple[str, str, str], Job] = {}
        for source, outcome in outcomes:
            result.attempted.add(source.name)
            if isinstance(outcome, SourceError):
                result.errors[source.name] = outcome
                jobs = outcome.jobs
            else:
                result.ok_sources.add(source.name)
                jobs = outcome

            window = window_for(source)
            matched = 0
            duplicates = 0

            for job in jobs:
                if matches(job, query, now=now, window=window):
                    matched += 1
                    if job.dedupe_key in collected:
                        duplicates += 1
                    collected.setdefault(job.dedupe_key, job)

            status = "SUCCESS"
            if isinstance(outcome, SourceError):
                status = (
                    "PARTIAL" if outcome.partial else
                    "COOLDOWN" if outcome.cooldown else
                    "BLOCKED" if outcome.blocked else "FAILED"
                )

            log.info(
                "search_stats source=%s locations=%s status=%s "
                "lookback=%dm fetched=%d matched=%d filtered=%d "
                "duplicates=%d retained=%d",
                source.name, query.locations, status,
                int(window.total_seconds() / 60),
                len(jobs), matched, len(jobs) - matched,
                duplicates, matched - duplicates,
            )
        result.jobs = sort_jobs(list(collected.values()))
        return result

    async def enrich(
        self,
        jobs: list[Job],
        query: SearchQuery,
        *,
        budget: int,
        now: datetime | None = None,
        memo: dict[str, Job | None] | None = None,
    ) -> EnrichResult:
        """Fetch the extra detail some sources need (e.g. Instahyre's experience range),
        then re-apply the filters. At most `budget` detail requests are made.

        `memo` (one per hourly run, shared by all watches) keeps detail results by job uid, so a
        job is read at most once per run. A memo hit costs no budget. Matching is always re-applied."""
        now = now or utcnow()
        out = EnrichResult()
        used = 0
        stop = False
        for job in jobs:
            if not job.needs_detail:
                out.accepted.append(job)
                continue
            if memo is not None and job.uid in memo:
                known = memo[job.uid]
                if known is None or known.needs_detail or not matches(known, query, now=now):
                    out.rejected.append(job)
                else:
                    out.accepted.append(known)
                continue
            source = self._by_name.get(job.source)
            if source is None or stop or used >= budget:
                # Still post; the card will simply have no experience line.
                if matches(job, query, now=now):
                    out.accepted.append(job)
                else:
                    out.rejected.append(job)
                continue
            used += 1
            try:
                enriched = await source.enrich(job)
            except BlockedError:
                stop = True
                if matches(job, query, now=now):
                    out.accepted.append(job)
                else:
                    out.rejected.append(job)
                continue
            except (HttpError, ValueError, KeyError, TypeError, AttributeError) as exc:
                log.warning("could not enrich %s: %s", job.uid, exc)
                if matches(job, query, now=now):
                    out.accepted.append(job)
                else:
                    out.rejected.append(job)
                continue
            if memo is not None:
                memo[job.uid] = enriched
            if enriched is None or enriched.needs_detail or not matches(enriched, query, now=now):
                out.rejected.append(job)
            else:
                out.accepted.append(enriched)
        out.accepted = sort_jobs(out.accepted)
        return out

    async def search(
        self,
        query: SearchQuery,
        since: timedelta,
        *,
        enrich_budget: int = 8,
        include_undated: bool = True,
    ) -> tuple[list[Job], dict[str, SourceError]]:
        """One-off search for /jobs. Does not touch the database.

        With include_undated=False, sources that publish no posting date (Instahyre) are skipped,
        so every result was really posted inside the window."""
        now = utcnow()
        collected = await self.collect(query, since, now=now, include_undated=include_undated)
        enriched = await self.enrich(collected.jobs, query, budget=enrich_budget, now=now)
        return enriched.accepted, collected.errors
