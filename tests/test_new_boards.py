"""SmartRecruiters and Workday board sources (extension ATS)."""

from conftest import run
from jobbot.http import HttpClient
from jobbot.sources import build_sources
from jobbot.sources.smartrecruiters import parse_smartrecruiters
from jobbot.sources.workday import (
    board_from_url,
    parse_workday_board,
    parse_workday_page,
)


def test_smartrecruiters_parser_maps_fields():
    payload = {
        "totalFound": 1,
        "content": [
            {
                "id": "7440001",
                "name": "Software Engineer 3-5 yrs",
                "releasedDate": "2026-12-01T12:00:00.000Z",
                "company": {"identifier": "acme", "name": "Acme Inc"},
                "location": {
                    "city": "Bengaluru",
                    "country": "in",
                    "remote": False,
                    "hybrid": True,
                    "fullLocation": "Bengaluru, India",
                },
            }
        ],
    }
    jobs = parse_smartrecruiters("acme", payload)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.source == "smartrecruiters" and job.job_id == "7440001"
    assert job.company == "Acme Inc" and job.work_mode == "hybrid"
    assert "smartrecruiters.com/acme/7440001" in job.url
    assert job.yoe_min == 3.0 and job.yoe_max == 5.0


def test_workday_url_and_page_parser():
    board = board_from_url(
        "https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite",
        label="NVIDIA",
    )
    assert board is not None
    assert board.tenant == "nvidia" and board.wd == "wd5"
    assert board.site == "NVIDIAExternalCareerSite"
    assert board.label == "NVIDIA"

    payload = {
        "total": 1,
        "jobPostings": [
            {
                "title": "Senior Software Engineer",
                "externalPath": "/job/US-CA/Senior-Software-Engineer_JR1",
                "locationsText": "Santa Clara, CA, Remote",
                "bulletFields": ["JR1"],
                "postedOn": "2026-11-01T00:00:00.000Z",
            }
        ],
    }
    jobs = parse_workday_page(board, payload)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.source == "workday" and job.job_id == "JR1"
    assert job.company == "NVIDIA" and job.remote is True
    assert "NVIDIAExternalCareerSite/job/" in job.url


def test_workday_object_entry_parses():
    board = parse_workday_board(
        {"tenant": "adobe", "wd": "wd5", "site": "external_experienced", "label": "Adobe"}
    )
    assert board is not None and board.list_url.endswith("/adobe/external_experienced/jobs")


def test_build_sources_registers_new_ats_and_honours_combos():
    companies = {
        "ashby": ["zapier"],
        "greenhouse": ["stripe"],
        "lever": ["cred"],
        "smartrecruiters": ["glean"],
        "workday": ["https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"],
    }
    http = HttpClient(min_delay=0.01)

    all_five = build_sources(
        http,
        ["ashby", "greenhouse", "lever", "smartrecruiters", "workday"],
        companies,
    )
    assert [s.name for s in all_five] == [
        "ashby", "greenhouse", "lever", "smartrecruiters", "workday",
    ]

    combo = build_sources(http, ["greenhouse", "workday"], companies)
    assert [s.name for s in combo] == ["greenhouse", "workday"]

    only_one = build_sources(http, ["smartrecruiters"], companies)
    assert [s.name for s in only_one] == ["smartrecruiters"]

    empty = build_sources(http, ["smartrecruiters"], {"smartrecruiters": []})
    assert empty == []

    run(http.close())
