"""Company career boards on Ashby, Greenhouse and Lever (public, keyless JSON).

These are not search engines: each company publishes its own openings, so the bot follows a
list of companies from companies.json and filters their jobs in memory."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from ..filters import parse_experience
from ..http import BlockedError, HttpClient, HttpError
from ..models import Job
from ..util import clean, parse_datetime, strip_html
from .base import FeedSource, SourceError

log = logging.getLogger(__name__)

BOARD_DELAY_SECONDS = 1.0


def load_companies(path: str | Path) -> dict[str, list[Any]]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        log.warning("companies file %s not found; company boards are disabled", path)
        return {}
    except ValueError as exc:
        log.error("companies file %s is not valid JSON: %s", path, exc)
        return {}
    result: dict[str, list[Any]] = {}
    for key in ("ashby", "greenhouse", "lever", "smartrecruiters"):
        slugs = data.get(key) or []
        result[key] = [str(s).strip() for s in slugs if str(s).strip()]
    # Workday entries are careers URLs or {tenant, wd, site, label} objects.
    workday = data.get("workday") or []
    if isinstance(workday, list):
        result["workday"] = list(workday)
    else:
        result["workday"] = []
    return result


def _pretty(slug: str) -> str:
    return slug.replace("-", " ").replace("_", " ").title()


def _mode(value: Any) -> str | None:
    """Ashby/Lever workplaceType ('Remote', 'Hybrid', 'OnSite', 'on-site'...) -> remote/hybrid/onsite."""
    low = str(value or "").lower().replace("-", "").replace("_", "").replace(" ", "")
    return {"remote": "remote", "hybrid": "hybrid", "onsite": "onsite"}.get(low)


def _exp(text: str) -> tuple[float | None, float | None]:
    found = parse_experience(text)
    return (found[0], found[1]) if found else (None, None)


# --------------------------------------------------------------------------- Ashby


def parse_ashby(slug: str, payload: dict[str, Any]) -> list[Job]:
    jobs: list[Job] = []
    for item in payload.get("jobs") or []:
        if item.get("isListed") is False:
            continue
        title = clean(item.get("title"))
        url = item.get("jobUrl") or ""
        if not title or not url:
            continue
        places = [clean(item.get("location"))]
        places += [clean(s.get("location")) for s in item.get("secondaryLocations") or []]
        postal = (item.get("address") or {}).get("postalAddress") or {}
        if postal.get("addressCountry"):
            places.append(clean(postal["addressCountry"]))
        body = item.get("descriptionPlain") or strip_html(item.get("descriptionHtml"))
        low, high = _exp(f"{title} {body}")
        jobs.append(
            Job(
                source="ashby",
                source_label="Ashby",
                job_id=str(item.get("id") or url),
                title=title,
                company=_pretty(slug),
                location="; ".join(p for p in dict.fromkeys(places) if p),
                url=url,
                posted_at=parse_datetime(item.get("publishedAt")),
                remote=_mode(item.get("workplaceType")) == "remote",
                work_mode=_mode(item.get("workplaceType")),
                yoe_min=low,
                yoe_max=high,
            )
        )
    return jobs


# ----------------------------------------------------------------------- Greenhouse


def parse_greenhouse(slug: str, payload: dict[str, Any]) -> list[Job]:
    jobs: list[Job] = []
    for item in payload.get("jobs") or []:
        title = clean(item.get("title"))
        url = item.get("absolute_url") or ""
        if not title or not url:
            continue
        places = [clean((item.get("location") or {}).get("name"))]
        places += [clean(o.get("location") or o.get("name")) for o in item.get("offices") or []]
        location = "; ".join(p for p in dict.fromkeys(places) if p)
        low, high = _exp(f"{title} {strip_html(item.get('content'))}")
        jobs.append(
            Job(
                source="greenhouse",
                source_label="Greenhouse",
                job_id=str(item.get("id") or url),
                title=title,
                company=clean(item.get("company_name")) or _pretty(slug),
                location=location,
                url=url,
                posted_at=parse_datetime(item.get("first_published") or item.get("updated_at")),
                remote="remote" in location.lower() or None,
                yoe_min=low,
                yoe_max=high,
            )
        )
    return jobs


# ---------------------------------------------------------------------------- Lever


def parse_lever(slug: str, payload: list[dict[str, Any]]) -> list[Job]:
    jobs: list[Job] = []
    for item in payload if isinstance(payload, list) else []:
        title = clean(item.get("text"))
        url = item.get("hostedUrl") or ""
        if not title or not url:
            continue
        cats = item.get("categories") or {}
        places = [clean(cats.get("location"))]
        places += [clean(p) for p in cats.get("allLocations") or []]
        if item.get("country"):
            places.append(clean(item["country"]))
        lists_text = " ".join(strip_html(entry.get("content")) for entry in item.get("lists") or [])
        low, high = _exp(f"{title} {item.get('descriptionPlain') or ''} {lists_text}")
        workplace = _mode(item.get("workplaceType"))
        jobs.append(
            Job(
                source="lever",
                source_label="Lever",
                job_id=str(item.get("id") or url),
                title=title,
                company=_pretty(slug),
                location="; ".join(p for p in dict.fromkeys(places) if p),
                url=url,
                posted_at=parse_datetime(item.get("createdAt")),
                remote=workplace == "remote",
                work_mode=workplace,
                yoe_min=low,
                yoe_max=high,
            )
        )
    return jobs


# ------------------------------------------------------------------------- sources


class _BoardSource(FeedSource):
    url_template = ""
    params: dict[str, Any] | None = None

    def __init__(self, http: HttpClient, slugs: list[str]) -> None:
        super().__init__()
        self.http = http
        self.slugs = slugs

    def parse(self, slug: str, payload: Any) -> list[Job]:
        raise NotImplementedError

    async def load(self) -> list[Job]:
        jobs: list[Job] = []
        failures = 0
        for slug in self.slugs:
            try:
                payload = await self.http.get_json(
                    self.url_template.format(slug=slug),
                    params=self.params,
                    delay=BOARD_DELAY_SECONDS,
                    retries=1,
                )
            except BlockedError:
                raise
            except HttpError as exc:
                failures += 1
                log.warning("%s board %r skipped: %s", self.name, slug, exc)
                continue
            jobs.extend(self.parse(slug, payload))
        if self.slugs and failures == len(self.slugs):
            raise SourceError(self.name, "every configured board failed")
        return jobs


class AshbySource(_BoardSource):
    name = "ashby"
    label = "Ashby"
    url_template = "https://api.ashbyhq.com/posting-api/job-board/{slug}"

    def parse(self, slug: str, payload: Any) -> list[Job]:
        return parse_ashby(slug, payload)


class GreenhouseSource(_BoardSource):
    name = "greenhouse"
    label = "Greenhouse"
    url_template = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
    params = {"content": "true"}

    def parse(self, slug: str, payload: Any) -> list[Job]:
        return parse_greenhouse(slug, payload)


class LeverSource(_BoardSource):
    name = "lever"
    label = "Lever"
    url_template = "https://api.lever.co/v0/postings/{slug}"
    params = {"mode": "json"}

    def parse(self, slug: str, payload: Any) -> list[Job]:
        return parse_lever(slug, payload)
