"""E-mail delivery of the hourly jobs through Brevo's transactional API.

One e-mail per recipient per watch per run, holding every new job with its link. The e-mail is
built from the jobs the poller already found, so nothing is fetched or filtered again.
Sending is best effort: errors are logged and never raised to the caller.
"""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .emails import mask
from .filters import job_mode
from .formatting import experience_text
from .models import Job, Watch
from .util import format_age, truncate, utcnow

log = logging.getLogger(__name__)

BREVO_SEND_URL = "https://api.brevo.com/v3/smtp/email"
MAX_RECIPIENTS_PER_CALL = 2000  # Brevo's limit for messageVersions
RETRY_PAUSES = (2.0, 6.0)  # seconds before the 2nd and 3rd attempt

_MODE_LABELS = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site"}


# ---------------------------------------------------------------------------- content


def _one_line(text: str) -> str:
    return " ".join((text or "").split())


def _safe_url(url: str) -> str | None:
    parts = urlsplit(url or "")
    return url if parts.scheme in ("http", "https") and parts.netloc else None


def _facts(job: Job, now: datetime) -> list[str]:
    facts: list[str] = []
    exp = experience_text(job)
    if exp:
        facts.append(exp)
    badge = _MODE_LABELS.get(job_mode(job) or "")
    if badge:
        facts.append(badge)
    if job.posted_at:
        facts.append(f"posted {format_age(job.posted_at, now)}")
    facts.append(f"via {job.source_label}")
    return facts


def _grouped(watch: Watch, jobs: list[Job]) -> list[Job]:
    """Company watches group their jobs by company (newest first inside each group)."""
    if not watch.is_company_watch:
        return list(jobs)
    return sorted(jobs, key=lambda j: (j.company or "").casefold())


def build_subject(watch: Watch, jobs: list[Job]) -> str:
    noun = "job" if len(jobs) == 1 else "jobs"
    if watch.is_company_watch:
        return truncate(_one_line(f"{len(jobs)} new {noun} at {', '.join(watch.companies)}"), 150)
    return truncate(_one_line(f"{len(jobs)} new {noun}: {watch.query.describe()}"), 150)


def build_text(watch: Watch, jobs: list[Job], now: datetime | None = None) -> str:
    now = now or utcnow()
    noun = "job" if len(jobs) == 1 else "jobs"
    if watch.is_company_watch:
        head = f"{len(jobs)} new {noun} at {', '.join(watch.companies)}"
    else:
        head = f"{len(jobs)} new {noun} for: {watch.query.describe()}"
    lines = [head, ""]
    previous_company: str | None = None
    for index, job in enumerate(_grouped(watch, jobs), start=1):
        if watch.is_company_watch and job.company != previous_company:
            previous_company = job.company
            lines.append(f"== {_one_line(job.company) or 'Unknown company'} ==")
        lines.append(f"{index}. {_one_line(job.title)}")
        where = " - ".join(part for part in (_one_line(job.company), _one_line(job.location)) if part)
        if where:
            lines.append(f"   {where}")
        lines.append(f"   {' | '.join(_facts(job, now))}")
        lines.append(f"   {job.url}")
        lines.append("")
    lines.append(_footer_text(watch))
    return "\n".join(lines)


def build_html(watch: Watch, jobs: list[Job], now: datetime | None = None) -> str:
    now = now or utcnow()
    esc = html.escape
    noun = "job" if len(jobs) == 1 else "jobs"
    rows: list[str] = []
    previous_company: str | None = None
    for job in _grouped(watch, jobs):
        if watch.is_company_watch and job.company != previous_company:
            previous_company = job.company
            rows.append(
                '<tr><td style="padding:16px 0 2px 0;font-size:15px;font-weight:700;color:#111827">'
                f"{esc(_one_line(job.company) or 'Unknown company')}</td></tr>"
            )
        url = _safe_url(job.url)
        title = esc(_one_line(job.title) or "Job")
        title_html = (
            f'<a href="{esc(url, quote=True)}" style="color:#1a56db;text-decoration:none">{title}</a>'
            if url
            else title
        )
        where = " &middot; ".join(
            esc(part) for part in (_one_line(job.company), _one_line(job.location)) if part
        )
        facts = " &middot; ".join(esc(f) for f in _facts(job, now))
        link_line = (
            f'<div style="font-size:12px;margin-top:4px"><a href="{esc(url, quote=True)}" '
            f'style="color:#6b7280">{esc(url)}</a></div>'
            if url
            else ""
        )
        rows.append(
            '<tr><td style="padding:12px 0;border-bottom:1px solid #e5e7eb">'
            f'<div style="font-size:16px;font-weight:600">{title_html}</div>'
            f'<div style="font-size:14px;color:#374151;margin-top:2px">{where}</div>'
            f'<div style="font-size:13px;color:#6b7280;margin-top:2px">{facts}</div>'
            f"{link_line}</td></tr>"
        )
    return (
        '<!DOCTYPE html><html><body style="margin:0;padding:16px;background:#f9fafb;'
        'font-family:Arial,Helvetica,sans-serif;color:#111827">'
        '<table role="presentation" width="100%" style="max-width:640px;margin:0 auto;background:#ffffff;'
        'padding:16px 20px;border-radius:8px"><tr><td>'
        f'<h2 style="margin:0 0 4px 0;font-size:18px">{len(jobs)} new {noun}</h2>'
        + (
            f'<div style="font-size:13px;color:#6b7280;margin-bottom:8px">{esc(", ".join(watch.companies))}</div>'
            if watch.is_company_watch
            else f'<div style="font-size:13px;color:#6b7280;margin-bottom:8px">{esc(watch.query.describe())}</div>'
        ) +
        f'<table role="presentation" width="100%">{"".join(rows)}</table>'
        f'<p style="font-size:12px;color:#9ca3af;margin-top:16px">{esc(_footer_text(watch))}</p>'
        "</td></tr></table></body></html>"
    )


def _footer_text(watch: Watch) -> str:
    if watch.is_company_watch:
        return (
            f"You get this because company watch #{watch.id} lists your address. "
            "Ask a server admin to run /companywatch edit to remove it."
        )
    return (
        f"You get this because job alert #{watch.id} in a Discord channel lists your address. "
        "Ask a server admin to run /watch edit to remove it."
    )


# ---------------------------------------------------------------------------- sending


class BrevoEmailer:
    """Sends a watch's jobs to its e-mail addresses. Never raises from `send_watch_email`."""

    def __init__(
        self,
        api_key: str,
        sender_email: str,
        sender_name: str = "Job Alerts",
        *,
        timeout: float = 20.0,
        url: str = BREVO_SEND_URL,
    ) -> None:
        self._api_key = api_key
        self.sender_email = sender_email
        self.sender_name = sender_name or "Job Alerts"
        self.timeout = timeout
        self.url = url
        self._session: aiohttp.ClientSession | None = None

    def __repr__(self) -> str:  # never show the key
        return f"BrevoEmailer(sender={mask(self.sender_email)})"

    def payload(self, watch: Watch, jobs: list[Job], now: datetime | None = None) -> dict[str, Any]:
        """The Brevo request body. One message version per recipient, so nobody sees the others."""
        return {
            "sender": {"email": self.sender_email, "name": self.sender_name},
            "subject": build_subject(watch, jobs),
            "htmlContent": build_html(watch, jobs, now),
            "textContent": build_text(watch, jobs, now),
            "messageVersions": [{"to": [{"email": address}]} for address in watch.emails],
        }

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout))
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def send_watch_email(self, watch: Watch, jobs: list[Job]) -> bool:
        """True when Brevo accepted the e-mail. All errors are logged, none are raised."""
        if not jobs or not watch.emails:
            return False
        try:
            return await self._send(watch, jobs)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - e-mail must never disturb the bot
            log.exception("e-mail for watch %s failed", watch.id)
            return False

    async def _send(self, watch: Watch, jobs: list[Job]) -> bool:
        body = self.payload(watch, jobs)
        recipients = len(body["messageVersions"])
        if recipients > MAX_RECIPIENTS_PER_CALL:
            body["messageVersions"] = body["messageVersions"][:MAX_RECIPIENTS_PER_CALL]
        headers = {"api-key": self._api_key, "accept": "application/json", "content-type": "application/json"}
        session = await self._get_session()
        last = "no attempt"
        for attempt in range(len(RETRY_PAUSES) + 1):
            try:
                async with session.post(self.url, json=body, headers=headers) as resp:
                    if resp.status < 300:
                        log.info(
                            "e-mailed %d job(s) of watch %s to %d recipient(s)", len(jobs), watch.id, recipients
                        )
                        return True
                    detail = truncate((await resp.text()).replace("\n", " "), 300)
                    last = f"HTTP {resp.status}: {detail}"
                    if resp.status != 429 and resp.status < 500:
                        break  # a rejected request (bad key, unverified sender) will not improve
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last = f"{type(exc).__name__}: {exc}"
            if attempt < len(RETRY_PAUSES):
                await asyncio.sleep(RETRY_PAUSES[attempt])
        log.warning("e-mail for watch %s was not sent (%s)", watch.id, last)
        return False
