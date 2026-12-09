"""Polite HTTP client: one request at a time per host, a minimum delay between requests,
bounded retries, a size cap, and a circuit breaker when a site answers 403/429."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import aiohttp

log = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
BLOCK_COOLDOWN_SECONDS = 15 * 60
LINKEDIN_COOLDOWNS = (3600, 7200, 14400, 28800)
LINKEDIN_FORBIDDEN_COOLDOWN = 86400


def is_linkedin(host: str) -> bool:
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def parse_retry_after(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        if value.strip().isdigit():
            return float(int(value.strip()))
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return 0.0
MAX_BODY_BYTES = 40 * 1024 * 1024


class HttpError(Exception):
    def __init__(self, url: str, status: int | None, message: str) -> None:
        super().__init__(f"{message} ({url})")
        self.url = url
        self.status = status


class BlockedError(HttpError):
    """The site refused us (403/429) or we are cooling down after that."""

    def __init__(self, url, status, message, retry_after=0.0):
        super().__init__(url, status, message)
        self.retry_after = retry_after


class CooldownError(BlockedError):
    """Request skipped because the host is cooling down."""


class HttpClient:
    def __init__(self, *, min_delay: float = 2.0, timeout: float = 30.0) -> None:
        self.min_delay = min_delay
        self.timeout = timeout
        self._session: aiohttp.ClientSession | None = None
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._next_ok: dict[str, float] = defaultdict(float)
        self._blocked_until: dict[str, float] = defaultdict(float)
        self._block_streak: dict[str, int] = defaultdict(int)
        self._block_status: dict[str, int] = defaultdict(lambda: 429)

    def _linkedin_block(self, host: str, exc: BlockedError) -> None:
        self._block_streak[host] += 1
        streak = self._block_streak[host]
        cooldown = LINKEDIN_COOLDOWNS[min(streak - 1, 3)]
        if exc.status == 403:
            cooldown = max(cooldown, LINKEDIN_FORBIDDEN_COOLDOWN)
        cooldown = max(cooldown, exc.retry_after)
        self._blocked_until[host] = time.monotonic() + cooldown
        self._block_status[host] = exc.status or 429
        log.warning(
            "%s HTTP %s: block streak=%d, cooldown=%.0fs, Retry-After=%.0fs",
            host, exc.status, streak, cooldown, exc.retry_after
        )

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout),
                headers={
                    "User-Agent": DEFAULT_USER_AGENT,
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def get_bytes(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        delay: float | None = None,
        retries: int = 2,
        block_retries: int = 0,
    ) -> bytes:
        """`block_retries`: how many times to retry a 403/429 (with a growing pause) before
        treating the site as blocking us. Some sites answer a share of requests with 429 at random."""
        host = urlsplit(url).netloc
        wait_after = self.min_delay if delay is None else delay
        async with self._locks[host]:
            now = time.monotonic()
            if now < self._blocked_until[host]:
                raise CooldownError(
                    url, self._block_status[host],
                    f"{host} cooling down for {self._blocked_until[host] - now:.0f}s"
                )
            last_error: Exception | None = None
            attempt = 0
            blocked_count = 0
            while attempt <= retries:
                pause = self._next_ok[host] - time.monotonic()
                if pause > 0:
                    await asyncio.sleep(pause)
                try:
                    return await self._request(url, params, headers, method="GET")
                except BlockedError as exc:
                    if is_linkedin(host):
                        self._linkedin_block(host, exc)
                        raise
                    if blocked_count >= block_retries:
                        self._blocked_until[host] = time.monotonic() + BLOCK_COOLDOWN_SECONDS
                        raise
                    blocked_count += 1
                    backoff = 6.0 * blocked_count
                    log.info("%s answered 429/403, retrying in %.0fs (%d/%d)", host, backoff, blocked_count, block_retries)
                    await asyncio.sleep(backoff)
                    continue
                except (aiohttp.ClientError, asyncio.TimeoutError, HttpError) as exc:
                    last_error = exc
                    if isinstance(exc, HttpError) and exc.status and exc.status < 500:
                        raise
                    log.warning("GET %s failed (attempt %d): %s", url, attempt + 1, exc)
                    await asyncio.sleep(1.5 * (attempt + 1))
                finally:
                    self._next_ok[host] = time.monotonic() + wait_after
                attempt += 1
            raise HttpError(url, None, f"giving up: {last_error}")

    async def post_bytes(
        self,
        url: str,
        *,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        delay: float | None = None,
        retries: int = 2,
        block_retries: int = 0,
    ) -> bytes:
        """Same politeness rules as get_bytes, for JSON POST bodies (Workday CXS)."""
        host = urlsplit(url).netloc
        wait_after = self.min_delay if delay is None else delay
        async with self._locks[host]:
            now = time.monotonic()
            if now < self._blocked_until[host]:
                raise CooldownError(
                    url, self._block_status[host],
                    f"{host} cooling down for {self._blocked_until[host] - now:.0f}s"
                )
            last_error: Exception | None = None
            attempt = 0
            blocked_count = 0
            while attempt <= retries:
                pause = self._next_ok[host] - time.monotonic()
                if pause > 0:
                    await asyncio.sleep(pause)
                try:
                    return await self._request(
                        url, None, headers, method="POST", json_body=json_body
                    )
                except BlockedError as exc:
                    if is_linkedin(host):
                        self._linkedin_block(host, exc)
                        raise
                    if blocked_count >= block_retries:
                        self._blocked_until[host] = time.monotonic() + BLOCK_COOLDOWN_SECONDS
                        raise
                    blocked_count += 1
                    backoff = 6.0 * blocked_count
                    log.info(
                        "%s answered 429/403, retrying in %.0fs (%d/%d)",
                        host, backoff, blocked_count, block_retries,
                    )
                    await asyncio.sleep(backoff)
                    continue
                except (aiohttp.ClientError, asyncio.TimeoutError, HttpError) as exc:
                    last_error = exc
                    if isinstance(exc, HttpError) and exc.status and exc.status < 500:
                        raise
                    log.warning("POST %s failed (attempt %d): %s", url, attempt + 1, exc)
                    await asyncio.sleep(1.5 * (attempt + 1))
                finally:
                    self._next_ok[host] = time.monotonic() + wait_after
                attempt += 1
            raise HttpError(url, None, f"giving up: {last_error}")

    async def _request(
        self,
        url: str,
        params: dict[str, Any] | None,
        headers: dict[str, str] | None,
        *,
        method: str = "GET",
        json_body: Any = None,
    ) -> bytes:
        session = await self._get_session()
        request = session.post if method.upper() == "POST" else session.get
        kwargs: dict[str, Any] = {"headers": headers}
        if method.upper() == "POST":
            kwargs["json"] = json_body if json_body is not None else {}
        else:
            kwargs["params"] = params
        async with request(url, **kwargs) as resp:
            if resp.status in (403, 429):
                raise BlockedError(
                    url, resp.status, f"HTTP {resp.status}",
                    retry_after=parse_retry_after(resp.headers.get("Retry-After"))
                )
            if resp.status >= 400:
                raise HttpError(url, resp.status, f"HTTP {resp.status}")
            chunks: list[bytes] = []
            size = 0
            async for chunk in resp.content.iter_chunked(64 * 1024):
                size += len(chunk)
                if size > MAX_BODY_BYTES:
                    raise HttpError(url, None, "response too large")
                chunks.append(chunk)
            host = urlsplit(url).netloc
            if is_linkedin(host):
                self._block_streak[host] = 0
            return b"".join(chunks)

    async def get_text(self, url: str, **kwargs: Any) -> str:
        return (await self.get_bytes(url, **kwargs)).decode("utf-8", errors="replace")

    async def get_json(self, url: str, **kwargs: Any) -> Any:
        body = await self.get_bytes(url, **kwargs)
        try:
            return json.loads(body)
        except ValueError as exc:
            raise HttpError(url, None, f"invalid JSON: {exc}") from exc

    async def post_json(self, url: str, *, json_body: Any = None, **kwargs: Any) -> Any:
        body = await self.post_bytes(url, json_body=json_body, **kwargs)
        try:
            return json.loads(body)
        except ValueError as exc:
            raise HttpError(url, None, f"invalid JSON: {exc}") from exc
