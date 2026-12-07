"""Company names for company watches: parsing, storage format and matching against job listings."""

from __future__ import annotations

import re

MAX_COMPANIES_PER_WATCH = 8  # matches the LinkedIn request cap per fetch
MIN_NAME_LENGTH = 2
MAX_NAME_LENGTH = 80
_SPLIT_RE = re.compile(r"[,;\n]+")
_PUNCT_RE = re.compile(r"[^a-z0-9 ]+")
# Legal suffixes are dropped at the end of a name only, so "Acme Labs" stays "acme labs".
_SUFFIXES = {
    "inc", "incorporated", "ltd", "limited", "llc", "llp", "pvt", "private", "corp", "corporation",
    "co", "gmbh", "pte", "plc",
}


def normalize_company(name: str | None) -> str:
    """'Google India Pvt. Ltd.' -> 'google india'. '&' becomes 'and'."""
    text = (name or "").casefold().replace("&", " and ")
    words = _PUNCT_RE.sub(" ", text).split()
    while words and words[-1] in _SUFFIXES:
        words.pop()
    return " ".join(words)


def company_matches(job_company: str | None, watched: str | None) -> bool:
    """True when the job's company is the watched one, or a subsidiary named after it.

    Whole words only: 'Meta' matches 'Meta' and 'Meta Platforms', but not 'Metadata'."""
    wanted = normalize_company(watched)
    if not wanted:
        return False
    found = normalize_company(job_company)
    return found == wanted or found.startswith(wanted + " ")


def job_in_companies(job_company: str | None, companies: tuple[str, ...] | list[str]) -> bool:
    return any(company_matches(job_company, name) for name in companies)


def parse_companies(text: str | None) -> tuple[list[str], list[str]]:
    """'Google, Stripe; Google' -> (['Google', 'Stripe'], []). Returns (valid, rejected).

    Duplicates (ignoring case) are dropped. Names outside the length limits are rejected, and so
    is anything past MAX_COMPANIES_PER_WATCH."""
    valid: list[str] = []
    rejected: list[str] = []
    seen: set[str] = set()
    for part in _SPLIT_RE.split(text or ""):
        name = " ".join(part.split())
        if not name:
            continue
        key = normalize_company(name)
        if key in seen:
            continue
        if not (MIN_NAME_LENGTH <= len(name) <= MAX_NAME_LENGTH) or not key or "|" in name:
            rejected.append(name)
            continue
        if len(valid) >= MAX_COMPANIES_PER_WATCH:
            rejected.append(name)
            continue
        seen.add(key)
        valid.append(name)
    return valid, rejected


def join_companies(names: list[str]) -> str:
    """Storage format. '|' cannot appear in a company name, so it is safe as a separator."""
    return "|".join(names)


def split_companies(value: str | None) -> list[str]:
    return [name for name in (value or "").split("|") if name]
