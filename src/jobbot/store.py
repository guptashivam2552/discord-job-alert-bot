"""State for the bot: watches, seen jobs, per-watch baselines and source health.

Design goal: very few database statements. The database is a hosted Postgres with a monthly
operation allowance (Prisma Postgres Free = 200,000 statements, each BEGIN/COMMIT counts too).
So everything is cached in memory, reads happen once at startup, and writes are single
batched statements (no explicit transactions). A typical hourly run costs 1-10 statements.
"""

from __future__ import annotations

import asyncio
import json
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, TypeVar

from .companies import join_companies, split_companies
from .emails import join_emails, split_stored
from .models import Watch
from .util import utcnow

log = logging.getLogger(__name__)

SEEN_RETENTION = timedelta(days=14)
# The columns /watch edit may change. Also the allow-list for the UPDATE statement's column names.
EDITABLE_WATCH_FIELDS = (
    "role", "yoe_min", "yoe_max", "location", "workplace", "notify_role_id", "emails",
    "companies", "delivery", "notify_user_id",
)
T = TypeVar("T")


class DatabaseError(Exception):
    """The database could not be reached or a statement failed."""


@dataclass(slots=True)
class SourceStatus:
    source: str
    last_ok_at: datetime | None = None
    consecutive_failures: int = 0
    last_error: str | None = None
    last_error_at: datetime | None = None
    notified: bool = False


# ------------------------------------------------------------------------ backends


class Backend(ABC):
    """Persistence. Every method is exactly one SQL statement."""

    ops = 0  # statements sent, for logging and the health endpoint

    @abstractmethod
    async def load_all(self) -> dict[str, list[Any]]:
        """Returns watches (dicts), seen ([channel, source, job_id, seen_at]), baselines, statuses."""

    @abstractmethod
    async def insert_watch(self, fields: dict[str, Any]) -> tuple[int, datetime]: ...

    @abstractmethod
    async def update_watch(self, watch_id: int, fields: dict[str, Any]) -> None:
        """Changes some of EDITABLE_WATCH_FIELDS in one statement."""

    @abstractmethod
    async def delete_watch(self, watch_id: int) -> None: ...

    @abstractmethod
    async def set_watch_enabled(self, watch_id: int, enabled: bool) -> None: ...

    @abstractmethod
    async def insert_seen(self, rows: list[tuple[int, str, str]]) -> None: ...

    @abstractmethod
    async def insert_baselines(self, rows: list[tuple[int, str]]) -> None: ...

    @abstractmethod
    async def upsert_statuses(self, statuses: list[SourceStatus]) -> None: ...

    @abstractmethod
    async def prune_seen(self, older_than: datetime) -> None: ...

    @abstractmethod
    async def set_access_role(self, guild_id: int, role_id: int | None) -> None:
        """Saves (or with None, removes) the role that may use the bot's commands in a server."""

    async def close(self) -> None:  # pragma: no cover - trivial
        return None


class MemoryBackend(Backend):
    """Keeps nothing on disk. Used by tests and when DATABASE_URL is not set."""

    def __init__(self) -> None:
        self.ops = 0
        self._next_id = 1
        self.watches: dict[int, dict[str, Any]] = {}
        self.seen: dict[tuple[int, str, str], datetime] = {}
        self.baselines: set[tuple[int, str]] = set()
        self.statuses: dict[str, SourceStatus] = {}
        self.access: dict[int, int] = {}

    async def load_all(self) -> dict[str, list[Any]]:
        self.ops += 1
        return {
            "watches": list(self.watches.values()),
            "seen": [[c, s, j, ts] for (c, s, j), ts in self.seen.items()],
            "baselines": [[w, s] for w, s in self.baselines],
            "statuses": list(self.statuses.values()),
            "access": [[g, r] for g, r in self.access.items()],
        }

    async def set_access_role(self, guild_id: int, role_id: int | None) -> None:
        self.ops += 1
        if role_id is None:
            self.access.pop(guild_id, None)
        else:
            self.access[guild_id] = role_id

    async def insert_watch(self, fields: dict[str, Any]) -> tuple[int, datetime]:
        self.ops += 1
        watch_id = self._next_id
        self._next_id += 1
        created = utcnow()
        self.watches[watch_id] = {"id": watch_id, "created_at": created, "enabled": True, **fields}
        return watch_id, created

    async def update_watch(self, watch_id: int, fields: dict[str, Any]) -> None:
        self.ops += 1
        if watch_id in self.watches:
            self.watches[watch_id].update({k: v for k, v in fields.items() if k in EDITABLE_WATCH_FIELDS})

    async def delete_watch(self, watch_id: int) -> None:
        self.ops += 1
        self.watches.pop(watch_id, None)
        self.baselines = {b for b in self.baselines if b[0] != watch_id}

    async def set_watch_enabled(self, watch_id: int, enabled: bool) -> None:
        self.ops += 1
        if watch_id in self.watches:
            self.watches[watch_id]["enabled"] = enabled

    async def insert_seen(self, rows: list[tuple[int, str, str]]) -> None:
        self.ops += 1
        now = utcnow()
        for row in rows:
            self.seen.setdefault(row, now)

    async def insert_baselines(self, rows: list[tuple[int, str]]) -> None:
        self.ops += 1
        self.baselines.update(rows)

    async def upsert_statuses(self, statuses: list[SourceStatus]) -> None:
        self.ops += 1
        for status in statuses:
            self.statuses[status.source] = replace(status)

    async def prune_seen(self, older_than: datetime) -> None:
        self.ops += 1
        self.seen = {k: v for k, v in self.seen.items() if v >= older_than}


_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobbot_watches (
    id            BIGSERIAL PRIMARY KEY,
    guild_id      BIGINT NOT NULL,
    channel_id    BIGINT NOT NULL,
    role          TEXT NOT NULL,
    yoe_min       REAL NOT NULL,
    yoe_max       REAL NOT NULL,
    location      TEXT NOT NULL,
    workplace     TEXT NOT NULL,
    notify_role_id BIGINT,
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    created_by    BIGINT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    emails        TEXT NOT NULL DEFAULT '',
    companies     TEXT NOT NULL DEFAULT '',
    delivery      TEXT NOT NULL DEFAULT 'discord',
    notify_user_id BIGINT
);
CREATE INDEX IF NOT EXISTS jobbot_watches_channel_idx ON jobbot_watches (channel_id);
CREATE TABLE IF NOT EXISTS jobbot_seen (
    channel_id BIGINT NOT NULL,
    source     TEXT NOT NULL,
    job_id     TEXT NOT NULL,
    seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (channel_id, source, job_id)
);
CREATE INDEX IF NOT EXISTS jobbot_seen_seen_at_idx ON jobbot_seen (seen_at);
CREATE TABLE IF NOT EXISTS jobbot_baselines (
    watch_id BIGINT NOT NULL REFERENCES jobbot_watches (id) ON DELETE CASCADE,
    source   TEXT NOT NULL,
    PRIMARY KEY (watch_id, source)
);
CREATE TABLE IF NOT EXISTS jobbot_source_status (
    source               TEXT PRIMARY KEY,
    last_ok_at           TIMESTAMPTZ,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error           TEXT,
    last_error_at        TIMESTAMPTZ,
    notified             BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE TABLE IF NOT EXISTS jobbot_guild_settings (
    guild_id       BIGINT PRIMARY KEY,
    access_role_id BIGINT
);
"""

# Tables created by an older version lack newer columns; the schema above runs only once.
_MIGRATE = (
    "ALTER TABLE jobbot_watches"
    " ADD COLUMN IF NOT EXISTS emails TEXT NOT NULL DEFAULT '',"
    " ADD COLUMN IF NOT EXISTS companies TEXT NOT NULL DEFAULT '',"
    " ADD COLUMN IF NOT EXISTS delivery TEXT NOT NULL DEFAULT 'discord',"
    " ADD COLUMN IF NOT EXISTS notify_user_id BIGINT"
    "; CREATE TABLE IF NOT EXISTS jobbot_guild_settings"
    " (guild_id BIGINT PRIMARY KEY, access_role_id BIGINT)"
)

_LOAD_ALL = f"""
SELECT
  (SELECT COALESCE(json_agg(w), '[]'::json) FROM jobbot_watches w) AS watches,
  (SELECT COALESCE(json_agg(json_build_array(s.channel_id, s.source, s.job_id, s.seen_at)), '[]'::json)
     FROM jobbot_seen s WHERE s.seen_at > now() - interval '{SEEN_RETENTION.days} days') AS seen,
  (SELECT COALESCE(json_agg(json_build_array(b.watch_id, b.source)), '[]'::json)
     FROM jobbot_baselines b) AS baselines,
  (SELECT COALESCE(json_agg(t), '[]'::json) FROM jobbot_source_status t) AS statuses,
  (SELECT COALESCE(json_agg(json_build_array(g.guild_id, g.access_role_id)), '[]'::json)
     FROM jobbot_guild_settings g WHERE g.access_role_id IS NOT NULL) AS access
"""


class PostgresBackend(Backend):
    """asyncpg against any Postgres, tuned for a metered hosted database."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.ops = 0
        self._pool: Any = None

    async def connect(self) -> None:
        import asyncpg  # imported lazily so tests and memory mode do not need a database

        kwargs: dict[str, Any] = {
            "min_size": 1,
            "max_size": 2,
            # The server drops idle connections after 60 minutes; recycle well before that.
            "max_inactive_connection_lifetime": 1800,
            "command_timeout": 30,
            "timeout": 20,
        }
        # A transaction-mode pooler (host "pooled.db.prisma.io") cannot keep prepared statements.
        if "pooled." in self.dsn:
            kwargs["statement_cache_size"] = 0
        try:
            self._pool = await asyncpg.create_pool(self.dsn, **kwargs)
            # One cheap statement tells us whether the tables exist; the schema runs only once.
            exists = await self._pool.fetchval("SELECT to_regclass('public.jobbot_watches') IS NOT NULL")
            self.ops += 1
            if not exists:
                log.info("creating database tables")
                await self._pool.execute(_SCHEMA)
            else:
                await self._pool.execute(_MIGRATE)
            self.ops += 1
        except Exception as exc:  # noqa: BLE001 - surface any connection/setup problem clearly
            raise DatabaseError(f"cannot connect to the database: {exc}") from exc

    async def _run(self, op: Callable[[Any], Awaitable[T]]) -> T:
        import asyncpg

        last: Exception | None = None
        for attempt in range(2):
            try:
                self.ops += 1
                return await op(self._pool)
            except (
                asyncpg.PostgresConnectionError,
                asyncpg.InterfaceError,
                ConnectionError,
                OSError,
                asyncio.TimeoutError,
            ) as exc:
                last = exc
                log.warning("database call failed (attempt %d): %s", attempt + 1, exc)
                await asyncio.sleep(1.0)
            except asyncpg.PostgresError as exc:
                raise DatabaseError(str(exc)) from exc
        raise DatabaseError(f"database unavailable: {last}")

    async def load_all(self) -> dict[str, list[Any]]:
        row = await self._run(lambda p: p.fetchrow(_LOAD_ALL))
        out: dict[str, list[Any]] = {}
        for key in ("watches", "seen", "baselines", "statuses", "access"):
            value = row[key]
            out[key] = json.loads(value) if isinstance(value, str) else (value or [])
        for status in out["statuses"]:
            for field in ("last_ok_at", "last_error_at"):
                status[field] = _parse_ts(status.get(field))
        for item in out["seen"]:
            item[3] = _parse_ts(item[3])
        for watch in out["watches"]:
            watch["created_at"] = _parse_ts(watch.get("created_at"))
        out["statuses"] = [SourceStatus(**s) for s in out["statuses"]]
        return out

    async def insert_watch(self, fields: dict[str, Any]) -> tuple[int, datetime]:
        row = await self._run(
            lambda p: p.fetchrow(
                "INSERT INTO jobbot_watches (guild_id, channel_id, role, yoe_min, yoe_max, location,"
                " workplace, notify_role_id, created_by, emails, companies, delivery, notify_user_id)"
                " VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)"
                " RETURNING id, created_at",
                fields["guild_id"], fields["channel_id"], fields["role"], fields["yoe_min"],
                fields["yoe_max"], fields["location"], fields["workplace"],
                fields.get("notify_role_id"), fields.get("created_by"), fields.get("emails", ""),
                fields.get("companies", ""), fields.get("delivery", "discord"),
                fields.get("notify_user_id"),
            )
        )
        return int(row["id"]), row["created_at"]

    async def update_watch(self, watch_id: int, fields: dict[str, Any]) -> None:
        columns = [name for name in EDITABLE_WATCH_FIELDS if name in fields]
        if not columns:
            return
        # Column names come from the fixed allow-list above; values are bound parameters.
        assignments = ", ".join(f"{name} = ${index}" for index, name in enumerate(columns, start=2))
        values = [fields[name] for name in columns]
        await self._run(
            lambda p: p.execute(f"UPDATE jobbot_watches SET {assignments} WHERE id = $1", watch_id, *values)
        )

    async def delete_watch(self, watch_id: int) -> None:
        await self._run(lambda p: p.execute("DELETE FROM jobbot_watches WHERE id = $1", watch_id))

    async def set_watch_enabled(self, watch_id: int, enabled: bool) -> None:
        await self._run(
            lambda p: p.execute("UPDATE jobbot_watches SET enabled = $2 WHERE id = $1", watch_id, enabled)
        )

    async def insert_seen(self, rows: list[tuple[int, str, str]]) -> None:
        if not rows:
            return
        channels = [r[0] for r in rows]
        sources = [r[1] for r in rows]
        job_ids = [r[2] for r in rows]
        await self._run(
            lambda p: p.execute(
                "INSERT INTO jobbot_seen (channel_id, source, job_id)"
                " SELECT * FROM unnest($1::bigint[], $2::text[], $3::text[]) ON CONFLICT DO NOTHING",
                channels, sources, job_ids,
            )
        )

    async def insert_baselines(self, rows: list[tuple[int, str]]) -> None:
        if not rows:
            return
        await self._run(
            lambda p: p.execute(
                "INSERT INTO jobbot_baselines (watch_id, source)"
                " SELECT * FROM unnest($1::bigint[], $2::text[]) ON CONFLICT DO NOTHING",
                [r[0] for r in rows], [r[1] for r in rows],
            )
        )

    async def upsert_statuses(self, statuses: list[SourceStatus]) -> None:
        if not statuses:
            return
        await self._run(
            lambda p: p.execute(
                "INSERT INTO jobbot_source_status"
                " (source, last_ok_at, consecutive_failures, last_error, last_error_at, notified)"
                " SELECT * FROM unnest($1::text[], $2::timestamptz[], $3::int[], $4::text[],"
                " $5::timestamptz[], $6::bool[])"
                " ON CONFLICT (source) DO UPDATE SET last_ok_at = EXCLUDED.last_ok_at,"
                " consecutive_failures = EXCLUDED.consecutive_failures, last_error = EXCLUDED.last_error,"
                " last_error_at = EXCLUDED.last_error_at, notified = EXCLUDED.notified",
                [s.source for s in statuses],
                [s.last_ok_at for s in statuses],
                [s.consecutive_failures for s in statuses],
                [s.last_error for s in statuses],
                [s.last_error_at for s in statuses],
                [s.notified for s in statuses],
            )
        )

    async def prune_seen(self, older_than: datetime) -> None:
        await self._run(lambda p: p.execute("DELETE FROM jobbot_seen WHERE seen_at < $1", older_than))

    async def set_access_role(self, guild_id: int, role_id: int | None) -> None:
        if role_id is None:
            await self._run(
                lambda p: p.execute("DELETE FROM jobbot_guild_settings WHERE guild_id = $1", guild_id)
            )
            return
        await self._run(
            lambda p: p.execute(
                "INSERT INTO jobbot_guild_settings (guild_id, access_role_id) VALUES ($1, $2)"
                " ON CONFLICT (guild_id) DO UPDATE SET access_role_id = EXCLUDED.access_role_id",
                guild_id, role_id,
            )
        )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()


def _parse_ts(value: Any) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    text = str(value).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- store


class Store:
    """In-memory view of the state, written through to the backend."""

    def __init__(self, backend: Backend) -> None:
        self.backend = backend
        self._watches: dict[int, Watch] = {}
        self._seen: dict[tuple[int, str], datetime] = {}  # (channel_id, "source:job_id") -> when
        self._baselines: set[tuple[int, str]] = set()
        self._status: dict[str, SourceStatus] = {}
        self._access_roles: dict[int, int] = {}  # guild_id -> role allowed to use the bot's commands
        self._last_prune = utcnow()

    @property
    def ops(self) -> int:
        return self.backend.ops

    async def start(self) -> None:
        data = await self.backend.load_all()
        for raw in data["watches"]:
            watch = self._watch_from_row(raw)
            self._watches[watch.id] = watch
        for channel_id, source, job_id, seen_at in data["seen"]:
            self._seen[(int(channel_id), f"{source}:{job_id}")] = seen_at or utcnow()
        self._baselines = {(int(w), s) for w, s in data["baselines"]}
        self._status = {s.source: s for s in data["statuses"]}
        self._access_roles = {int(g): int(r) for g, r in data.get("access", []) if r}
        log.info(
            "loaded %d watches, %d seen jobs, %d baselines",
            len(self._watches), len(self._seen), len(self._baselines),
        )

    @staticmethod
    def _watch_from_row(raw: dict[str, Any]) -> Watch:
        return Watch(
            id=int(raw["id"]),
            guild_id=int(raw["guild_id"]),
            channel_id=int(raw["channel_id"]),
            role=raw["role"],
            yoe_min=float(raw["yoe_min"]),
            yoe_max=float(raw["yoe_max"]),
            location=raw["location"],
            workplace=raw["workplace"],
            notify_role_id=int(raw["notify_role_id"]) if raw.get("notify_role_id") else None,
            enabled=bool(raw.get("enabled", True)),
            created_by=int(raw["created_by"]) if raw.get("created_by") else None,
            created_at=_parse_ts(raw.get("created_at")),
            emails=split_stored(raw.get("emails")),
            companies=split_companies(raw.get("companies")),
            delivery=raw.get("delivery") or "discord",
            notify_user_id=int(raw["notify_user_id"]) if raw.get("notify_user_id") else None,
        )

    async def close(self) -> None:
        await self.backend.close()

    # ---- bot access role (reads never touch the database)

    def access_role_id(self, guild_id: int | None) -> int | None:
        return self._access_roles.get(guild_id) if guild_id else None

    async def set_access_role(self, guild_id: int, role_id: int | None) -> None:
        """Saves the role first, so a database error leaves memory unchanged."""
        await self.backend.set_access_role(guild_id, role_id)
        if role_id is None:
            self._access_roles.pop(guild_id, None)
        else:
            self._access_roles[guild_id] = role_id

    # ---- watches (reads never touch the database)

    def all_watches(self) -> list[Watch]:
        return sorted(self._watches.values(), key=lambda w: w.id)

    def enabled_watches(self) -> list[Watch]:
        return [w for w in self.all_watches() if w.enabled]

    def watches_for_channel(self, channel_id: int) -> list[Watch]:
        """Channel watches only. Company watches are listed by company_watches()."""
        return [w for w in self.all_watches() if w.channel_id == channel_id and not w.is_company_watch]

    def company_watches(self, guild_id: int) -> list[Watch]:
        return [w for w in self.all_watches() if w.guild_id == guild_id and w.is_company_watch]

    def watch_count(self, *, guild_id: int | None = None, channel_id: int | None = None) -> int:
        return sum(
            1
            for w in self._watches.values()
            if not w.is_company_watch
            and (guild_id is None or w.guild_id == guild_id)
            and (channel_id is None or w.channel_id == channel_id)
        )

    def company_count(self, guild_id: int) -> int:
        return sum(1 for w in self._watches.values() if w.is_company_watch and w.guild_id == guild_id)

    def get_watch(self, watch_id: int) -> Watch | None:
        return self._watches.get(watch_id)

    async def add_watch(
        self,
        *,
        guild_id: int,
        channel_id: int,
        role: str,
        yoe_min: float,
        yoe_max: float,
        location: str,
        workplace: str,
        notify_role_id: int | None,
        created_by: int | None,
        emails: list[str] | None = None,
        companies: list[str] | None = None,
        delivery: str = "discord",
        notify_user_id: int | None = None,
    ) -> Watch:
        emails = list(emails or [])
        companies = list(companies or [])
        fields = {
            "guild_id": guild_id, "channel_id": channel_id, "role": role, "yoe_min": yoe_min,
            "yoe_max": yoe_max, "location": location, "workplace": workplace,
            "notify_role_id": notify_role_id, "created_by": created_by,
            "emails": join_emails(emails),
            "companies": join_companies(companies),
            "delivery": delivery,
            "notify_user_id": notify_user_id,
        }
        watch_id, created_at = await self.backend.insert_watch(fields)
        fields["emails"] = emails
        fields["companies"] = companies
        watch = Watch(id=watch_id, created_at=created_at, enabled=True, **fields)
        self._watches[watch_id] = watch
        return watch

    async def update_watch(self, watch_id: int, **changes: Any) -> Watch | None:
        """Edits a watch. Only the given fields change (None is a real value for `notify_role_id`).

        The search query is rebuilt; seen jobs and baselines stay, so an edit never causes reposts.
        Memory is changed only after the database accepted the change."""
        watch = self._watches.get(watch_id)
        if watch is None:
            return None
        unknown = set(changes) - set(EDITABLE_WATCH_FIELDS)
        if unknown:
            raise ValueError(f"cannot edit {sorted(unknown)}")
        if "emails" in changes:
            changes["emails"] = list(changes["emails"] or [])
        if "companies" in changes:
            changes["companies"] = list(changes["companies"] or [])
        changes = {k: v for k, v in changes.items() if getattr(watch, k) != v}
        if not changes:
            return watch
        stored = dict(changes)
        if "emails" in stored:
            stored["emails"] = join_emails(stored["emails"])
        if "companies" in stored:
            stored["companies"] = join_companies(stored["companies"])
        await self.backend.update_watch(watch_id, stored)
        for name, value in changes.items():
            setattr(watch, name, value)
        watch.rebuild_query()
        return watch

    async def remove_watch(self, watch_id: int) -> bool:
        if watch_id not in self._watches:
            return False
        await self.backend.delete_watch(watch_id)
        del self._watches[watch_id]
        self._baselines = {b for b in self._baselines if b[0] != watch_id}
        return True

    async def set_enabled(self, watch_id: int, enabled: bool) -> bool:
        watch = self._watches.get(watch_id)
        if watch is None:
            return False
        if watch.enabled != enabled:
            await self.backend.set_watch_enabled(watch_id, enabled)
            watch.enabled = enabled
        return True

    # ---- seen jobs

    def is_seen(self, channel_id: int, uid: str) -> bool:
        return (channel_id, uid) in self._seen

    async def mark_seen(self, channel_id: int, uids: Iterable[str]) -> None:
        """Remember jobs. Memory is updated first so a database hiccup cannot cause a repost."""
        now = utcnow()
        fresh = [u for u in dict.fromkeys(uids) if (channel_id, u) not in self._seen]
        if not fresh:
            return
        for uid in fresh:
            self._seen[(channel_id, uid)] = now
        rows = []
        for uid in fresh:
            source, _, job_id = uid.partition(":")
            rows.append((channel_id, source, job_id))
        try:
            await self.backend.insert_seen(rows)
        except DatabaseError as exc:
            log.error("could not save %d seen jobs: %s", len(rows), exc)

    # ---- baselines

    def has_baseline(self, watch_id: int, source: str) -> bool:
        return (watch_id, source) in self._baselines

    async def add_baselines(self, rows: list[tuple[int, str]]) -> None:
        fresh = [r for r in rows if r not in self._baselines]
        if not fresh:
            return
        self._baselines.update(fresh)
        try:
            await self.backend.insert_baselines(fresh)
        except DatabaseError as exc:
            log.error("could not save baselines: %s", exc)

    # ---- source health

    def status(self, source: str) -> SourceStatus:
        return self._status.setdefault(source, SourceStatus(source=source))

    async def save_statuses(self, sources: Iterable[str]) -> None:
        statuses = [self.status(s) for s in sources]
        try:
            await self.backend.upsert_statuses(statuses)
        except DatabaseError as exc:
            log.error("could not save source status: %s", exc)

    # ---- housekeeping

    async def prune_if_due(self) -> None:
        now = utcnow()
        if now - self._last_prune < timedelta(days=1):
            return
        self._last_prune = now
        cutoff = now - SEEN_RETENTION
        self._seen = {k: v for k, v in self._seen.items() if v >= cutoff}
        try:
            await self.backend.prune_seen(cutoff)
        except DatabaseError as exc:
            log.error("could not prune old jobs: %s", exc)


async def open_store(database_url: str | None) -> Store:
    if database_url:
        backend = PostgresBackend(database_url)
        await backend.connect()
    else:
        log.warning("DATABASE_URL is not set: data is kept in memory and lost on restart")
        backend = MemoryBackend()
    store = Store(backend)
    await store.start()
    return store
