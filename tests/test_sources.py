from datetime import timedelta
from pathlib import Path

from conftest import NOW, make_job, run
from jobbot.filters import build_query
from jobbot.http import HttpError
from jobbot.models import Job
from jobbot.sources.company_boards import parse_ashby, parse_greenhouse, parse_lever
from jobbot.sources.instahyre import (
    InstahyreSource,
    city_for_instahyre,
    parse_search_json,
    years_to_query,
)
from jobbot.sources.linkedin import (
    LinkedInSource,
    build_param_sets,
    parse_detail_html,
    parse_search_html,
)
from jobbot.sources.remote_feeds import (
    parse_himalayas,
    parse_jobicy,
    parse_remoteok,
    parse_wwr,
    seniority_for_range,
)

FIXTURES = Path(__file__).parent / "fixtures"


# ------------------------------------------------------------------------- LinkedIn


def test_linkedin_card_parsing():
    jobs = parse_search_html((FIXTURES / "linkedin_search.html").read_text(encoding="utf-8"), NOW)
    assert [j.job_id for j in jobs] == ["4497641426", "4497641427", "4497641428"]  # duplicate dropped
    first = jobs[0]
    assert first.title == "Software Development Engineer, FinTech"
    assert first.company == "Amazon"
    assert first.location == "Hyderabad, Telangana, India"
    assert first.url == "https://www.linkedin.com/jobs/view/4497641426"
    assert first.posted_at == NOW - timedelta(minutes=20)
    assert jobs[1].posted_at == NOW - timedelta(hours=3)
    assert jobs[1].remote is True  # "(Remote)" in the title
    assert jobs[2].posted_at is None
    assert all(not j.needs_detail and j.yoe_min is None for j in jobs)


def test_linkedin_last_hour_window_uses_f_tpr():
    query = build_query("software engineer", 3, 10, "India", "any")
    params = build_param_sets(query, timedelta(minutes=65))
    assert params[0]["f_TPR"] == "r3900"
    assert params[0]["geoId"] == "102713980"
    assert params[0]["keywords"] == "software engineer"
    assert "f_WT" not in params[0]  # all work types: no filter on the place search


def test_linkedin_longer_window_and_remote_query():
    query = build_query("software engineer", 3, 10, "India or remote", "both")
    params = build_param_sets(query, timedelta(hours=24))
    assert params[0]["f_TPR"] == "r86400"
    assert [p["keywords"] for p in params] == ["software engineer"]
    assert len({tuple(sorted(p.items())) for p in params}) == len(params)


# ------------------------------------------------------------------------ Instahyre


def test_instahyre_years_cover_the_range():
    query = build_query("software engineer", 3, 10, "India", "both")
    assert years_to_query(query) == [3, 6, 10]
    assert years_to_query(build_query("x", 0, 50, "India", "both")) == [0, 15, 30]


def test_instahyre_city_mapping():
    assert city_for_instahyre(build_query("x", 0, 5, "Bengaluru", "both")) == "Bangalore"
    assert city_for_instahyre(build_query("x", 0, 5, "India", "both")) is None
    assert city_for_instahyre(build_query("x", 0, 5, "Delhi NCR", "both")) == "Delhi"


def test_instahyre_parse_and_enrich():
    payload = {
        "objects": [
            {
                "id": 433344,
                "title": "Python Developer",
                "locations": "Bangalore",
                "employer": {"company_name": "Big Assets Infra"},
                "public_url": "https://www.instahyre.com/job-433344-python-developer/",
            },
            {"id": 5, "title": "Backend Engineer", "locations": "Work From Home", "employer": {}},
        ]
    }
    jobs = parse_search_json(payload)
    assert [j.job_id for j in jobs] == ["433344", "5"]
    assert jobs[0].needs_detail and jobs[0].posted_at is None
    assert jobs[1].remote is True

    class FakeHttp:
        calls = 0

        async def get_json(self, url, **kwargs):
            FakeHttp.calls += 1
            if url.endswith("/5"):
                raise HttpError(url, 404, "gone")
            return {"workex_min": 2, "workex_max": 3, "is_active": True}

    source = InstahyreSource(FakeHttp())
    enriched = run(source.enrich(jobs[0]))
    assert (enriched.yoe_min, enriched.yoe_max, enriched.needs_detail) == (2.0, 3.0, False)
    run(source.enrich(jobs[0]))
    assert FakeHttp.calls == 1  # second call served from cache
    assert run(source.enrich(jobs[1])) is None  # 404 drops the job


# ---------------------------------------------------------------------- remote feeds


def test_remoteok_skips_legal_notice_and_parses_dates():
    payload = [
        {"legal": "terms"},
        {
            "id": "1138445",
            "epoch": 1796206829,
            "company": "Acme",
            "position": "Senior Python Engineer",
            "location": "Worldwide",
            "description": "<p>You have <b>5+ years</b> of experience.</p>",
            "url": "https://remoteOK.com/remote-jobs/x-1138445",
        },
    ]
    jobs = parse_remoteok(payload)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.remote is True and job.location == "Worldwide"
    assert (job.yoe_min, job.yoe_max) == (5.0, None)
    assert job.posted_at is not None and job.posted_at.tzinfo is not None


def test_jobicy_level_fallback():
    payload = {
        "jobs": [
            {
                "id": 1,
                "jobTitle": "Software Developer",
                "companyName": "D2L",
                "jobGeo": "Anywhere",
                "jobLevel": "Senior",
                "jobDescription": "<p>Build things</p>",
                "pubDate": "2026-12-03T05:50:06+00:00",
                "url": "https://jobicy.com/jobs/1",
            }
        ]
    }
    job = parse_jobicy(payload)[0]
    assert (job.yoe_min, job.yoe_max) == (5.0, None)
    assert job.posted_at.hour == 5


def test_wwr_rss():
    xml = """<?xml version="1.0"?><rss version="2.0"><channel>
      <item>
        <title>Acme: Backend Engineer</title>
        <region>Anywhere in the World</region>
        <description>&lt;p&gt;3-5 years of experience&lt;/p&gt;</description>
        <pubDate>Fri, 13 Nov 2026 15:58:18 +0000</pubDate>
        <link>https://weworkremotely.com/remote-jobs/acme-backend-engineer</link>
      </item>
    </channel></rss>"""
    job = parse_wwr(xml)[0]
    assert job.company == "Acme" and job.title == "Backend Engineer"
    assert job.job_id == "acme-backend-engineer"
    assert (job.yoe_min, job.yoe_max) == (3.0, 5.0)
    assert job.posted_at.year == 2026


def test_himalayas_parse_and_seniority():
    payload = {
        "jobs": [
            {
                "guid": "https://himalayas.app/companies/x/jobs/y",
                "title": "Software Engineer",
                "companyName": "X",
                "seniority": ["Mid-level"],
                "locationRestrictions": [],
                "description": "<p>No years given</p>",
                "pubDate": 1796261175,
                "applicationLink": "https://himalayas.app/companies/x/jobs/y",
            }
        ]
    }
    job = parse_himalayas(payload)[0]
    assert job.location == "Worldwide"
    assert (job.yoe_min, job.yoe_max) == (2.0, 5.0)
    assert seniority_for_range(3, 10) == ["Mid-level", "Senior"]
    assert seniority_for_range(0, 1) == ["Entry-level"]


# ----------------------------------------------------------------------- company boards


def test_ashby_board_filtering_end_to_end():
    payload = {
        "jobs": [
            {
                "id": "a1",
                "title": " Senior Software Engineer",
                "location": "Bengaluru",
                "secondaryLocations": [{"location": "Remote (India)"}],
                "publishedAt": "2026-12-03T11:30:00.000+00:00",
                "isListed": True,
                "workplaceType": "Hybrid",
                "address": {"postalAddress": {"addressCountry": "India"}},
                "jobUrl": "https://jobs.ashbyhq.com/acme/a1",
                "descriptionPlain": "You bring 5-8 years of experience.",
            },
            {
                "id": "a2",
                "title": "Software Engineer",
                "location": "New York, NY",
                "publishedAt": "2026-12-03T11:30:00.000+00:00",
                "workplaceType": "OnSite",
                "address": {"postalAddress": {"addressCountry": "USA"}},
                "jobUrl": "https://jobs.ashbyhq.com/acme/a2",
                "descriptionPlain": "",
            },
            {"id": "a3", "title": "Hidden", "isListed": False, "jobUrl": "https://x"},
        ]
    }
    jobs = parse_ashby("acme", payload)
    assert [j.job_id for j in jobs] == ["a1", "a2"]
    a1 = jobs[0]
    assert a1.title == "Senior Software Engineer"  # leading space trimmed
    assert (a1.yoe_min, a1.yoe_max) == (5.0, 8.0)
    assert a1.company == "Acme"
    assert "India" in a1.location

    query = build_query("software engineer", 3, 10, "India or remote", "both")
    from jobbot.filters import matches

    assert matches(a1, query, now=NOW, window=timedelta(hours=2))
    assert not matches(jobs[1], query, now=NOW, window=timedelta(hours=2))  # New York, on-site
    assert not matches(a1, query, now=NOW, window=timedelta(minutes=10))  # published 30 min ago


def test_greenhouse_parse_unescapes_content():
    payload = {
        "jobs": [
            {
                "id": 123,
                "title": "Software Engineer",
                "company_name": "Okta",
                "absolute_url": "https://example.com/jobs/123",
                "location": {"name": "Bengaluru"},
                "offices": [{"name": "Bangalore", "location": "Bengaluru, India"}],
                "first_published": "2026-12-03T08:51:53-05:00",
                "content": "&lt;p&gt;Minimum 4 years of experience&lt;/p&gt;",
            }
        ]
    }
    job = parse_greenhouse("okta", payload)[0]
    assert job.company == "Okta"
    assert (job.yoe_min, job.yoe_max) == (4.0, None)
    assert job.posted_at.hour == 13  # 08:51 at UTC-5 -> 13:51 UTC


def test_lever_parse():
    payload = [
        {
            "id": "l1",
            "text": "Backend Engineer",
            "hostedUrl": "https://jobs.lever.co/meesho/l1",
            "categories": {"location": "Bangalore", "allLocations": ["Bangalore"]},
            "country": "IN",
            "workplaceType": "hybrid",
            "createdAt": 1796206829000,
            "descriptionPlain": "3+ years of experience",
            "lists": [{"text": "x", "content": "<li>Python</li>"}],
        }
    ]
    job = parse_lever("meesho", payload)[0]
    assert job.company == "Meesho" and job.remote is False
    assert (job.yoe_min, job.yoe_max) == (3.0, None)
    assert job.posted_at.year == 2026


# ------------------------------------------------- LinkedIn random 429s / partial results


def test_linkedin_keeps_partial_results_when_blocked_part_way():
    from jobbot.http import BlockedError
    from jobbot.sources.linkedin import LinkedInSource

    html = (FIXTURES / "linkedin_search.html").read_text(encoding="utf-8")

    class FakeHttp:
        calls = 0

        async def get_text(self, url, **kwargs):
            FakeHttp.calls += 1
            assert kwargs["block_retries"] == 0  # Respect rate limits
            if FakeHttp.calls > 1:
                raise BlockedError(url, 429, "HTTP 429")
            return html

    import pytest
    from jobbot.sources.base import SourceError
    from jobbot.models import SearchQuery

    query = SearchQuery(roles=("software engineer", "product manager"), locations=("India",))
    with pytest.raises(SourceError) as caught:
        run(LinkedInSource(FakeHttp()).fetch(query, timedelta(hours=1)))
    assert caught.value.partial and caught.value.blocked
    assert len(caught.value.jobs) == 3 and FakeHttp.calls == 2


def test_linkedin_all_blocked_raises():
    import pytest

    from jobbot.http import BlockedError
    from jobbot.sources.linkedin import LinkedInSource

    class FakeHttp:
        async def get_text(self, url, **kwargs):
            raise BlockedError(url, 429, "HTTP 429")

    query = build_query("software engineer", 3, 10, "India", "onsite")
    from jobbot.sources.base import SourceError
    with pytest.raises(SourceError) as caught:
        run(LinkedInSource(FakeHttp()).fetch(query, timedelta(hours=1)))
    assert caught.value.blocked and not caught.value.partial
    assert not caught.value.jobs


# --------------------------------------------------- work type: LinkedIn / Ashby / Lever


def test_linkedin_requests_per_work_type_preset():
    # LinkedIn's logged-out search ignores its work-type filter (checked live), so it is never sent.
    def keywords(workplace):
        query = build_query("software engineer", 3, 10, "India", workplace)
        params = build_param_sets(query, timedelta(minutes=65))
        assert all("f_WT" not in p for p in params)
        return [p["keywords"] for p in params]

    assert keywords("hybrid") == ["software engineer"]
    assert keywords("onsite") == ["software engineer"]
    assert keywords("onsite+hybrid") == ["software engineer"]
    assert keywords("remote") == ["software engineer remote"]
    assert keywords("any") == ["software engineer"]
    assert keywords("hybrid+remote") == ["software engineer"]


def test_linkedin_jobs_never_get_a_made_up_work_type():
    html = (FIXTURES / "linkedin_search.html").read_text(encoding="utf-8")
    jobs = parse_search_html(html, NOW)
    assert all(j.work_mode is None for j in jobs)
    assert [j.remote for j in jobs] == [None, True, None]  # only the one saying "(Remote)"


def test_ashby_and_lever_report_work_type():
    ashby = parse_ashby("acme", {"jobs": [
        {"id": "1", "title": "Engineer", "jobUrl": "https://x/1", "location": "Pune", "workplaceType": "Hybrid"},
        {"id": "2", "title": "Engineer", "jobUrl": "https://x/2", "location": "Pune", "workplaceType": "OnSite"},
        {"id": "3", "title": "Engineer", "jobUrl": "https://x/3", "location": "Pune", "workplaceType": "Remote"},
    ]})
    assert [j.work_mode for j in ashby] == ["hybrid", "onsite", "remote"]
    assert [j.remote for j in ashby] == [False, False, True]
    lever = parse_lever("acme", [
        {"id": "a", "text": "Engineer", "hostedUrl": "https://y/a", "categories": {"location": "Pune"},
         "workplaceType": "hybrid"},
    ])
    assert lever[0].work_mode == "hybrid" and lever[0].remote is False


def test_linkedin_detail_html_reads_years():
    html = (FIXTURES / "linkedin_detail.html").read_text(encoding="utf-8")
    assert parse_detail_html(html) == (5.0, None)
    assert parse_detail_html("<div>No numbers here</div>") is None


def test_linkedin_enrich_fills_years_from_detail_page():
    from jobbot.http import BlockedError

    detail = (FIXTURES / "linkedin_detail.html").read_text(encoding="utf-8")
    job = make_job(source="linkedin", job_id="4497641426", needs_detail=True, yoe_min=None)

    class FakeHttp:
        async def get_text(self, url, **kwargs):
            assert "jobPosting/4497641426" in url
            assert kwargs["block_retries"] == 0
            return detail

    enriched = run(LinkedInSource(FakeHttp()).enrich(job))
    assert enriched.needs_detail is False
    assert (enriched.yoe_min, enriched.yoe_max) == (5.0, None)


def test_linkedin_enrich_keeps_job_when_blocked():
    from jobbot.http import BlockedError

    job = make_job(source="linkedin", job_id="1", needs_detail=True, yoe_min=None)

    class FakeHttp:
        async def get_text(self, url, **kwargs):
            raise BlockedError(url, 429, "HTTP 429")

    enriched = run(LinkedInSource(FakeHttp()).enrich(job))
    assert enriched.needs_detail is False and enriched.yoe_min is None


def test_greenhouse_reads_years_from_title():
    payload = {
        "jobs": [
            {
                "id": 9,
                "title": "Backend Engineer (3-5 yrs)",
                "absolute_url": "https://boards.greenhouse.io/x/jobs/9",
                "location": {"name": "Bengaluru"},
                "first_published": "2026-12-03T10:00:00.000Z",
                "content": "<p>Join us.</p>",
                "company_name": "Acme",
            }
        ]
    }
    job = parse_greenhouse("acme", payload)[0]
    assert (job.yoe_min, job.yoe_max) == (3.0, 5.0)


def test_linkedin_parsed_jobs_skip_detail_requests():
    class NoHttp:
        async def get_text(self, *args, **kwargs):
            raise AssertionError("Unexpected detail request")

    jobs = parse_search_html((FIXTURES / "linkedin_search.html").read_text(encoding="utf-8"), NOW)
    source = LinkedInSource(NoHttp())
    for job in jobs:
        assert not job.needs_detail
        assert run(source.enrich(job)) == job
