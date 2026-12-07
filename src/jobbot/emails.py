"""Parsing of the comma separated e-mail addresses a watch can notify."""

from __future__ import annotations

import re

MAX_EMAILS_PER_WATCH = 10
CLEAR_WORDS = frozenset({"none", "clear", "remove", "off", "-"})

# Deliberately simple: one @, a dotted domain, no spaces. Brevo rejects anything it dislikes anyway.
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)+$")
_SPLIT_RE = re.compile(r"[,;\n]+")


def is_valid_email(value: str) -> bool:
    return len(value) <= 254 and bool(_EMAIL_RE.match(value))


def parse_emails(text: str | None) -> tuple[list[str], list[str]]:
    """'a@x.com, B@y.org' -> (['a@x.com', 'b@y.org'], []). Returns (valid, invalid).

    Addresses are lower-cased and de-duplicated, keeping the order they were typed in.
    More than MAX_EMAILS_PER_WATCH valid addresses are reported as invalid ("too many")."""
    valid: list[str] = []
    invalid: list[str] = []
    for part in _SPLIT_RE.split(text or ""):
        address = part.strip().strip("<>").lower()
        if not address or address in valid:
            continue
        if not is_valid_email(address):
            invalid.append(part.strip())
            continue
        if len(valid) >= MAX_EMAILS_PER_WATCH:
            invalid.append(part.strip())
            continue
        valid.append(address)
    return valid, invalid


def is_clear_request(text: str | None) -> bool:
    return (text or "").strip().lower() in CLEAR_WORDS


def join_emails(emails: list[str]) -> str:
    return ",".join(emails)


def split_stored(value: str | None) -> list[str]:
    """Reads the comma separated database column back into a list."""
    return [e for e in (value or "").split(",") if e]


def mask(address: str) -> str:
    """'jane.doe@example.com' -> 'j***@example.com' for logs."""
    local, _, domain = address.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"
