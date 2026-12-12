from __future__ import annotations

import logging

from ..http import HttpClient
from .base import FeedSource, JobSource, SourceError
from .company_boards import AshbySource, GreenhouseSource, LeverSource, load_companies
from .amazon import AmazonSource
from .weekday import WeekdaySource
from .instahyre import InstahyreSource
from .linkedin import LinkedInSource
from .remote_feeds import HimalayasSource, JobicySource, RemoteOKSource, WeWorkRemotelySource
from .smartrecruiters import SmartRecruitersSource
from .workday import WorkdaySource, parse_workday_board

log = logging.getLogger(__name__)

__all__ = ["FeedSource", "JobSource", "SourceError", "build_sources", "load_companies"]

_BOARD_ATS = frozenset({"ashby", "greenhouse", "lever", "smartrecruiters", "workday"})


def build_sources(
    http: HttpClient, enabled: list[str], companies: dict[str, list]
) -> list[JobSource]:
    workday_boards = []
    for entry in companies.get("workday") or []:
        board = parse_workday_board(entry)
        if board is None:
            log.warning("workday entry skipped (could not parse): %r", entry)
            continue
        workday_boards.append(board)

    factories = {
        "amazon": lambda: AmazonSource(http),
        "weekday": lambda: WeekdaySource(http),
        "linkedin": lambda: LinkedInSource(http),
        "instahyre": lambda: InstahyreSource(http),
        "remoteok": lambda: RemoteOKSource(http),
        "himalayas": lambda: HimalayasSource(http),
        "jobicy": lambda: JobicySource(http),
        "weworkremotely": lambda: WeWorkRemotelySource(http),
        "ashby": lambda: AshbySource(http, companies.get("ashby", [])),
        "greenhouse": lambda: GreenhouseSource(http, companies.get("greenhouse", [])),
        "lever": lambda: LeverSource(http, companies.get("lever", [])),
        "smartrecruiters": lambda: SmartRecruitersSource(
            http, companies.get("smartrecruiters", [])
        ),
        "workday": lambda: WorkdaySource(http, workday_boards),
    }
    sources: list[JobSource] = []
    for name in enabled:
        factory = factories.get(name)
        if factory is None:
            log.warning("unknown source %r in ENABLED_SOURCES, ignoring", name)
            continue
        if name in _BOARD_ATS:
            if name == "workday":
                if not workday_boards:
                    log.info("source workday has no companies configured, skipping")
                    continue
            elif not companies.get(name):
                log.info("source %s has no companies configured, skipping", name)
                continue
        sources.append(factory())
    return sources
