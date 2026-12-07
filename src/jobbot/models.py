from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

ONSITE = "onsite"
HYBRID = "hybrid"
REMOTE = "remote"
ALL_MODES = (ONSITE, HYBRID, REMOTE)
ANY = "any"
BOTH = "both"  # old name for "any", still accepted for watches saved earlier
# What the /watch add and /jobs dropdown offers.
WORKPLACE_PRESETS = (
    ANY, ONSITE, HYBRID, REMOTE, "onsite+hybrid", "hybrid+remote", "onsite+remote",
)

MAX_ROLES = 5
MAX_LOCATIONS = 4


@dataclass(frozen=True, slots=True)
class Job:
    """One job listing, normalised across all sources."""

    source: str  # stable key, e.g. "linkedin"
    source_label: str  # shown to users, e.g. "LinkedIn"
    job_id: str
    title: str
    company: str
    location: str
    url: str
    posted_at: datetime | None = None  # timezone aware, None when the site gives no date
    remote: bool | None = None  # None = unknown
    yoe_min: float | None = None  # None = unknown
    yoe_max: float | None = None  # None with yoe_min set = open ended ("5+ years")
    needs_detail: bool = False  # experience can only be read from a second request
    work_mode: str | None = None  # "onsite", "hybrid" or "remote" when the site says; None = unknown

    @property
    def uid(self) -> str:
        return f"{self.source}:{self.job_id}"

    @property
    def dedupe_key(self) -> tuple[str, str, str]:
        return (self.company.casefold(), self.title.casefold(), self.location.casefold())


@dataclass(frozen=True, slots=True)
class SearchQuery:
    """What a channel (or a one-off /jobs call) is looking for."""

    roles: tuple[str, ...]
    yoe_min: float = 0
    yoe_max: float = 50
    locations: tuple[str, ...] = ("India",)
    workplaces: tuple[str, ...] = ALL_MODES  # any subset of onsite / hybrid / remote
    # Company watches only. Not part of cache_key: sources that ignore companies share one fetch.
    companies: tuple[str, ...] = ()

    @property
    def cache_key(self) -> str:
        return "|".join(
            (
                ",".join(self.roles),
                f"{self.yoe_min:g}-{self.yoe_max:g}",
                ",".join(self.locations),
                "+".join(self.workplaces),
            )
        ).casefold()

    def describe(self) -> str:
        yoe = (
            "any experience"
            if self.yoe_min <= 0 and self.yoe_max >= 50
            else f"{self.yoe_min:g}-{self.yoe_max:g} yrs"
        )
        where = " / ".join(self.locations)
        modes = [m for m in ALL_MODES if m in self.workplaces]
        if modes == [REMOTE]:
            where = f"remote ({where})"
        else:
            kinds = modes[0] if len(modes) == 1 else ", ".join(modes[:-1]) + f" or {modes[-1]}"
            where = f"{where}: {kinds}"
        return f"{', '.join(self.roles)} | {yoe} | {where}"


@dataclass(slots=True)
class Watch:
    """A saved search that is checked every hour and posted to a channel."""

    id: int
    guild_id: int
    channel_id: int
    role: str
    yoe_min: float
    yoe_max: float
    location: str
    workplace: str
    notify_role_id: int | None = None
    enabled: bool = True
    created_by: int | None = None
    created_at: datetime | None = None
    emails: list[str] = field(default_factory=list)  # who also gets the hourly jobs by e-mail
    # Company watches: a non-empty `companies` list makes this a company watch. It is delivered by
    # `delivery` (email / discord / both) and never shows up as a channel watch.
    companies: list[str] = field(default_factory=list)
    delivery: str = "discord"
    notify_user_id: int | None = None  # Discord user pinged with company watch posts
    query: SearchQuery = field(init=False)

    def __post_init__(self) -> None:
        self.rebuild_query()

    @property
    def is_company_watch(self) -> bool:
        return bool(self.companies)

    @property
    def seen_scope(self) -> int:
        """Key for the 'already seen' memory. Company watches use -id so they never share with a channel."""
        return -self.id if self.is_company_watch else self.channel_id

    @property
    def delivers_to_discord(self) -> bool:
        return (not self.is_company_watch) or self.delivery in ("discord", "both")

    @property
    def delivers_by_email(self) -> bool:
        if not self.emails:
            return False
        return (not self.is_company_watch) or self.delivery in ("email", "both")

    def rebuild_query(self) -> None:
        """Recreates `query` from the raw fields. Call after editing role, years, location or workplace."""
        # Imported here to avoid a circular import (filters imports models).
        from .filters import build_query

        self.query = build_query(
            self.role, self.yoe_min, self.yoe_max, self.location, self.workplace,
            companies=tuple(self.companies),
        )
