from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from bs4 import BeautifulSoup

from ..filters import parse_experience, role_matches
from ..http import BlockedError, CooldownError, HttpClient, HttpError
from ..models import Job, SearchQuery
from .base import JobSource, SourceError

log = logging.getLogger(__name__)

SEARCH_URL = "https://www.amazon.jobs/en/search.json"
BASE_URL = "https://www.amazon.jobs"
PAGE_SIZE = 100
MAX_PAGES = 10


def parse_amazon_job(raw: dict) -> Job | None:
    job_id = raw.get("id_icims") or raw.get("id")
    title = raw.get("title")
    path = raw.get("job_path")

    if not job_id or not title or not path:
        return None

    location = (
        raw.get("normalized_location")
        or raw.get("location")
        or ""
    )

    country = raw.get("country_code")
    if country == "IND":
        location += ", India"
    elif country == "ARE":
        location += ", United Arab Emirates, UAE"

    posted = None
    try:
        posted = datetime.strptime(
            " ".join(raw.get("posted_date", "").split()),
            "%B %d, %Y"
        ).replace(tzinfo=timezone.utc)
    except (ValueError, TypeError, AttributeError):
        pass

    description = " ".join(
        str(raw.get(key) or "")
        for key in (
            "basic_qualifications",
            "preferred_qualifications",
            "description",
        )
    )

    description = BeautifulSoup(
        description, "html.parser"
    ).get_text(" ", strip=True)

    exp = parse_experience(description or title)

    return Job(
        source="amazon",
        source_label="Amazon Jobs",
        job_id=str(job_id),
        title=title,
        company="Amazon",
        location=location,
        url=BASE_URL + path,
        posted_at=posted,
        remote=True if "remote" in location.lower() else None,
        yoe_min=exp[0] if exp else None,
        yoe_max=exp[1] if exp else None,
    )


class AmazonSource(JobSource):
    name = "amazon"
    label = "Amazon Jobs"

    def __init__(self, http: HttpClient) -> None:
        self.http = http

    async def fetch(
        self, query: SearchQuery, window: timedelta
    ) -> list[Job]:

        jobs: dict[str, Job] = {}
        completed = 0
        locations = " ".join(query.locations).lower()
        countries = []

        if any(x in locations for x in (
            "india", "bharat", "bangalore", "bengaluru",
            "hyderabad", "mumbai", "pune", "chennai",
            "gurgaon", "gurugram", "noida", "delhi",
            "kolkata"
        )):
            countries.append("IND")

        if any(x in locations for x in (
            "uae", "united arab emirates",
            "dubai", "abu dhabi", "sharjah", "ajman"
        )):
            countries.append("ARE")

        if not countries:
            return []

        keywords = ["Product Manager", "Product Owner"]

        for country in countries:
            for keyword in keywords:
                total = None
                offset = 0

                for page in range(MAX_PAGES):
                    params = {
                        "base_query": keyword,
                        "normalized_country_code[]": country,
                        "result_limit": PAGE_SIZE,
                        "offset": offset,
                        "sort": "recent",
                    }

                    try:
                        data = await self.http.get_json(
                            SEARCH_URL,
                            params=params,
                            headers={"Accept": "application/json"},
                            delay=5.0,
                            retries=0,
                            block_retries=0,
                        )

                        if not isinstance(data, dict):
                            raise ValueError("Invalid API response")

                        rows = data.get("jobs")
                        if not isinstance(rows, list):
                            raise ValueError("Missing jobs array")

                        if total is None:
                            total = int(data["hits"])

                    except (HttpError, ValueError, KeyError, TypeError) as exc:
                        cooldown = isinstance(exc, CooldownError)
                        blocked = (
                            isinstance(exc, BlockedError)
                            and not cooldown
                        )

                        status = (
                            "PARTIAL" if completed else
                            "COOLDOWN" if cooldown else
                            "BLOCKED" if blocked else "FAILED"
                        )

                        raise SourceError(
                            self.name,
                            f"{status}: {country}/{keyword}: {exc}",
                            blocked=blocked,
                            cooldown=cooldown,
                            partial=completed > 0,
                            jobs=list(jobs.values()),
                        ) from exc

                    completed += 1

                    for raw in rows:
                        if not isinstance(raw, dict):
                            continue

                        job = parse_amazon_job(raw)

                        if job and any(
                            role_matches(role, job.title)
                            for role in query.roles
                        ):
                            jobs.setdefault(job.job_id, job)

                    offset += len(rows)

                    if offset >= total:
                        break

                    if not rows:
                        break

                incomplete = offset < total

                log.info(
                    "amazon: country=%s keyword=%s "
                    "total=%s scanned=%d incomplete=%s",
                    country, keyword, total,
                    offset, incomplete
                )

                if incomplete:
                    raise SourceError(
                        self.name,
                        f"PARTIAL: {country}/{keyword}: "
                        f"scanned {offset}/{total}",
                        partial=True,
                        jobs=list(jobs.values()),
                    )

        log.info(
            "amazon: SUCCESS requests=%d matched=%d",
            completed, len(jobs)
        )

        return list(jobs.values())
