from __future__ import annotations

from datetime import datetime
from typing import Iterator, Sequence

import discord

from .filters import job_experience, job_mode
from .models import Job, SearchQuery
from .util import truncate

SOURCE_COLORS = {
    "linkedin": 0x0A66C2,
    "instahyre": 0x2B6CB0,
    "remoteok": 0xEF4B4B,
    "himalayas": 0x1F8A70,
    "jobicy": 0xF39C12,
    "weworkremotely": 0x1D6A8E,
    "ashby": 0x6C5CE7,
    "greenhouse": 0x24A47F,
    "lever": 0x2D3436,
    "smartrecruiters": 0x0F6CBD,
    "workday": 0xF48024,
}
EMBEDS_PER_MESSAGE = 10


def experience_text(job: Job) -> str | None:
    """Only experience that the listing states; guesses from the title are not shown."""
    if job.yoe_min is None:
        return None
    if job.yoe_max is None:
        return f"{job.yoe_min:g}+ yrs"
    if job.yoe_max == job.yoe_min:
        return f"{job.yoe_min:g} yrs"
    return f"{job.yoe_min:g}-{job.yoe_max:g} yrs"


_MODE_LABELS = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site"}


def job_embed(job: Job) -> discord.Embed:
    lines = []
    head = f"**{truncate(job.company, 80)}**" if job.company else ""
    where = truncate(job.location, 120)
    lines.append(" · ".join(part for part in (head, where) if part) or "—")
    facts: list[str] = []
    exp = experience_text(job)
    if exp:
        facts.append(exp)
    badge = _MODE_LABELS.get(job_mode(job) or "")
    if badge:
        facts.append(badge)
    if job.posted_at:
        facts.append(f"<t:{int(job.posted_at.timestamp())}:R>")
    else:
        facts.append("posting date not shown by site")
    lines.append(" · ".join(facts))
    embed = discord.Embed(
        title=truncate(job.title, 200),
        url=job.url,
        description="\n".join(lines),
        color=SOURCE_COLORS.get(job.source, 0x5865F2),
    )
    embed.set_footer(text=f"via {job.source_label}")
    return embed


def chunk_embeds(embeds: Sequence[discord.Embed]) -> Iterator[list[discord.Embed]]:
    for i in range(0, len(embeds), EMBEDS_PER_MESSAGE):
        yield list(embeds[i : i + EMBEDS_PER_MESSAGE])


def watch_summary(query: SearchQuery) -> str:
    return query.describe()


def posted_since_text(now: datetime, since_label: str) -> str:
    return f"in the last {since_label}"
