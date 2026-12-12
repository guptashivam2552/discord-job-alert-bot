"""Matching rules shared by every source: role, experience, location and recency."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from functools import lru_cache

from .models import (
    ALL_MODES,
    HYBRID,
    MAX_LOCATIONS,
    MAX_ROLES,
    ONSITE,
    REMOTE,
    Job,
    SearchQuery,
)

# --------------------------------------------------------------------------- roles

_STOPWORDS = {"a", "an", "the", "and", "or", "of", "in", "for", "at", "to", "with"}
_TOKEN_RE = re.compile(r"\.net|[a-z0-9][a-z0-9+#.]*")

_EXPANSIONS = {
    "developer": ["engineer"],
    "dev": ["engineer"],
    "programmer": ["engineer"],
    "engineering": ["engineer"],
    "engineers": ["engineer"],
    "developers": ["engineer"],
    "sde": ["software", "engineer"],
    "swe": ["software", "engineer"],
    "fullstack": ["full", "stack"],
    "frontend": ["front", "end"],
    "backend": ["back", "end"],
    "sr": ["senior"],
    "jr": ["junior"],
    "nodejs": ["node"],
    "node.js": ["node"],
    "golang": ["go"],
    "ml": ["machine", "learning"],
}

# Words that make a plain "software engineer" watch also accept e.g. "Backend Engineer".
_SOFTWARE_QUALIFIERS = {
    "software", "back", "front", "stack", "mobile", "ios", "android", "web", "platform",
    "application", "python", "java", "go", "node", "react", "angular", "vue", "kotlin",
    "rust", "ruby", "php", "typescript", "javascript", ".net", "c++", "c#", "scala", "cloud",
}

# A title containing one of these is a different kind of job unless the watch asked for it.
_NOT_REQUESTED = {
    "manager", "director", "head", "vp", "president", "intern", "internship", "recruiter", "sales",
    "support",
}


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall((text or "").lower()):
        word = raw.rstrip(".")
        if not word or word in _STOPWORDS:
            continue
        tokens.extend(_EXPANSIONS.get(word, [word]))
    return tokens


def split_roles(text: str) -> tuple[str, ...]:
    parts = re.split(r"\s*(?:,|;|\||\n|\bor\b)\s*", text or "", flags=re.IGNORECASE)
    roles: list[str] = []
    for part in parts:
        part = part.strip()
        if part and part.lower() not in {r.lower() for r in roles}:
            roles.append(part)
    return tuple(roles[:MAX_ROLES])


def role_matches(role: str, title: str) -> bool:
    role_tokens = tokenize(role)
    if not role_tokens:
        return False
    title_tokens = set(tokenize(title))
    if not title_tokens:
        return False
    if any(t in _NOT_REQUESTED and t not in role_tokens for t in title_tokens):
        return False
    if all(t in title_tokens for t in role_tokens):
        return True
    if set(role_tokens) <= {"software", "engineer"} and "engineer" in title_tokens:
        return bool(title_tokens & _SOFTWARE_QUALIFIERS)
    return False


# ----------------------------------------------------------------------- experience

# years / yrs / yoe / workex — listing text only, not title seniority words.
_YRS = r"(?:years?|yrs?|yoe|workex)\b"
_EXP_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(rf"(\d{{1,2}})\s*(?:-|–|—|to)\s*(\d{{1,2}})\s*\+?\s*{_YRS}"), "range"),
    (re.compile(rf"experience\s+of\s+(\d{{1,2}})\s*(?:-|–|—|to)\s*(\d{{1,2}})\s*{_YRS}"), "range"),
    (re.compile(rf"(\d{{1,2}})\s*\+\s*{_YRS}"), "open"),
    (re.compile(rf"experience\s+of\s+(\d{{1,2}})\s*\+?\s*{_YRS}"), "open"),
    (
        re.compile(
            rf"(?:minimum|min\.?|at least|atleast|over|more than|requires?|required|requiring)"
            rf"\s*(?:a\s+)?(?:minimum\s+of\s+|of\s+)?(\d{{1,2}})\s*\+?\s*{_YRS}"
        ),
        "open",
    ),
    (re.compile(rf"(\d{{1,2}})\s*\+?\s*{_YRS}\s*(?:is\s+)?required"), "open"),
    (
        re.compile(
            rf"(\d{{1,2}})\s*{_YRS}(?:['’]s?)?\s*(?:of\s+)?(?:[a-z\-]+\s+){{0,3}}?"
            rf"(?:experience|exp\.?\b)"
        ),
        "open",
    ),
]


def parse_experience(text: str | None) -> tuple[float, float | None] | None:
    """First 'N years' style requirement in the text: (min, max). max None = open ended."""
    if not text:
        return None
    lowered = text.lower()
    best: tuple[int, float, float | None] | None = None
    for pattern, kind in _EXP_PATTERNS:
        match = pattern.search(lowered)
        if not match:
            continue
        if kind == "range":
            low, high = float(match.group(1)), float(match.group(2))
            if high < low or high > 40:
                continue
            found = (match.start(), low, high)
        else:
            low = float(match.group(1))
            if low > 40:
                continue
            found = (match.start(), low, None)
        if best is None or found[0] < best[0]:
            best = found
    return (best[1], best[2]) if best else None


_LEVEL_RE = re.compile(r"\b(?:engineer|developer|sde|swe|dev)\s*[-,]?\s*(iv|iii|ii|i|[1-4])\b")
_LEVEL_RANGES = {
    "1": (0.0, 3.0), "i": (0.0, 3.0),
    "2": (2.0, 6.0), "ii": (2.0, 6.0),
    "3": (4.0, 9.0), "iii": (4.0, 9.0),
    "4": (7.0, 15.0), "iv": (7.0, 15.0),
}
# Checked in order, first hit wins.
_SENIORITY_WORDS: list[tuple[re.Pattern[str], tuple[float, float | None]]] = [
    (re.compile(r"\b(?:director|vp|vice president|head of|chief)\b"), (10.0, None)),
    (re.compile(r"\bprincipal\b"), (9.0, None)),
    (re.compile(r"\bstaff\b"), (7.0, None)),
    (re.compile(r"\b(?:architect)\b"), (8.0, None)),
    (re.compile(r"\bmanager\b"), (5.0, None)),
    (re.compile(r"\b(?:lead|tech lead)\b"), (5.0, None)),
    (re.compile(r"\b(?:senior|sr)\b"), (4.0, None)),
    (re.compile(r"\b(?:intern|internship|trainee)\b"), (0.0, 0.0)),
    (re.compile(r"\b(?:fresher|graduate|entry[- ]level|junior|jr|associate)\b"), (0.0, 2.0)),
]


def infer_experience_from_title(title: str) -> tuple[float, float | None] | None:
    lowered = (title or "").lower()
    level = _LEVEL_RE.search(lowered)
    if level:
        return _LEVEL_RANGES[level.group(1)]
    for pattern, span in _SENIORITY_WORDS:
        if pattern.search(lowered):
            return span
    return None


def experience_overlaps(
    job_min: float | None, job_max: float | None, want_min: float, want_max: float
) -> bool:
    if job_min is None:
        return True
    if job_min > want_max:
        return False
    return job_max is None or job_max >= want_min


# -------------------------------------------------------------------------- location

INDIA_CITIES = [
    "bangalore", "bengaluru", "mumbai", "navi mumbai", "thane", "pune", "hyderabad", "secunderabad",
    "chennai", "kolkata", "delhi", "new delhi", "gurgaon", "gurugram", "noida", "ghaziabad",
    "faridabad", "ahmedabad", "jaipur", "kochi", "cochin", "trivandrum", "thiruvananthapuram",
    "coimbatore", "chandigarh", "mohali", "indore", "nagpur", "lucknow", "bhubaneswar", "mysore",
    "mysuru", "vadodara", "surat", "visakhapatnam", "vizag", "ncr",
]
INDIA_STATES = [
    "karnataka", "maharashtra", "telangana", "tamil nadu", "haryana", "uttar pradesh", "kerala",
    "gujarat", "west bengal", "rajasthan", "punjab", "odisha", "madhya pradesh",
]
INDIA_ALIASES = frozenset(["india", "bharat", *INDIA_CITIES, *INDIA_STATES])

_CITY_GROUPS = [
    {"bangalore", "bengaluru", "blr"},
    {"gurgaon", "gurugram"},
    {"mumbai", "bombay", "navi mumbai", "thane"},
    {"chennai", "madras"},
    {"kolkata", "calcutta"},
    {"hyderabad", "secunderabad"},
    {"kochi", "cochin"},
    {"mysore", "mysuru"},
    {"delhi", "new delhi", "ncr", "delhi ncr"},
    {"trivandrum", "thiruvananthapuram"},
    {"visakhapatnam", "vizag"},
]
_NCR_EXTRA = {"noida", "gurgaon", "gurugram", "ghaziabad", "faridabad"}
_REMOTE_WORDS = {"remote", "wfh", "work from home", "anywhere", "worldwide", "work-from-home"}
_LOCATION_SPLIT = re.compile(r"\s*(?:,|/|;|\||\+|&|\bor\b|\band\b)\s*", re.IGNORECASE)


def expand_location(token: str) -> frozenset[str]:
    low = token.strip().lower()
    if not low:
        return frozenset()
    if low in {"india", "bharat", "in india", "all india", "pan india"}:
        return INDIA_ALIASES
    for group in _CITY_GROUPS:
        if low in group:
            aliases = set(group)
            if "ncr" in group:
                aliases |= _NCR_EXTRA
            return frozenset(aliases)
    return frozenset({low})


def is_india(locations: tuple[str, ...]) -> bool:
    return any(expand_location(loc) & INDIA_ALIASES for loc in locations)


def parse_locations(text: str) -> tuple[list[str], bool]:
    """'India or remote' -> (['India'], True). 'remote' -> ([], True)."""
    places: list[str] = []
    remote = False
    for part in _LOCATION_SPLIT.split(text or ""):
        part = part.strip()
        if not part:
            continue
        if part.lower() in _REMOTE_WORDS:
            remote = True
            continue
        if part.lower() not in {p.lower() for p in places}:
            places.append(part)
    return places[:MAX_LOCATIONS], remote


def build_query(
    role: str,
    yoe_min: float,
    yoe_max: float,
    location: str,
    workplace: str,
    companies: tuple[str, ...] = (),
) -> SearchQuery:
    places, remote_word = parse_locations(location)
    modes = set(parse_workplaces(workplace))
    if remote_word:
        modes.add(REMOTE)  # "India or remote" always includes remote jobs
        if not places:
            modes = {REMOTE}  # "remote" on its own
    low, high = sorted((max(0.0, float(yoe_min)), max(0.0, float(yoe_max))))
    return SearchQuery(
        roles=split_roles(role),
        yoe_min=low,
        yoe_max=high,
        locations=tuple(places) if places else ("India",),
        workplaces=tuple(m for m in ALL_MODES if m in modes),
        companies=tuple(companies),
    )


_MODE_RE = re.compile(r"on-?site|hybrid|remote")


def parse_workplaces(text: str | None) -> tuple[str, ...]:
    """'hybrid+remote' -> ('hybrid', 'remote'). Empty, 'any' or the old 'both' -> all three."""
    found = {ONSITE if m.startswith("on") else m for m in _MODE_RE.findall((text or "").lower())}
    if not found:
        return ALL_MODES
    return tuple(m for m in ALL_MODES if m in found)


@lru_cache(maxsize=256)
def _alias_regex(locations: tuple[str, ...]) -> re.Pattern[str]:
    aliases: set[str] = set()
    for location in locations:
        aliases |= expand_location(location)
    if not aliases:
        return re.compile(r"(?!x)x")
    body = "|".join(re.escape(a) for a in sorted(aliases, key=len, reverse=True))
    return re.compile(rf"(?<![a-z]){body}(?![a-z])")


_REMOTE_TOKEN_RE = re.compile(r"\b(remote|remotely|work from home|wfh|work-from-home)\b")
_WORKPLACE_NOISE_RE = re.compile(
    r"\b(remote|remotely|hybrid|on-?site|office|work from home|wfh|work-from-home|only|based|first|"
    r"within|in|or|and|the|of|from)\b|[^a-z0-9+]+"
)
_WORLDWIDE_RE = re.compile(
    r"(worldwide|anywhere|global|globally|world|apac|asia|international|any location|any country|all countries)"
)


def looks_remote(job: Job) -> bool:
    if job.remote is not None:
        return job.remote
    return bool(_REMOTE_TOKEN_RE.search(f"{job.title} {job.location}".lower()))


def _remote_region_ok(location_text: str, locations: tuple[str, ...]) -> bool:
    low = location_text.lower()
    if _alias_regex(locations).search(low):
        return True
    residual = _WORKPLACE_NOISE_RE.sub(" ", low).strip()
    if not residual:
        return True  # plain "Remote"
    return bool(_WORLDWIDE_RE.search(residual))


_HYBRID_RE = re.compile(r"\bhybrid\b")


def job_mode(job: Job) -> str | None:
    """'remote', 'hybrid' or 'onsite' when the listing says so, else None (unknown)."""
    if job.work_mode in ALL_MODES:
        return job.work_mode
    if looks_remote(job):
        return REMOTE
    if _HYBRID_RE.search(f"{job.title} {job.location}".lower()):
        return HYBRID
    return None


def location_matches(job: Job, query: SearchQuery) -> bool:
    modes = query.workplaces
    mode = job_mode(job)
    if mode == REMOTE:
        return REMOTE in modes and _remote_region_ok(job.location, query.locations)
    if not _alias_regex(query.locations).search(job.location.lower()):
        return False
    if mode is None:
        # Nothing says how the job is worked, so it fits an on-site or a hybrid search.
        return ONSITE in modes or HYBRID in modes
    return mode in modes


# --------------------------------------------------------------------------- overall


def job_experience(job: Job) -> tuple[float | None, float | None]:
    if job.yoe_min is not None:
        return job.yoe_min, job.yoe_max
    inferred = infer_experience_from_title(job.title)
    return inferred if inferred else (None, None)


def matches(
    job: Job,
    query: SearchQuery,
    *,
    now: datetime,
    window: timedelta | None = None,
) -> bool:
    """True when the job fits the query. Undated jobs are not filtered by time."""
    if window is not None and job.posted_at is not None:
        cutoff = now - window

        if (
            job.source in {"workday", "amazon", "weekday"}
            and job.posted_at.hour == 0
            and job.posted_at.minute == 0
            and job.posted_at.second == 0
            and job.posted_at.microsecond == 0
        ):
            if job.posted_at.date() < cutoff.date():
                return False
        elif job.posted_at < cutoff:
            return False
    if not any(role_matches(role, job.title) for role in query.roles):
        return False
    job_min, job_max = job_experience(job)
    if not experience_overlaps(job_min, job_max, query.yoe_min, query.yoe_max):
        return False
    return location_matches(job, query)
