"""Remote-only boards with keyless public feeds: Remote OK, Himalayas, Jobicy, We Work Remotely."""

from __future__ import annotations

import logging
import time
import xml.etree.ElementTree as ET
from datetime import timedelta
from typing import Any

from ..filters import is_india, parse_experience
from ..http import HttpClient
from ..models import REMOTE, Job, SearchQuery
from ..util import clean, parse_datetime, strip_html
from .base import FeedSource, JobSource

log = logging.getLogger(__name__)


def _wants_remote(query: SearchQuery) -> bool:
    return REMOTE in query.workplaces


# ------------------------------------------------------------------------- Remote OK


def parse_remoteok(payload: list[dict[str, Any]]) -> list[Job]:
    jobs: list[Job] = []
    for item in payload:
        if not isinstance(item, dict) or "position" not in item:
            continue  # first element is a legal notice
        job_id = str(item.get("id") or item.get("slug") or "")
        title = clean(item.get("position"))
        if not job_id or not title:
            continue
        exp = parse_experience(f"{title} {strip_html(item.get('description'))}")
        jobs.append(
            Job(
                source="remoteok",
                source_label="Remote OK",
                job_id=job_id,
                title=title,
                company=clean(item.get("company")),
                location=clean(item.get("location")) or "Worldwide",
                url=item.get("url") or item.get("apply_url") or "https://remoteok.com",
                posted_at=parse_datetime(item.get("epoch") or item.get("date")),
                remote=True,
                yoe_min=exp[0] if exp else None,
                yoe_max=exp[1] if exp else None,
            )
        )
    return jobs


class RemoteOKSource(FeedSource):
    name = "remoteok"
    label = "Remote OK"

    def __init__(self, http: HttpClient) -> None:
        super().__init__()
        self.http = http

    def supports(self, query: SearchQuery) -> bool:
        return _wants_remote(query)

    async def load(self) -> list[Job]:
        return parse_remoteok(await self.http.get_json("https://remoteok.com/api"))


# -------------------------------------------------------------------------- Jobicy

_JOBICY_LEVELS = {
    "junior": (0.0, 2.0),
    "midlevel": (2.0, 5.0),
    "mid-level": (2.0, 5.0),
    "senior": (5.0, None),
}


def parse_jobicy(payload: dict[str, Any]) -> list[Job]:
    jobs: list[Job] = []
    for item in payload.get("jobs") or []:
        job_id = str(item.get("id") or "")
        title = clean(item.get("jobTitle"))
        if not job_id or not title:
            continue
        exp = parse_experience(f"{title} {strip_html(item.get('jobDescription'))}")
        if exp is None:
            level = _JOBICY_LEVELS.get(str(item.get("jobLevel") or "").strip().lower())
            exp = level
        geo = item.get("jobGeo")
        location = ", ".join(geo) if isinstance(geo, list) else clean(geo)
        jobs.append(
            Job(
                source="jobicy",
                source_label="Jobicy",
                job_id=job_id,
                title=title,
                company=clean(item.get("companyName")),
                location=location or "Anywhere",
                url=item.get("url") or "https://jobicy.com",
                posted_at=parse_datetime(item.get("pubDate")),
                remote=True,
                yoe_min=exp[0] if exp else None,
                yoe_max=exp[1] if exp else None,
            )
        )
    return jobs


class JobicySource(FeedSource):
    name = "jobicy"
    label = "Jobicy"

    def __init__(self, http: HttpClient) -> None:
        super().__init__()
        self.http = http

    def supports(self, query: SearchQuery) -> bool:
        return _wants_remote(query)

    async def load(self) -> list[Job]:
        payload = await self.http.get_json("https://jobicy.com/api/v2/remote-jobs", params={"count": 100})
        return parse_jobicy(payload)


# ----------------------------------------------------------------- We Work Remotely

_WWR_PROGRAMMING = "https://weworkremotely.com/categories/remote-programming-jobs.rss"
_WWR_DEVOPS = "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss"
_WWR_ALL = "https://weworkremotely.com/remote-jobs.rss"
_ENGINEERING_WORDS = {
    "engineer", "developer", "software", "programmer", "sde", "swe", "devops", "sre", "backend",
    "frontend", "fullstack", "full", "stack", "data", "ml", "machine", "mobile", "ios", "android",
}


def parse_wwr(xml_text: str) -> list[Job]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"invalid RSS: {exc}") from exc
    jobs: list[Job] = []
    for item in root.iter("item"):
        raw_title = clean(item.findtext("title"))
        link = (item.findtext("link") or item.findtext("guid") or "").strip()
        if not raw_title or not link:
            continue
        company, _, title = raw_title.partition(": ")
        if not title:
            company, title = "", raw_title
        exp = parse_experience(f"{title} {strip_html(item.findtext('description'))}")
        jobs.append(
            Job(
                source="weworkremotely",
                source_label="We Work Remotely",
                job_id=link.rstrip("/").rsplit("/", 1)[-1],
                title=title,
                company=company,
                location=clean(item.findtext("region")) or "Anywhere",
                url=link,
                posted_at=parse_datetime(item.findtext("pubDate")),
                remote=True,
                yoe_min=exp[0] if exp else None,
                yoe_max=exp[1] if exp else None,
            )
        )
    return jobs


def _is_engineering_role(role: str) -> bool:
    return any(word in _ENGINEERING_WORDS for word in role.lower().replace("-", " ").split())


class WeWorkRemotelySource(JobSource):
    name = "weworkremotely"
    label = "We Work Remotely"
    ttl_seconds = 30 * 60

    def __init__(self, http: HttpClient) -> None:
        self.http = http
        self._cache: dict[str, tuple[float, list[Job]]] = {}

    def supports(self, query: SearchQuery) -> bool:
        return _wants_remote(query)

    async def _feed(self, url: str) -> list[Job]:
        cached = self._cache.get(url)
        if cached and time.monotonic() - cached[0] < self.ttl_seconds:
            return cached[1]
        jobs = parse_wwr(await self.http.get_text(url))
        self._cache[url] = (time.monotonic(), jobs)
        return jobs

    async def fetch(self, query: SearchQuery, window: timedelta) -> list[Job]:
        urls = [_WWR_PROGRAMMING]
        if any(_is_engineering_role(r) and "devops" in r.lower() for r in query.roles):
            urls.append(_WWR_DEVOPS)
        if any(not _is_engineering_role(r) for r in query.roles):
            urls = [_WWR_ALL]
        jobs: dict[str, Job] = {}
        for url in urls:
            for job in await self._feed(url):
                jobs.setdefault(job.job_id, job)
        return list(jobs.values())


# ------------------------------------------------------------------------ Himalayas

_HIMALAYAS_SENIORITY = {
    "entry-level": (0.0, 2.0),
    "mid-level": (2.0, 5.0),
    "senior": (5.0, None),
    "manager": (6.0, None),
    "director": (10.0, None),
    "executive": (12.0, None),
}
HIMALAYAS_SEARCH = "https://himalayas.app/jobs/api/search"


def seniority_for_range(low: float, high: float) -> list[str]:
    """Himalayas seniority buckets that overlap the wanted years of experience."""
    wanted: list[str] = []
    if low <= 2:
        wanted.append("Entry-level")
    if low <= 5 and high >= 2:
        wanted.append("Mid-level")
    if high >= 5:
        wanted.append("Senior")
    return wanted


def parse_himalayas(payload: dict[str, Any]) -> list[Job]:
    jobs: list[Job] = []
    for item in payload.get("jobs") or []:
        guid = str(item.get("guid") or item.get("applicationLink") or "")
        title = clean(item.get("title"))
        if not guid or not title:
            continue
        levels = [_HIMALAYAS_SENIORITY[s.lower()] for s in item.get("seniority") or [] if s.lower() in _HIMALAYAS_SENIORITY]
        exp = parse_experience(f"{title} {strip_html(item.get('description'))}")
        if exp is None and levels:
            low = min(l[0] for l in levels)
            highs = [l[1] for l in levels]
            exp = (low, None if any(h is None for h in highs) else max(h for h in highs if h is not None))
        restrictions = item.get("locationRestrictions") or []
        jobs.append(
            Job(
                source="himalayas",
                source_label="Himalayas",
                job_id=guid,
                title=title,
                company=clean(item.get("companyName")),
                location=", ".join(restrictions) if restrictions else "Worldwide",
                url=item.get("applicationLink") or guid,
                posted_at=parse_datetime(item.get("pubDate")),
                remote=True,
                yoe_min=exp[0] if exp else None,
                yoe_max=exp[1] if exp else None,
            )
        )
    return jobs


class HimalayasSource(JobSource):
    name = "himalayas"
    label = "Himalayas"

    def __init__(self, http: HttpClient) -> None:
        self.http = http

    def supports(self, query: SearchQuery) -> bool:
        return _wants_remote(query)

    async def fetch(self, query: SearchQuery, window: timedelta) -> list[Job]:
        if is_india(query.locations):
            countries = ["IN"]
        elif any(loc.strip().lower() in {"uae", "united arab emirates", "dubai", "abu dhabi", "ae"} for loc in query.locations):
            countries = ["AE"]
        else:
            countries = list(query.locations[:2])
        seniority = seniority_for_range(query.yoe_min, query.yoe_max)
        found: dict[str, Job] = {}
        for role in query.roles[:3]:
            for country in countries:
                params: dict[str, Any] = {"q": role, "country": country, "sort": "recent", "page": 1}
                if seniority and not (query.yoe_min <= 0 and query.yoe_max >= 50):
                    params["seniority"] = ",".join(seniority)
                payload = await self.http.get_json(HIMALAYAS_SEARCH, params=params)
                for job in parse_himalayas(payload):
                    found.setdefault(job.job_id, job)
        return list(found.values())
