from __future__ import annotations

import logging
import math
import re
from dataclasses import replace
from datetime import datetime, timedelta

from bs4 import BeautifulSoup

from ..filters import parse_experience
from ..http import BlockedError, CooldownError, HttpClient, HttpError
from ..models import HYBRID, ONSITE, REMOTE, Job, SearchQuery
from ..util import clean, parse_relative_time, utcnow
from .base import JobSource, SourceError

log = logging.getLogger(__name__)

SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
INDIA_GEO_ID = "102713980"
MAX_REQUESTS_PER_FETCH = 4


def parse_search_html(html: str, now: datetime) -> list[Job]:
    """Parse the HTML fragment returned by LinkedIn's logged-out search.

    The cards do not say whether a job is on-site, hybrid or remote (and the logged-out search
    ignores LinkedIn's work-type filter, checked against the live site), so only the title and
    location text is used to tell. Years of experience, when present, are usually only on the
    detail page — those cards are marked needs_detail so enrich() can fetch them."""
    soup = BeautifulSoup(html, "html.parser")
    jobs: list[Job] = []
    seen: set[str] = set()
    for card in soup.select("div.base-search-card, div.job-search-card"):
        urn = card.get("data-entity-urn", "")
        match = re.search(r"(\d+)$", urn)
        if not match:
            continue
        job_id = match.group(1)
        if job_id in seen:
            continue
        seen.add(job_id)
        title_el = card.select_one(".base-search-card__title")
        company_el = card.select_one(".base-search-card__subtitle")
        location_el = card.select_one(".job-search-card__location")
        time_el = card.select_one("time")
        title = clean(title_el.get_text()) if title_el else ""
        if not title:
            continue
        location = clean(location_el.get_text()) if location_el else ""
        posted = parse_relative_time(clean(time_el.get_text()) if time_el else "", now)
        low = f"{title} {location}".lower()
        exp = parse_experience(title)
        jobs.append(
            Job(
                source="linkedin",
                source_label="LinkedIn",
                job_id=job_id,
                title=title,
                company=clean(company_el.get_text()) if company_el else "",
                location=location,
                url=f"https://www.linkedin.com/jobs/view/{job_id}",
                posted_at=posted,
                remote=True if "remote" in low else None,
                yoe_min=exp[0] if exp else None,
                yoe_max=exp[1] if exp else None,
                needs_detail=exp is None,
            )
        )
    return jobs


def parse_detail_html(html: str) -> tuple[float, float | None] | None:
    """Years of experience from a guest jobPosting fragment, or None if the listing does not say."""
    soup = BeautifulSoup(html, "html.parser")
    parts: list[str] = []
    desc = soup.select_one("div.show-more-less-html__markup")
    if desc:
        parts.append(desc.get_text(" ", strip=True))
    for row in soup.select("li.description__job-criteria-item, span.description__job-criteria-text"):
        parts.append(row.get_text(" ", strip=True))
    return parse_experience(" ".join(parts))


MAX_COMPANY_REQUESTS = 8  # one search per watched company; matches MAX_COMPANIES_PER_WATCH


def _company_param_sets(query: SearchQuery, base: dict[str, str]) -> list[dict[str, str]]:
    """Company watches: one search per company, in the first location. The role, experience and
    work-type filters are applied afterwards to whatever the company's jobs are."""
    place = query.locations[0]
    sets: list[dict[str, str]] = []
    for company in query.companies[:MAX_COMPANY_REQUESTS]:
        params = {**base, "keywords": company}
        if place.lower() in {"india", "bharat"}:
            params.update(location="India", geoId=INDIA_GEO_ID)
        else:
            params["location"] = place
        sets.append(params)
    return sets


def build_param_sets(query: SearchQuery, window: timedelta) -> list[dict[str, str]]:
    """One request per (role, place). The hour window goes to LinkedIn as f_TPR=r<seconds>.

    LinkedIn's logged-out search cannot filter by work type, so on-site and hybrid searches use the
    plain place search (jobs of unknown type fit both). A search that wants remote jobs adds one
    request with "remote" as a keyword; the result cards that do not say remote are filtered out later."""
    seconds = max(3600, int(math.ceil(window.total_seconds() / 300.0) * 300))
    base = {"f_TPR": f"r{seconds}", "start": "0"}
    if query.companies:
        return _company_param_sets(query, base)
    sets: list[dict[str, str]] = []
    modes = set(query.workplaces)
    in_place = [m for m in (ONSITE, HYBRID) if m in modes]
    search_locations = query.locations
    normalized = {loc.strip().lower() for loc in query.locations}

    if normalized & {"india", "bharat"}:
        search_locations = ("India",)
    elif normalized & {"uae", "united arab emirates"}:
        search_locations = ("United Arab Emirates",)

    for role in query.roles:
        if in_place:
            for place in search_locations:
                params = {**base, "keywords": role}
                if place.lower() in {"india", "bharat"}:
                    params.update(location="India", geoId=INDIA_GEO_ID)
                else:
                    params["location"] = place
                sets.append(params)
        if REMOTE in modes and not in_place:
            place = query.locations[0]
            params = {**base, "keywords": f"{role} remote", "location": place}
            if place.lower() in {"india", "bharat"}:
                params["geoId"] = INDIA_GEO_ID
            sets.append(params)
    # Remove duplicates while keeping order, then cap the request count.
    unique: list[dict[str, str]] = []
    for params in sets:
        if params not in unique:
            unique.append(params)
    return unique[:MAX_REQUESTS_PER_FETCH]


class LinkedInSource(JobSource):
    name = "linkedin"
    label = "LinkedIn"
    needs_enrich = True
    uses_companies = True

    def __init__(self, http: HttpClient) -> None:
        self.http = http

    async def fetch(self, query: SearchQuery, window: timedelta) -> list[Job]:
        jobs: dict[str, Job] = {}
        now = utcnow()
        params_list = build_param_sets(query, window)
        completed = 0

        for params in params_list:
            try:
                html = await self.http.get_text(
                    SEARCH_URL, params=params,
                    delay=5.0, block_retries=0
                )
            except HttpError as exc:
                cooldown = isinstance(exc, CooldownError)
                blocked = isinstance(exc, BlockedError) and not cooldown
                partial = completed > 0

                status = (
                    "PARTIAL" if partial else
                    "COOLDOWN" if cooldown else
                    "BLOCKED" if blocked else "FAILED"
                )

                log.warning(
                    "linkedin: %s, locations=%s, searches=%d/%d, jobs=%d",
                    status, query.locations, completed,
                    len(params_list), len(jobs)
                )

                raise SourceError(
                    self.name,
                    f"{status}: {completed}/{len(params_list)} searches completed; {exc}",
                    blocked=blocked,
                    cooldown=cooldown,
                    partial=partial,
                    jobs=list(jobs.values()),
                ) from exc

            for job in parse_search_html(html, now):
                jobs.setdefault(job.job_id, job)

            completed += 1

        log.info(
            "linkedin: SUCCESS, locations=%s, searches=%d/%d, jobs=%d",
            query.locations, completed, len(params_list), len(jobs)
        )
        return list(jobs.values())

    async def enrich(self, job: Job) -> Job | None:
        """Fetch the guest detail page and fill years when the listing states them.

        Always clears needs_detail. On 429/empty HTML the job is returned unchanged so the alert
        still posts — just without an experience line."""
        if not job.needs_detail:
            return job
        try:
            html = await self.http.get_text(
                DETAIL_URL.format(job_id=job.job_id), delay=5.0, block_retries=0
            )
        except (BlockedError, HttpError) as exc:
            log.info("linkedin: could not enrich %s (%s); posting without years", job.job_id, exc)
            return replace(job, needs_detail=False)
        exp = parse_detail_html(html)
        if exp is None:
            return replace(job, needs_detail=False)
        return replace(job, yoe_min=exp[0], yoe_max=exp[1], needs_detail=False)
