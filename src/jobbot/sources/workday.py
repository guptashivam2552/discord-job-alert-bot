"""Workday public career-site CXS JSON (keyless, per-company hosts).

There is no global Workday board. Each employer has its own
`{tenant}.wd{N}.myworkdayjobs.com/{site}` URL. Boards are listed in
companies.json under "workday" as careers URLs or {tenant, wd, site, label} objects.

List endpoint: POST /wday/cxs/{tenant}/{site}/jobs with limit 20. Cloudflare may
block datacenter IPs; failures are skipped per board like other company sources."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from ..filters import parse_experience
from ..http import BlockedError, HttpClient, HttpError
from ..models import Job
from ..util import clean, parse_datetime
from .base import FeedSource, SourceError

log = logging.getLogger(__name__)

BOARD_DELAY_SECONDS = 1.0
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
    return parse_datetime(item.get("postedOn")) or parse_datetime(item.get("startDate"))


def parse_workday_page(board: WorkdayBoard, payload: dict[str, Any]) -> list[Job]:
    jobs: list[Job] = []
    for item in payload.get("jobPostings") or []:
        title = clean(item.get("title"))
        path = str(item.get("externalPath") or "")
        job_id = _job_id(item)
        if not title or not job_id:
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


class WorkdaySource(FeedSource):
    name = "workday"
    label = "Workday"

    def __init__(self, http: HttpClient, boards: list[WorkdayBoard]) -> None:
        super().__init__()
        self.http = http
        self.boards = boards

    async def _fetch_board(self, board: WorkdayBoard) -> list[Job]:
        jobs: list[Job] = []
        seen: set[str] = set()
        offset = 0
        total: int | None = None
        for _ in range(MAX_PAGES):
            payload = await self.http.post_json(
                board.list_url,
                json_body={
                    "appliedFacets": {},
                    "limit": PAGE_SIZE,
                    "offset": offset,
                    "searchText": "",
                },
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Origin": f"https://{board.host}",
                    "Referer": f"{board.apply_base}",
                },
                delay=BOARD_DELAY_SECONDS,
                retries=1,
            )
            if not isinstance(payload, dict):
                break
            if total is None:
                total = int(payload.get("total") or 0) or None
            page = parse_workday_page(board, payload)
            new = [j for j in page if j.job_id not in seen]
            if not new:
                break
            for j in new:
                seen.add(j.job_id)
            jobs.extend(new)
            offset += PAGE_SIZE
            if total is not None and offset >= total:
                break
            if len(page) < PAGE_SIZE:
                break
        return jobs

    async def load(self) -> list[Job]:
        jobs: list[Job] = []
        failures = 0
        for board in self.boards:
            try:
                jobs.extend(await self._fetch_board(board))
            except BlockedError as exc:
                failures += 1
                log.warning("workday board %s blocked: %s", board.label, exc)
                continue
            except HttpError as exc:
                failures += 1
                log.warning("workday board %s skipped: %s", board.label, exc)
                continue
        if self.boards and failures == len(self.boards):
            raise SourceError(self.name, "every configured board failed", blocked=True)
        return jobs
