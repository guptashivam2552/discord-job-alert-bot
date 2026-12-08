"""SmartRecruiters public Posting API (keyless company career boards).

Same model as Ashby/Greenhouse/Lever: each company has an identifier from
careers.smartrecruiters.com/<id> or jobs.smartrecruiters.com/<id>. There is no
global search; boards are listed in companies.json under "smartrecruiters"."""

from __future__ import annotations

import logging
from typing import Any

from ..filters import parse_experience
from ..http import BlockedError, HttpClient, HttpError
from ..models import Job
from ..util import clean, parse_datetime
from .base import FeedSource, SourceError

log = logging.getLogger(__name__)

BOARD_DELAY_SECONDS = 1.0
PAGE_SIZE = 100
MAX_PAGES = 5  # at most 500 postings per company per run


def _pretty(slug: str) -> str:
    return slug.replace("-", " ").replace("_", " ").title()


def _mode(location: dict[str, Any] | None) -> tuple[bool | None, str | None]:
    if not location:
        return None, None
    if location.get("remote"):
        return True, "remote"
    if location.get("hybrid"):
        return False, "hybrid"
    return False, "onsite"


def _location_text(location: dict[str, Any] | None) -> str:
    if not location:
        return ""
    full = clean(location.get("fullLocation"))
    if full:
        return full
    parts = [clean(location.get(k)) for k in ("city", "region", "country")]
    return ", ".join(p for p in parts if p)


def parse_smartrecruiters(slug: str, payload: dict[str, Any]) -> list[Job]:
    jobs: list[Job] = []
    fallback = _pretty(slug)
    for item in payload.get("content") or []:
        title = clean(item.get("name"))
        job_id = str(item.get("id") or item.get("uuid") or "")
        if not title or not job_id:
            continue
        loc = item.get("location") if isinstance(item.get("location"), dict) else {}
        remote, work_mode = _mode(loc)
        name = clean((item.get("company") or {}).get("name")) or fallback
        found = parse_experience(title)
        low, high = found if found else (None, None)
        jobs.append(
            Job(
                source="smartrecruiters",
                source_label="SmartRecruiters",
                job_id=job_id,
                title=title,
                company=name,
                location=_location_text(loc),
                url=f"https://jobs.smartrecruiters.com/{slug}/{job_id}",
                posted_at=parse_datetime(item.get("releasedDate")),
                remote=remote,
                work_mode=work_mode,
                yoe_min=low,
                yoe_max=high,
            )
        )
    return jobs


class SmartRecruitersSource(FeedSource):
    name = "smartrecruiters"
    label = "SmartRecruiters"

    def __init__(self, http: HttpClient, slugs: list[str]) -> None:
        super().__init__()
        self.http = http
        self.slugs = slugs

    async def _fetch_board(self, slug: str) -> list[Job]:
        jobs: list[Job] = []
        offset = 0
        for _ in range(MAX_PAGES):
            payload = await self.http.get_json(
                f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                params={"limit": PAGE_SIZE, "offset": offset},
                delay=BOARD_DELAY_SECONDS,
                retries=1,
            )
            if not isinstance(payload, dict):
                break
            page = parse_smartrecruiters(slug, payload)
            jobs.extend(page)
            total = int(payload.get("totalFound") or 0)
            offset += len(payload.get("content") or [])
            if not page or offset >= total or len(payload.get("content") or []) < PAGE_SIZE:
                break
        return jobs

    async def load(self) -> list[Job]:
        jobs: list[Job] = []
        failures = 0
        for slug in self.slugs:
            try:
                jobs.extend(await self._fetch_board(slug))
            except BlockedError:
                raise
            except HttpError as exc:
                failures += 1
                log.warning("smartrecruiters board %r skipped: %s", slug, exc)
                continue
        if self.slugs and failures == len(self.slugs):
            raise SourceError(self.name, "every configured board failed")
        return jobs
