import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from jobbot.filters import matches
from jobbot.models import SearchQuery
from jobbot.sources import build_sources
from jobbot.sources.base import SourceError
from jobbot.sources.weekday import WeekdaySource, parse_weekday_job

ROW = {
    "title": "Technical Product Manager", "company": "Alphakraft",
    "location": "Bengaluru", "workModel": "REMOTE", "experience": "2 to 8 years",
    "postedOn": "2026-12-07", "jobId": 8212227,
    "url": "https://jobs.weekday.works/alphakraft-technical-product-manager-b6mb?tab=overview",
    "summary": "Located onsite in Bengaluru", "applyType": "fast_apply", "applyUrl": None,
}
QUERY = SearchQuery(roles=("Product Manager",), yoe_min=2, yoe_max=8)
WINDOW = timedelta(minutes=65)

def test_parse_and_date_filter():
    job = parse_weekday_job(ROW)
    assert job.job_id == "8212227"
    assert (job.yoe_min, job.yoe_max) == (2, 8)
    assert job.work_mode is None
    assert matches(job, QUERY, now=datetime(2026, 12, 7, 20, tzinfo=timezone.utc), window=WINDOW)
    assert not matches(job, QUERY, now=datetime(2026, 12, 9, 20, tzinfo=timezone.utc), window=WINDOW)

@pytest.mark.parametrize("patch", [{"postedOn": None}, {"jobId": None}, {"url": "http://example.com"}, {"title": None}])
def test_invalid_row(patch):
    assert parse_weekday_job({**ROW, **patch}) is None

def test_search_and_dedup():
    http = AsyncMock()
    http.post_json.return_value = {"result": {"structuredContent": {"jobs": [ROW, ROW, None]}}}
    jobs = asyncio.run(WeekdaySource(http).fetch(QUERY, WINDOW))
    assert len(jobs) == 1
    args = http.post_json.call_args.kwargs
    assert args["json_body"]["params"]["name"] == "search_jobs"
    assert args["json_body"]["params"]["arguments"]["minExp"] == 8
    assert args["retries"] == args["block_retries"] == 0

def test_uae_skipped():
    http = AsyncMock()
    query = SearchQuery(roles=("Product Manager",), locations=("Dubai",))
    assert asyncio.run(WeekdaySource(http).fetch(query, WINDOW)) == []
    http.post_json.assert_not_called()

def test_mcp_error():
    http = AsyncMock()
    http.post_json.return_value = {"error": {"code": -32603}}
    with pytest.raises(SourceError):
        asyncio.run(WeekdaySource(http).fetch(QUERY, WINDOW))

def test_opt_in():
    http = AsyncMock()
    assert build_sources(http, [], {}) == []
    assert isinstance(build_sources(http, ["weekday"], {})[0], WeekdaySource)
