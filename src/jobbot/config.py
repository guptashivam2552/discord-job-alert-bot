from __future__ import annotations

import os
from dataclasses import dataclass, field

DEFAULT_SOURCES = (
    "linkedin,instahyre,remoteok,himalayas,jobicy,weworkremotely,"
    "ashby,greenhouse,lever,smartrecruiters,workday"
)


def _load_dotenv(path: str = ".env") -> None:
    """Minimal .env reader so local runs work without extra dependencies.
    Real environment variables always win."""
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        raise SystemExit(f"{name} must be a whole number, got {raw!r}") from None


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        raise SystemExit(f"{name} must be a number, got {raw!r}") from None


@dataclass(frozen=True)
class Settings:
    discord_token: str
    database_url: str | None = None
    sync_commands: bool = False
    dev_guild_id: int | None = None
    companies_file: str = "companies.json"
    poll_interval_minutes: int = 60
    http_min_delay: float = 2.0
    enabled_sources: list[str] = field(default_factory=list)
    port: int = 8080
    log_level: str = "INFO"
    brevo_api_key: str | None = None
    brevo_sender_email: str | None = None
    brevo_sender_name: str = "Job Alerts"

    @property
    def email_enabled(self) -> bool:
        return bool(self.brevo_api_key and self.brevo_sender_email)

    @classmethod
    def from_env(cls) -> "Settings":
        _load_dotenv()
        token = os.environ.get("DISCORD_TOKEN", "").strip()
        if not token:
            raise SystemExit("DISCORD_TOKEN is missing. Copy .env.example to .env and fill it in.")
        guild = os.environ.get("DEV_GUILD_ID", "").strip()
        sources = os.environ.get("ENABLED_SOURCES", DEFAULT_SOURCES)
        return cls(
            discord_token=token,
            database_url=os.environ.get("DATABASE_URL", "").strip() or None,
            sync_commands=os.environ.get("SYNC_COMMANDS", "0").strip() in {"1", "true", "yes"},
            dev_guild_id=int(guild) if guild.isdigit() else None,
            companies_file=os.environ.get("COMPANIES_FILE", "companies.json").strip(),
            poll_interval_minutes=max(15, _int("POLL_INTERVAL_MINUTES", 60)),
            http_min_delay=max(0.5, _float("HTTP_MIN_DELAY_SECONDS", 2.0)),
            enabled_sources=[s.strip().lower() for s in sources.split(",") if s.strip()],
            port=_int("PORT", 8080),
            log_level=os.environ.get("LOG_LEVEL", "INFO").strip().upper(),
            brevo_api_key=os.environ.get("BREVO_API_KEY", "").strip() or None,
            brevo_sender_email=os.environ.get("BREVO_SENDER_EMAIL", "").strip() or None,
            brevo_sender_name=os.environ.get("BREVO_SENDER_NAME", "").strip() or "Job Alerts",
        )
