"""Workday public career-site CXS JSON (keyless, per-company hosts).

There is no global Workday board. Each employer has its own
`{tenant}.wd{N}.myworkdayjobs.com/{site}` URL. Boards are listed in
companies.json under "workday" as careers URLs or {tenant, wd, site, label} objects.

List endpoint: POST /wday/cxs/{tenant}/{site}/jobs with limit 20. Cloudflare may
block datacenter IPs; failures are skipped per board like other company sources."""

from __future__ import annotations

import logging
from html import unescape
import time
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone, timedelta
from typing import Any
from urllib.parse import urlsplit

from ..filters import parse_experience, is_india, role_matches
from ..http import BlockedError, HttpClient, HttpError
from ..models import Job, SearchQuery
from ..util import clean, parse_datetime
from .base import JobSource, SourceError

log = logging.getLogger(__name__)

BOARD_DELAY_SECONDS = 3.0
PAGE_SIZE = 20
MAX_PAGES = 25  # at most 500 postings per site per run
_HOST_RE = re.compile(r"^(?P<tenant>[^.]+)\.(?P<wd>wd\d+)\.myworkday(?:jobs|site)\.com$", re.I)


@dataclass(frozen=True, slots=True)
class WorkdayBoard:
    tenant: str
    wd: str  # e.g. "wd5"
    site: str
    label: str

    @property
    def host(self) -> str:
        return f"{self.tenant}.{self.wd}.myworkdayjobs.com"

    @property
    def list_url(self) -> str:
        return f"https://{self.host}/wday/cxs/{self.tenant}/{self.site}/jobs"

    @property
    def apply_base(self) -> str:
        return f"https://{self.host}/{self.site}"


def parse_workday_board(entry: Any) -> WorkdayBoard | None:
    """Accept a careers URL string or a {tenant, wd, site, label?} object."""
    if isinstance(entry, str):
        return board_from_url(entry)
    if not isinstance(entry, dict):
        return None
    tenant = clean(entry.get("tenant"))
    wd = clean(entry.get("wd")) or clean(entry.get("datacenter"))
    site = clean(entry.get("site"))
    if not tenant or not wd or not site:
        url = entry.get("url") or entry.get("careers_url")
        if url:
            return board_from_url(str(url), label=clean(entry.get("label")))
        return None
    if not wd.lower().startswith("wd"):
        wd = f"wd{wd}"
    label = clean(entry.get("label")) or tenant.replace("-", " ").title()
    return WorkdayBoard(tenant=tenant, wd=wd.lower(), site=site, label=label)


def board_from_url(url: str, *, label: str | None = None) -> WorkdayBoard | None:
    parts = urlsplit(url.strip())
    match = _HOST_RE.match(parts.netloc)
    if not match:
        return None
    path = [p for p in parts.path.split("/") if p]
    # Drop locale segments like en-US
    while path and re.fullmatch(r"[a-z]{2}(-[A-Za-z]{2})?", path[0]):
        path = path[1:]
    if not path:
        return None
    site = path[0]
    tenant = match.group("tenant")
    return WorkdayBoard(
        tenant=tenant,
        wd=match.group("wd").lower(),
        site=site,
        label=label or tenant.replace("-", " ").title(),
    )


def _job_id(item: dict[str, Any]) -> str:
    bullets = item.get("bulletFields") or []
    if bullets:
        return str(bullets[0])
    path = str(item.get("externalPath") or "")
    return path.rsplit("/", 1)[-1] or path


def _posted(item: dict[str, Any]):
    # List view often has relative "Posted 3 Days Ago"; detail has startDate. Best effort.
    exact = (
        parse_datetime(item.get("startDate"))
        or parse_datetime(item.get("postedOn"))
    )

    if exact:
        return exact

    posted = str(item.get("postedOn") or "").strip().lower()
    today = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    if posted == "posted today":
        return today

    if posted == "posted yesterday":
        return today - timedelta(days=1)

    match = re.fullmatch(
        r"posted (\d+)\+? days? ago", posted
    )

    if match:
        return today - timedelta(days=int(match.group(1)))

    return None


def parse_workday_page(board: WorkdayBoard, payload: dict[str, Any]) -> list[Job]:
    jobs: list[Job] = []
    for item in payload.get("jobPostings") or []:
        title = clean(item.get("title"))
        path = str(item.get("externalPath") or "")
        job_id = _job_id(item)
        if not title or not job_id or not path:
            continue
        location = clean(item.get("locationsText"))
        remote = None
        work_mode = None
        low = location.lower() if location else ""
        if "remote" in low:
            remote, work_mode = True, "remote"
        elif "hybrid" in low:
            remote, work_mode = False, "hybrid"
        found = parse_experience(title)
        yoe_min = yoe_max = None
        if found:
            yoe_min, yoe_max = found
        url = f"{board.apply_base}{path}" if path else board.apply_base
        jobs.append(
            Job(
                source="workday",
                source_label="Workday",
                job_id=job_id,
                title=title,
                company=board.label,
                location=location,
                url=url,
                posted_at=_posted(item),
                remote=remote,
                work_mode=work_mode,
                yoe_min=yoe_min,
                yoe_max=yoe_max,
            )
        )
    return jobs



FACET_TTL = 86400
DETAIL_TTL = 86400
MAX_DETAIL_CACHE = 2000
MAX_DETAIL_REQUESTS = 10

COUNTRY_NAMES = {
    "india": "India",
    "united arab emirates": "UAE",
    "uae": "UAE",
}


def discover_country_facets(payload):
    found = {}

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            key = node.get("facetParameter", "")
            if (
                key in ("locationCountry", "locationHierarchy1")
                or "country" in key.lower()
            ):
                for value in node.get("values", []):
                    if not isinstance(value, dict):
                        continue
                    name = str(value.get("descriptor", "")).strip().lower()
                    region = COUNTRY_NAMES.get(name)
                    if region and value.get("id"):
                        found[region] = (key, value["id"])

            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value)

    walk(payload.get("facets", []))
    return found


class WorkdaySource(JobSource):
    name = "workday"
    label = "Workday"

    def __init__(self, http: HttpClient, boards: list[WorkdayBoard]):
        self.http = http
        self.boards = boards
        self._facets = {}
        self._details = {}

    async def _request(self, board, offset=0, facets=None):
        payload = await self.http.post_json(
            board.list_url,
            json_body={
                "appliedFacets": facets or {},
                "limit": PAGE_SIZE,
                "offset": offset,
                "searchText": "",
            },
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Origin": f"https://{board.host}",
                "Referer": board.apply_base,
            },
            delay=BOARD_DELAY_SECONDS,
            retries=0,
            block_retries=0,
        )
        if not isinstance(payload, dict):
            raise ValueError("Invalid Workday response")
        if not isinstance(payload.get("jobPostings"), list):
            raise ValueError("Missing Workday jobPostings")
        return payload

    def _has_cached_detail(self, board, job):
        key = (board.list_url, job.job_id)
        cached = self._details.get(key)
        return bool(cached and cached[0] > time.monotonic())

    async def _fetch_detail(self, board, job):
        key = (board.list_url, job.job_id)
        now = time.monotonic()
        cached = self._details.get(key)

        if cached and cached[0] > now:
            return cached[1]

        detailed = await self._request_detail(board, job)

        self._details[key] = (
            now + DETAIL_TTL, detailed
        )

        if len(self._details) > MAX_DETAIL_CACHE:
            self._details = {
                k: v for k, v in self._details.items()
                if v[0] > now
            }

        while len(self._details) > MAX_DETAIL_CACHE:
            del self._details[next(iter(self._details))]

        return detailed

    async def _request_detail(self, board, job):
        path = job.url.removeprefix(board.apply_base)

        if not path.startswith("/job/"):
            raise ValueError("Invalid Workday job path")

        url = board.list_url.removesuffix("/jobs") + path

        payload = await self.http.get_json(
            url,
            headers={
                "Accept": "application/json",
                "Referer": board.apply_base,
            },
            delay=BOARD_DELAY_SECONDS,
            retries=0,
            block_retries=0,
        )

        info = payload.get("jobPostingInfo")
        if not isinstance(info, dict):
            raise ValueError("Missing Workday jobPostingInfo")

        if (
            info.get("canApply") is False
            or info.get("posted") is False
        ):
            return None

        locations = [info.get("location")]
        locations.extend(info.get("additionalLocations") or [])

        location = "; ".join(dict.fromkeys(
            str(loc).strip() for loc in locations if loc
        )) or job.location

        description = unescape(re.sub(
            r"<[^>]+>", " ", info.get("jobDescription") or ""
        ))

        experience = parse_experience(description)

        remote = job.remote
        work_mode = job.work_mode

        low = location.lower()
        text = description.lower()

        if "#li-hybrid" in text or "hybrid" in low:
            remote, work_mode = False, "hybrid"
        elif "#li-remote" in text or "remote" in low:
            remote, work_mode = True, "remote"
        elif "#li-onsite" in text:
            remote, work_mode = False, "onsite"

        return replace(
            job,
            location=location,
            posted_at=parse_datetime(info.get("startDate")) or job.posted_at,
            yoe_min=experience[0] if experience else job.yoe_min,
            yoe_max=experience[1] if experience else job.yoe_max,
            remote=remote,
            work_mode=work_mode,
        )

    async def _country_facets(self, board):
        key = board.list_url
        cached = self._facets.get(key)

        if cached and cached[0] > time.monotonic():
            return cached[1]

        payload = await self._request(board)
        facets = discover_country_facets(payload)

        self._facets[key] = (
            time.monotonic() + FACET_TTL,
            facets,
        )

        log.info(
            "workday facets board=%s countries=%s",
            board.label, list(facets),
        )
        return facets

    async def _fetch_board(self, board, facets, query):
        jobs = {}
        total = None
        scanned = 0
        invalid = 0

        try:
            for offset in range(0, MAX_PAGES * PAGE_SIZE, PAGE_SIZE):
                payload = await self._request(board, offset, facets)
                raw = payload["jobPostings"]

                if total is None:
                    total = int(payload["total"])

                scanned += len(raw)
                page = parse_workday_page(board, payload)
                invalid += len(raw) - len(page)

                for job in page:
                    if any(role_matches(r, job.title) for r in query.roles):
                        jobs[job.job_id] = job

                if scanned >= total:
                    break

                if len(raw) < PAGE_SIZE:
                    break

        except (HttpError, ValueError, KeyError, TypeError) as exc:
            raise SourceError(
                self.name,
                f"{board.label}: {exc}",
                blocked=isinstance(exc, BlockedError),
                partial=scanned > 0,
                jobs=list(jobs.values()),
            ) from exc

        incomplete = total is None or scanned < total

        log.info(
            "workday coverage board=%s facets=%s total=%s "
            "scanned=%d invalid=%d matched=%d incomplete=%s",
            board.label, facets, total, scanned,
            invalid, len(jobs), incomplete,
        )

        if incomplete:
            raise SourceError(
                self.name,
                f"{board.label}: incomplete coverage {scanned}/{total}",
                partial=True,
                jobs=list(jobs.values()),
            )

        return list(jobs.values())

    async def fetch(self, query: SearchQuery, window: timedelta):
        regions = []

        if is_india(query.locations):
            regions.append("India")

        if any(
            loc.strip().lower() in {
                "uae", "united arab emirates",
                "dubai", "abu dhabi", "sharjah",
                "ajman", "ras al khaimah",
                "fujairah", "umm al quwain",
            }
            for loc in query.locations
        ):
            regions.append("UAE")

        jobs = {}
        failures = []
        completed = 0
        blocked = False
        detail_budget = MAX_DETAIL_REQUESTS
        blocked_hosts = set()
        deferred = 0

        for board in self.boards:
            try:
                discovered = await self._country_facets(board)

                searches = []
                for region in regions:
                    if region in discovered:
                        key, value = discovered[region]
                        searches.append({key: [value]})

                if not regions or not discovered:
                    searches.append({})

                for facets in searches:
                    try:
                        result = await self._fetch_board(
                            board, facets, query
                        )
                        completed += 1
                    except SourceError as exc:
                        failures.append(str(exc))
                        blocked = blocked or exc.blocked
                        result = exc.jobs

                    for job in result:
                        cutoff = datetime.now(timezone.utc) - window

                        if (
                            job.posted_at is not None
                            and job.posted_at.date() < cutoff.date()
                        ):
                            continue

                        key = (board.list_url, job.job_id)

                        if key in jobs:
                            continue

                        cached = self._has_cached_detail(board, job)

                        if not cached and (
                            detail_budget <= 0
                            or board.host in blocked_hosts
                        ):
                            deferred += 1
                            jobs[key] = job
                            continue

                        if not cached:
                            detail_budget -= 1

                        try:
                            detailed = await self._fetch_detail(
                                board, job
                            )
                            if detailed is None:
                                continue

                            jobs[key] = detailed

                        except BlockedError as exc:
                            blocked = True
                            blocked_hosts.add(board.host)
                            failures.append(
                                f"{board.label}: detail blocked"
                            )
                            deferred += 1
                            jobs[key] = job

                        except (HttpError, ValueError, KeyError,
                                TypeError, AttributeError) as exc:
                            failures.append(
                                f"{board.label}: detail failed: {exc}"
                            )
                            deferred += 1
                            jobs[key] = job

            except (HttpError, ValueError, KeyError, TypeError) as exc:
                failures.append(f"{board.label}: {exc}")
                blocked = blocked or isinstance(exc, BlockedError)

        log.info(
            "workday detail_stats requests=%d deferred=%d retained=%d",
            MAX_DETAIL_REQUESTS - detail_budget,
            deferred, len(jobs),
        )

        if deferred:
            failures.append(
                f"{deferred} job details deferred"
            )

        if failures:
            raise SourceError(
                self.name,
                "; ".join(failures)[:500],
                blocked=blocked,
                partial=completed > 0 or bool(jobs),
                jobs=list(jobs.values()),
            )

        return list(jobs.values())
