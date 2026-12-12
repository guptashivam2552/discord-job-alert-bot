"""Opt-in Weekday MCP search adapter. No application actions."""
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
import logging
import re

from ..filters import is_india, parse_experience
from ..http import HttpClient, HttpError, BlockedError, CooldownError
from ..models import Job, SearchQuery
from .base import JobSource, SourceError

log = logging.getLogger(__name__)
URL = "https://mcp.weekday.works/mcp"

def parse_weekday_job(raw: dict) -> Job | None:
    if not isinstance(raw, dict):
        return None
    title, company, location, url = (raw.get(k) for k in ("title", "company", "location", "url"))
    if not all(isinstance(v, str) and v.strip() for v in (title, company, location, url)):
        return None
    if not isinstance(raw.get("jobId"), int) or isinstance(raw["jobId"], bool):
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "jobs.weekday.works":
            return None
        posted = datetime.strptime(raw["postedOn"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except (KeyError, ValueError, TypeError):
        return None
    mode = {"ONSITE": "onsite", "HYBRID": "hybrid", "REMOTE": "remote"}.get(str(raw.get("workModel")))
    summary = str(raw.get("summary") or "")
    if mode == "remote" and re.search(r"\bon[- ]?site\b", summary, re.I):
        mode = None
    exp = parse_experience(str(raw.get("experience") or ""))
    return Job(source="weekday", source_label="Weekday", job_id=str(raw["jobId"]),
               title=title, company=company, location=location, url=url,
               posted_at=posted, work_mode=mode,
               remote=(mode == "remote") if mode else None,
               yoe_min=exp[0] if exp else None, yoe_max=exp[1] if exp else None)


class WeekdaySource(JobSource):
    name = "weekday"
    label = "Weekday"

    def __init__(self, http: HttpClient):
        self.http = http

    def supports(self, query: SearchQuery) -> bool:
        return is_india(query.locations) and not query.companies

    async def fetch(self, query: SearchQuery, window: timedelta) -> list[Job]:
        if not self.supports(query):
            return []
        try:
            data = await self.http.post_json(
                URL, json_body={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "search_jobs", "arguments": {
                        "standardizedRole": list(query.roles), "locations": ["India"],
                        "minExp": query.yoe_max, "limit": 20, "includeExternal": True}}},
                headers={"Accept": "application/json, text/event-stream",
                         "MCP-Protocol-Version": "2025-11-25",
                         "User-Agent": "jobbot-weekday/0.1"},
                delay=5, retries=0, block_retries=0)
            result = data["result"]
            if data.get("error") or result.get("isError"):
                raise ValueError("MCP search error")
            rows = result["structuredContent"]["jobs"]
            if not isinstance(rows, list):
                raise ValueError("Invalid jobs array")
        except (HttpError, ValueError, KeyError, TypeError, AttributeError) as exc:
            cooldown = isinstance(exc, CooldownError)
            blocked = isinstance(exc, BlockedError) and not cooldown
            status = "COOLDOWN" if cooldown else "BLOCKED" if blocked else "FAILED"
            raise SourceError(self.name, f"{status}: {exc}", blocked=blocked, cooldown=cooldown) from exc
        jobs = {}
        for row in rows:
            job = parse_weekday_job(row)
            if job:
                jobs.setdefault(job.job_id, job)
        log.info("weekday: returned=%d parsed=%d capped=%s", len(rows), len(jobs), len(rows) >= 25)
        return list(jobs.values())
