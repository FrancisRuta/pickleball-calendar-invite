"""Messenger chat text -> structured session drafts.

Normative reference: ``docs/CONTRACT.md`` §4.4 (the ``ParseResponse`` contract) and
§5 (this module's entry point). Two interchangeable strategies produce the drafts:

``parse_schedule(...)``
    The public async entry point. Prefers Google Gemini (free tier, raw REST
    ``generateContent`` with a ``responseSchema``), and transparently degrades to
    the deterministic parser below whenever Gemini is unconfigured, rate-limits
    (HTTP ``429``), errors, or returns nothing usable. The return value is
    ``(drafts, degraded, warning)``.

:func:`parse_fallback`
    The deterministic, network-free parser used for the degraded path *and* as
    the unit-testable workhorse. It is intentionally good on real Messenger
    snippets: weekday and relative dates, ``Nov 12`` / ``11/12`` dates,
    ``7-9pm`` / ``7:30-8:30 pm`` / ``19:00-21:00`` time ranges, ``@venue`` /
    ``venue:`` / ``at …`` markers, ``Court 3`` / ``courts 2 & 3`` labels and
    comma / ``+`` / ``&`` / ``and`` separated attendee mentions.

Every draft is a plain ``dict`` matching CONTRACT §4.4 minus the *expansion* of
``player`` / ``suggestions`` into full ``Player`` payloads. This module cannot do
that expansion itself because it only ever sees :class:`RosterEntry` values, so
each attendee carries the resolved identities in a light-weight form and
:func:`expand_attendees` turns them into the contract shape once the caller has
looked the players up in the database::

    {
        "mention": "lina",              # exactly as typed in the chat
        "match_type": "exact",          # exact | suggested | unresolved | skipped
        "confidence": 1.0,              # 0..1
        "save_alias": False,            # hint only; UI decides
        "player_id": UUID | None,       # best candidate (exact and suggested)
        "display_name": str | None,
        "email": str | None,
        "suggestions": [                # <= 3, [] unless suggested
            {"player_id": ..., "display_name": ..., "email": ..., "confidence": ...},
        ],
    }

Matching itself is **not** reimplemented here: ``app.services.alias_resolution``
owns it (CONTRACT §5), this module only calls :func:`resolve_mention`,
:func:`classify` and :func:`is_skippable`.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from dateutil import parser as dateutil_parser

from .alias_resolution import (
    RosterEntry,
    classify,
    is_skippable,
    normalize,
    resolve_mention,
)

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids an import cycle
    from ..config import Settings

__all__ = [
    "DEFAULT_DURATION_HOURS",
    "GEMINI_BASE_URL",
    "build_attendees",
    "expand_attendees",
    "parse_fallback",
    "parse_schedule",
]

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

#: Gemini REST endpoint root (CONTRACT §5; overridable via a ``GEMINI_BASE_URL``
#: attribute on the settings object so tests can point at a local stub).
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"

#: Duration assumed when the chat states a start but no end (CONTRACT §5).
DEFAULT_DURATION_HOURS = 2
DEFAULT_DURATION = timedelta(hours=DEFAULT_DURATION_HOURS)

#: Default start hour for evening pickleball when a date is present but no clock
#: time is ("pickleball this tuesday") — keeps the degraded path useful.
DEFAULT_START_HOUR = 18

#: Total HTTP timeout for a Gemini call.
GEMINI_TIMEOUT_SECONDS = 20.0

#: How long to sleep before retrying a rate-limited (429) Gemini call.
RATE_LIMIT_SLEEP_SECONDS = 1.0
#: Upper bound when honouring an upstream ``Retry-After`` header.
RATE_LIMIT_MAX_SLEEP_SECONDS = 5.0

_FALLBACK_TITLE = "Pickleball Session"

#: Warning text fragments surfaced to the user when the degraded path runs.
_WARN_NOT_CONFIGURED = (
    "Gemini is not configured (GEMINI_API_KEY is empty), so the offline fallback parser "
    "produced these drafts. Review every field before saving."
)
_WARN_RATE_LIMITED = (
    "Gemini rate-limited the request (HTTP 429) even after a retry, so the offline fallback "
    "parser produced these drafts. Review every field before saving."
)
_WARN_UPSTREAM = (
    "Gemini could not be reached ({error}), so the offline fallback parser produced these "
    "drafts. Review every field before saving."
)
_WARN_EMPTY = (
    "Gemini returned no usable sessions, so the offline fallback parser produced these drafts. "
    "Review every field before saving."
)
_WARN_NO_TIME = (
    " The fallback parser could not find a recognisable date or time in this text; "
    "no draft was created."
)

# ---------------------------------------------------------------------------
# Exceptions (internal: they never escape parse_schedule)
# ---------------------------------------------------------------------------


class _GeminiError(Exception):
    """Gemini failed for a reason that should degrade to the fallback parser."""

    def __init__(self, message: str, *, rate_limited: bool = False) -> None:
        super().__init__(message)
        self.rate_limited = rate_limited


# ---------------------------------------------------------------------------
# Small text / timezone helpers
# ---------------------------------------------------------------------------

# Emoji, dingbats, arrows, variation selectors and zero-width joiners: all noise
# for a title/venue but common in Messenger text.
_EMOJI_RE = re.compile(
    "[\U0001f000-\U0001faff\u2190-\u21ff\u2300-\u27bf\u2b00-\u2bff\ufe0f\u200d\u20e3]"
)
_DASHES_RE = re.compile("[\u2010-\u2015\u2212]")
_SPACES_RE = re.compile(r"[ \t\u00a0\u2007\u202f]+")
_BULLET_RE = re.compile(r"^\s*(?:[•·*\-–—>]+\s*)+")


def _tz(name: str | None) -> tzinfo:
    """Resolve an IANA timezone name, never raising."""

    candidate = (name or "").strip()
    if candidate:
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            # Some hosts ship without the tzdata package; ``timezone.utc`` keeps
            # the parser usable instead of failing the whole request.
            pass
    return timezone.utc


def _local_reference(reference: datetime | None, tz: tzinfo) -> datetime:
    """Return ``reference`` as an aware datetime in ``tz`` (defaults to now)."""

    if reference is None:
        reference = datetime.now(timezone.utc)
    elif reference.tzinfo is None:
        reference = reference.replace(tzinfo=tz)
    return reference.astimezone(tz)


def _prepare_text(raw_text: str) -> str:
    """Normalize unicode punctuation/whitespace that confuses the regexes."""

    text = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _DASHES_RE.sub("-", text)
    text = text.replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace(
        "\u201d", '"'
    )
    text = _EMOJI_RE.sub(" ", text)
    text = _SPACES_RE.sub(" ", text)
    # Bullet separators ("Venue: Bluewave Hub • Court #2") become list breaks,
    # which every "stop at a comma/pipe" regex below already understands.
    text = text.replace("\u2022", "|").replace("\u00b7", "|").replace("\u2023", "|")
    text = _expand_compact_times(text)
    return text.strip()


def _clean_phrase(value: str | None, *, limit: int = 120) -> str:
    """Collapse whitespace/punctuation noise out of a short free-text field."""

    if not value:
        return ""
    text = _EMOJI_RE.sub(" ", str(value))
    text = text.replace("\u2022", "|").replace("\u00b7", "|")
    text = _SPACES_RE.sub(" ", text).strip()
    text = text.strip(" \t,;:.-–—|/")
    text = re.sub(r"\s+([,;:.!?])", r"\1", text)
    if len(text) > limit:
        text = text[:limit].rstrip()
    return text


# ---------------------------------------------------------------------------
# Date / time recognition (deterministic fallback)
# ---------------------------------------------------------------------------

_WEEKDAY_INDEX: dict[str, int] = {
    "mon": 0, "monday": 0,
    "tue": 1, "tues": 1, "tuesday": 1,
    "wed": 2, "weds": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}
_WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

_MONTH_INDEX: dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_ISO_DATE_RE = re.compile(r"\b(?P<y>\d{4})-(?P<m>\d{1,2})-(?P<d>\d{1,2})\b")
_MONTH_DAY_RE = re.compile(
    r"\b(?P<mon>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+"
    r"(?P<d>\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(?P<y>\d{4}))?\b",
    re.IGNORECASE,
)
_DAY_MONTH_RE = re.compile(
    r"\b(?P<d>\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?"
    r"(?P<mon>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b",
    re.IGNORECASE,
)
_NUMERIC_DATE_RE = re.compile(r"(?<![\d/])(?P<a>\d{1,2})/(?P<b>\d{1,2})(?:/(?P<y>\d{2,4}))?(?![\d/])")
_RELATIVE_RE = re.compile(
    r"\b(?P<rel>tomorrow night|tomorrow evening|tomorrow afternoon|tomorrow morning|"
    r"later today|this evening|this afternoon|this morning|this arvo|"
    r"tomorrow|tomorow|tmrw|tmr|tmw|tonight|today)\b",
    re.IGNORECASE,
)
_WEEKDAY_RE = re.compile(
    r"\b(?:(?P<prefix>next|this|coming|upcoming|this coming|by)\s+)?"
    r"(?P<day>mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|weds|thu(?:rs(?:day)?|r)?|"
    r"fri(?:day)?|sat(?:urday)?|sun(?:day)?)\b",
    re.IGNORECASE,
)


@dataclass(slots=True)
class _DateHit:
    """A date recognised in the chat text."""

    value: date
    source: str  # "explicit" | "relative" | "weekday"
    span: tuple[int, int]
    weekday: int | None = None
    keyword: str = ""


def _coerce_year(month: int, day: int, year: int | None, reference: datetime) -> date | None:
    """Build a date, inferring the year for "Nov 12"-style input."""

    if year is None:
        year = reference.year
    for candidate_year in (year, year + 1):
        try:
            candidate = date(candidate_year, month, day)
        except ValueError:
            return None
        # A date without an explicit year that already passed means next year.
        if year is not None or candidate >= reference.date() - timedelta(days=1):
            return candidate
    return None


def _find_date(text: str, reference: datetime) -> _DateHit | None:
    """Return the first date signal in ``text`` in priority order."""

    # 1..4. Explicit dates (ISO, ``Nov 12``, ``12 Nov``, ``11/12``). All four
    # forms are collected and the one appearing EARLIEST in the text wins, so
    # "12 Nov 7-9pm" cannot be misread as "Nov 7".
    explicit: list[tuple[int, int, date]] = []
    for match in _ISO_DATE_RE.finditer(text):
        try:
            explicit.append(
                (match.start(), match.end(),
                 date(int(match.group("y")), int(match.group("m")), int(match.group("d"))))
            )
        except ValueError:
            continue
    for match in _MONTH_DAY_RE.finditer(text):
        month = _MONTH_INDEX[match.group("mon").lower().rstrip(".")]
        day = int(match.group("d"))
        year = int(match.group("y")) if match.group("y") else None
        if (value := _coerce_year(month, day, year, reference)) is not None:
            explicit.append((match.start(), match.end(), value))
    for match in _DAY_MONTH_RE.finditer(text):
        month = _MONTH_INDEX[match.group("mon").lower()]
        day = int(match.group("d"))
        if (value := _coerce_year(month, day, None, reference)) is not None:
            explicit.append((match.start(), match.end(), value))
    for match in _NUMERIC_DATE_RE.finditer(text):
        first, second = int(match.group("a")), int(match.group("b"))
        year_token = match.group("y")
        year = int(year_token) + (2000 if len(year_token or "") == 2 else 0) if year_token else None
        for month, day in ((first, second), (second, first)):
            if 1 <= month <= 12 and 1 <= day <= 31:
                if (value := _coerce_year(month, day, year, reference)) is not None:
                    explicit.append((match.start(), match.end(), value))
                    break
    if explicit:
        start, end, value = min(explicit, key=lambda item: (item[0], item[1]))
        return _DateHit(value=value, source="explicit", span=(start, end))

    # 5. Relative words (``tonight``, ``tomorrow`` …)
    if match := _RELATIVE_RE.search(text):
        keyword = match.group("rel").lower()
        base = reference.date()
        same_day = keyword.startswith(("today", "tonight", "this", "later today"))
        offset = 0 if same_day else 1
        return _DateHit(
            value=base + timedelta(days=offset),
            source="relative",
            span=match.span(),
            keyword=keyword,
        )

    # 6. Weekday names (``Tuesday``, ``next fri``)
    if match := _WEEKDAY_RE.search(text):
        day_key = match.group("day").lower()
        weekday = _WEEKDAY_INDEX.get(day_key)
        if weekday is None and day_key.startswith("tue"):
            weekday = 1
        if weekday is None and day_key.startswith("wed"):
            weekday = 2
        if weekday is None and day_key.startswith("thu"):
            weekday = 3
        if weekday is None:
            return None
        prefix = (match.group("prefix") or "").lower()
        base = reference.date()
        delta = (weekday - base.weekday()) % 7
        if prefix in {"next", "coming", "upcoming", "this coming"} and delta == 0:
            delta = 7
        return _DateHit(
            value=base + timedelta(days=delta),
            source="weekday",
            span=match.span(),
            weekday=weekday,
            keyword=day_key,
        )

    return None


def _strip_spans(text: str, spans: Iterable[tuple[int, int]]) -> str:
    """Replace the given ``(start, end)`` spans with spaces, keeping offsets stable."""

    chars = list(text)
    for start, end in spans:
        for index in range(max(0, start), min(len(chars), end)):
            chars[index] = " "
    return "".join(chars)


# --- clock times -----------------------------------------------------------

_MERIDIEM = r"a\.?\s?m\.?|p\.?\s?m\.?"
_RANGE_RE = re.compile(
    r"(?<![\d/:\w])(?:(?:from|between)\s+)?"
    r"(?P<h1>\d{1,2})(?::(?P<m1>\d{2}))?\s*(?P<ap1>(?:" + _MERIDIEM + r"))?"
    r"\s*(?:-|to|till|until|thru|through|–|—)\s*"
    r"(?P<h2>\d{1,2})(?::(?P<m2>\d{2}))?\s*(?P<ap2>(?:" + _MERIDIEM + r"))?",
    re.IGNORECASE,
)
_SINGLE_MERIDIEM_RE = re.compile(
    r"(?<![\d/:])(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>(?:" + _MERIDIEM + r"))",
    re.IGNORECASE,
)
_SINGLE_24H_RE = re.compile(r"(?<![\d/:.@])(?P<h>[01]?\d|2[0-3]):(?P<m>[0-5]\d)(?![\d:])")
_NOON_RE = re.compile(r"\b(?P<word>noon|midday|midnight)\b", re.IGNORECASE)
_ISO_DATETIME_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})\b"
)
_COMPACT_RANGE_RE = re.compile(
    r"(?<![\d:.])(?P<a>\d{3,4})\s*(?:-|to|till|until)\s*(?P<b>\d{3,4})\s*(?P<ap>(?:" + _MERIDIEM + r"))",
    re.IGNORECASE,
)
_COMPACT_SINGLE_RE = re.compile(
    r"(?<![\d:.])(?P<a>\d{3,4})\s*(?P<ap>(?:" + _MERIDIEM + r"))", re.IGNORECASE
)


def _compact_hmm(value: str) -> str | None:
    """``630`` -> ``6:30``, ``1830`` -> ``18:30``; ``None`` when the digits are not a clock."""

    if len(value) == 3:
        hour, minute = int(value[0]), int(value[1:])
    elif len(value) == 4:
        hour, minute = int(value[:2]), int(value[2:])
    else:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour}:{minute:02d}"


def _expand_compact_times(text: str) -> str:
    """Rewrite Messenger-style run-together times ("630-830pm") as "6:30-8:30pm"."""

    def replace_range(match: re.Match[str]) -> str:
        first, second = _compact_hmm(match.group("a")), _compact_hmm(match.group("b"))
        if first is None or second is None:
            return match.group(0)
        return f"{first}-{second} {match.group('ap')}"

    def replace_single(match: re.Match[str]) -> str:
        value = _compact_hmm(match.group("a"))
        if value is None:
            return match.group(0)
        return f"{value} {match.group('ap')}"

    text = _COMPACT_RANGE_RE.sub(replace_range, text)
    return _COMPACT_SINGLE_RE.sub(replace_single, text)


def _parse_meridiem(value: str | None) -> str | None:
    if not value:
        return None
    compact = value.replace(".", "").replace(" ", "").lower()
    if compact.startswith("a"):
        return "am"
    if compact.startswith("p"):
        return "pm"
    return None


def _hour_24(hour: int, meridiem: str | None) -> int:
    """Map a clock hour onto 0..24, applying the documented 12-hour assumptions."""

    if meridiem == "pm":
        return 12 if hour % 12 == 0 else (hour % 12) + 12
    if meridiem == "am":
        return 0 if hour % 12 == 0 else hour % 12
    if hour > 12:  # explicit 24-hour clock
        return hour % 24
    if hour == 12:
        return 12
    # No meridiem and an ambiguous hour: pickleball chats are evening-biased, so
    # 6..11 means 18:00..23:00 and 1..5 keeps the morning reading.
    return hour + 12 if hour >= 6 else hour


def _range_clock(
    h1: int, m1: int, ap1: str | None, h2: int, m2: int, ap2: str | None
) -> tuple[time, time]:
    """Infer a 12-hour range like ``7-9pm`` / ``11-1pm`` / ``10-12pm`` correctly."""

    start_meridiem, end_meridiem = ap1, ap2
    if ap2 and not ap1:
        # Only the end carries a meridiem ("7-9pm"): project it backwards,
        # except when the range obviously crosses noon ("11-1pm").
        if h1 > h2 or h2 == 12:
            start_meridiem = "am" if ap2 == "pm" else "pm"
        else:
            start_meridiem = ap2
    elif ap1 and not ap2:
        end_meridiem = ap1
        if h2 < h1 and ap1 == "am":
            end_meridiem = "pm"
    start_hour = _hour_24(h1, start_meridiem)
    end_hour = _hour_24(h2, end_meridiem)
    return time(start_hour % 24, m1), time(end_hour % 24, m2)


@dataclass(slots=True)
class _ClockHit:
    """A start (and optionally end) wall-clock time recognised in the text."""

    start: time
    end: time | None
    spans: list[tuple[int, int]]
    day_shift: bool = False


def _find_clock(text: str) -> _ClockHit | None:
    """Extract the first usable clock time (range preferred over a single time)."""

    ranges = [
        match
        for match in _RANGE_RE.finditer(text)
        if _looks_like_clock(match.group("h1"), match.group("ap1"))
        or _looks_like_clock(match.group("h2"), match.group("ap2"))
    ]
    if ranges:
        match = ranges[0]
        h1, m1 = int(match.group("h1")), int(match.group("m1") or 0)
        h2, m2 = int(match.group("h2")), int(match.group("m2") or 0)
        if m1 < 60 and m2 < 60:
            start, end = _range_clock(h1, m1, _parse_meridiem(match.group("ap1")),
                                      h2, m2, _parse_meridiem(match.group("ap2")))
            spans = [match.span()]
            # A second range ("and again 7-9pm") is usually a duplicate; strip all
            # ranges from the text so they cannot pollute the title/venue.
            spans.extend(other.span() for other in ranges[1:])
            return _ClockHit(start=start, end=end, spans=spans)

    if match := _NOON_RE.search(text):
        word = match.group("word").lower()
        start = time(12, 0) if word != "midnight" else time(0, 0)
        return _ClockHit(start=start, end=None, spans=[match.span()])

    if match := _SINGLE_MERIDIEM_RE.search(text):
        hour = int(match.group("h"))
        minute = int(match.group("m") or 0)
        if hour <= 24 and minute < 60:
            start = time(_hour_24(hour, _parse_meridiem(match.group("ap"))) % 24, minute)
            return _ClockHit(start=start, end=None, spans=[match.span()])

    if match := _SINGLE_24H_RE.search(text):
        hour = int(match.group("h"))
        minute = int(match.group("m"))
        start = time(_hour_24(hour, None) % 24, minute)
        return _ClockHit(start=start, end=None, spans=[match.span()])

    return None


def _looks_like_clock(hour_text: str | None, meridiem_text: str | None) -> bool:
    """Guard against reading court numbers / scores as clock hours."""

    if hour_text is None:
        return False
    hour = int(hour_text)
    if hour > 24:
        return False
    if meridiem_text:
        return 1 <= hour <= 12
    return 0 <= hour <= 23 and hour >= 5  # bare numbers are only trusted 5..23


# --- venue / court ---------------------------------------------------------

_COURT_RE = re.compile(
    r"\b(?P<word>courts?|ct|crt|court\s*no\.?)\s*#?\s*"
    r"(?P<ids>\d{1,2}[a-z]?(?:\s*(?:&|and|,|/|\+|-)\s*\d{1,2}[a-z]?)*)",
    re.IGNORECASE,
)
_MENTION_ANCHOR_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:@|venue\s*[:\-]|location\s*[:\-]|where\s*[:\-]|place\s*[:\-])"
    r"[ \t]*(?P<venue>[^\n,;|(]+)",
    re.IGNORECASE,
)
_AT_PHRASE_RE = re.compile(
    r"(?:\bat\b|@|near)\s+(?!at\b|near\b|in\b|on\b|@)"
    r"(?P<venue>[A-Za-z0-9][A-Za-z0-9'&.\- ]{1,70})",
    re.IGNORECASE,
)
_VENUE_STOP_PREFIXES = frozenset(
    {
        "night", "noon", "midnight", "pm", "am", "dusk", "lunch", "breakfast", "dinner",
        "open", "play", "court", "courts", "this", "that", "least", "first", "last",
        "home", "work", "the", "a", "an", "it", "all", "around", "about", "our", "my",
        "our", "their", "his", "her", "your", "some", "any", "each", "every", "same",
    }
)
_VENUE_SUFFIX_WORDS = (
    "courts", "court", "club", "arena", "park", "hub", "center", "centre",
    "complex", "sports", "gym", "hall", "resort", "courtclub",
)
_VENUE_SUFFIX_RE = re.compile(
    r"(?P<venue>(?:[A-Z][\w'&.\-]*[ \t]+){1,3}"
    r"(?:Courts?|Club|Arena|Park|Hub|Center|Centre|Complex|Sports|Gym|Hall|Resort)\b)"
)
_VENUE_TAIL_NOISE_RE = re.compile(
    r"\s+(?:for|with|and|to|in|on|at)$", re.IGNORECASE
)


# --- venue / court value truncation ---------------------------------------
# Roll-call prose usually follows the place in the SAME sentence
# ("... Paseo Verde Courts. We need 4 players. lina, mark"), so a marker-based
# capture would swallow it. The value (and, importantly, its removal span) must
# stop at the first sentence terminator, invitation phrase, or court token.
#
# NOTE: heuristic (owned by backend-parser; qa's tests should assert this
# shape). `_truncate_venue()` returns the kept prefix AND the cut index, so
# `_find_venue()` can narrow its match span: otherwise the discarded prose
# would still be blanked out of the text that mention extraction still has to
# scan (that bug used to swallow the attendee list entirely).
_VENUE_PROSE_CUT_RE = re.compile(
    r"(?:[.!?](?=\s|$))"  # sentence terminator
    r"|(?:\b(?:who'?s|who\s+is|who\s+are|whos|we\s+need|need\s+more|see\s+you|"
    r"bring|count\s+me|sign\s+up|rsvp|players?|game\s+at|sino|tara|cot|"
    r"we\s+play|we\s+have|open\s+play)\b)"
    r"|(?:\b(?:courts?|ct|crt|court\s*no\.?)\s*#?\s*\d)"
    r"|(?:\n)",
    re.IGNORECASE,
)

#: Same boundary rule for a court label, minus the court-token alternative:
#: a label starts with "Court N", so it must not cut itself off.
_COURT_LABEL_CUT_RE = re.compile(
    r"(?:[.!?](?=\s|$))"
    r"|(?:\b(?:who'?s|who\s+is|who\s+are|whos|we\s+need|need\s+more|see\s+you|"
    r"bring|count\s+me|sign\s+up|rsvp|players?|game\s+at|sino|tara|cot|"
    r"we\s+play|we\s+have|open\s+play)\b)"
    r"|(?:\n)",
    re.IGNORECASE,
)

#: Conjunction/preposition glue that may trail a venue after truncation.
_VENUE_TRAILING_GLUE_RE = re.compile(
    r"(?:\s+(?:and|with|for|to|at|on|in|of|the|&|\+)\s*$)", re.IGNORECASE
)
_VENUE_TRIM_CHARS = " \t,;:.-\u2013\u2014|/+&'\"()[]"

#: Words that can only be glue at the EDGE of a venue ("and", "with", "the"…).
#: They are stripped from both ends so a truncated value never ends in a
#: dangling conjunction or collapses to nothing ("and", "with").
_VENUE_GLUE_WORDS = frozenset(
    {"and", "with", "for", "to", "at", "on", "in", "of", "the", "a", "an",
     "or", "but", "plus", "&", "+", "/", "-", "from", "by"}
)


def _trim_venue_tail(text: str) -> str:
    """Strip trailing punctuation, colons, dashes and conjunction glue."""

    cleaned = _SPACES_RE.sub(" ", text).strip()
    while True:
        previous = cleaned
        cleaned = cleaned.strip(_VENUE_TRIM_CHARS)
        cleaned = _VENUE_TRAILING_GLUE_RE.sub("", cleaned).strip(_VENUE_TRIM_CHARS)
        if cleaned == previous:
            return cleaned


def _truncate_venue(raw: str) -> tuple[str, int]:
    """Cut a venue/court candidate at the first prose boundary.

    Returns ``(kept_text, cut_index)`` where ``cut_index`` is the offset in
    ``raw`` at which the kept value ends.
    """

    match = _VENUE_PROSE_CUT_RE.search(raw)
    cut = match.start() if match is not None else len(raw)
    return _trim_venue_tail(raw[:cut]), cut


def _normalize_court_label(match: re.Match[str]) -> str:
    """``courts 2 & 3`` -> ``Courts 2 & 3``; ``court #3`` -> ``Court 3``."""

    word = match.group("word").lower()
    ids_text = match.group("ids")
    numbers = re.findall(r"\d{1,2}[a-z]?", ids_text)
    plural = len(numbers) > 1 or word.startswith("courts")
    label = "Courts" if plural else "Court"
    if not numbers:
        return ""
    joined = " & ".join(number.upper() if number.isalpha() else number for number in numbers)
    return f"{label} {joined}"


def _find_court(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Return the court label and the span to blank, truncated at prose."""

    match = _COURT_RE.search(text)
    if match is None:
        return "", []
    label = _normalize_court_label(match)
    if not label:
        return "", []
    # Same prose guard as venues, minus the court-token rule: never emit
    # "Court 3. Who is in", but keep "Court 3" itself intact.
    cut_match = _COURT_LABEL_CUT_RE.search(label)
    if cut_match is not None:
        label = label[: cut_match.start()]
    label = _trim_venue_tail(label)
    if len(label) < 3 or not re.search(r"\d", label):
        return "", []
    return label, [match.span()]


def _clean_venue(raw: str) -> str:
    """Normalize a (already truncated) venue candidate, or return "" when unusable."""

    venue = _clean_phrase(raw, limit=80)
    venue = _truncate_venue(venue)[0]
    venue = re.sub(r"^(?:at|@|near|in|on|the)\s+(?=\S)", "", venue, flags=re.IGNORECASE)
    venue = re.sub(r"^(?:the)\s+(?=\S)", "", venue, flags=re.IGNORECASE)
    venue = _VENUE_TAIL_NOISE_RE.sub("", venue)
    venue = _trim_venue_tail(venue)
    # A place name never contains an @handle, a colon label, or a clock time.
    if "@" in venue or ":" in venue or _find_clock(venue) is not None:
        return ""
    if not venue:
        return ""
    # Strip edge glue ("and", "with", "the") that truncation may leave behind.
    words = venue.split()
    while words and words[0].lower().strip(".,;:!?()") in _VENUE_GLUE_WORDS:
        words.pop(0)
    while words and words[-1].lower().strip(".,;:!?()") in _VENUE_GLUE_WORDS:
        words.pop()
    venue = " ".join(words)
    if not venue or len(venue) < 3 or not re.search(r"[A-Za-z]", venue):
        return ""
    if words[0].lower() in _VENUE_STOP_PREFIXES:
        return ""
    # A value made only of filler ("with", "and") is worse than no venue.
    if all(_is_stop_word(word) for word in words):
        return ""
    return venue


def _find_venue(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Extract a venue from explicit markers first, then a standalone-name line."""

    for pattern in (_MENTION_ANCHOR_RE, _AT_PHRASE_RE, _VENUE_SUFFIX_RE):
        for match in pattern.finditer(text):
            raw = match.group("venue")
            kept, cut = _truncate_venue(raw)
            candidate = _clean_venue(kept)
            if candidate:
                # Narrow the span: the prose after the cut often contains the
                # attendee list, which must stay available to mention extraction.
                span = (match.start(), match.start("venue") + cut) if cut else match.span()
                return candidate, [span]

    # Fallback: a short line that is capitalised, has no lists and no date/time
    # signal left — e.g. a bare "Paseo Verde Courts" line under the headline.
    for line in text.splitlines():
        stripped = _BULLET_RE.sub("", line).strip()
        stripped = _clean_phrase(stripped, limit=80)
        if not stripped or "," in stripped or "?" in stripped:
            continue
        words = stripped.split()
        if not 2 <= len(words) <= 6:
            continue
        looks_like_place = any(
            word.strip(".,;:!?()").lower() in _VENUE_SUFFIX_WORDS for word in words
        )
        if not looks_like_place and not any(word[:1].isupper() for word in words):
            continue
        if _find_date(stripped, datetime.now(timezone.utc)) is not None:
            continue
        if _find_clock(stripped) is not None:
            continue
        venue = _clean_venue(_truncate_venue(stripped)[0])
        if venue:
            return venue, []
    return "", []


# --- attendee mentions -----------------------------------------------------

_MENTION_KEYWORD_RE = re.compile(
    r"(?:^|\n|;|\.)\s*(?:confirmed|attending|attendees?|players?|line[\s-]?up|invited|"
    r"in|with|joining|joins|coming|plus)\s*(?:are|is)?\s*[:\-]\s*(?P<list>[^\n]+)",
    re.IGNORECASE,
)
_MENTION_SPLIT_RE = re.compile(r",|;|\+|&|/|\band\b|\bplus\b|\bwith\b", re.IGNORECASE)
_AT_MENTION_RE = re.compile(r"(?<![\w])@(?P<name>[A-Za-z][A-Za-z0-9'._\-]{0,29})")
_BARE_NAME_RE = re.compile(r"^\s*(?:@)?(?P<name>[A-Za-z][A-Za-z0-9'.\-]*(?: [A-Za-z][A-Za-z0-9'.\-]*){0,2})\s*$")
_NAME_LIST_LINE_RE = re.compile(
    r"^\s*(?:@)?[A-Za-z][A-Za-z0-9'.\- ]{0,40}(?:\s*(?:,|;|\+|&|/|\band\b)\s*(?:@)?[A-Za-z][A-Za-z0-9'.\- ]{0,40})+\s*$",
    re.IGNORECASE,
)
_NON_NAME_WORDS = frozenset(
    {
        "am", "pm", "noon", "midnight", "night", "nights", "onwards", "onward",
        "open", "play", "plays", "playing",
        "courts", "court", "openplay", "open play", "pickleball", "tonight",
        "tomorrow", "today", "morning", "afternoon", "evening", "friday night",
        *{name.lower() for name in _WEEKDAY_NAMES},
        *{name.lower() for name in _WEEKDAY_INDEX},
        *_MONTH_INDEX.keys(),
    }
)


def _clean_mention(raw: str) -> str:
    """Trim a candidate mention down to what the chat actually said."""

    text = _clean_phrase(raw, limit=40)
    text = text.strip("@\"'()[]{} .,;:!?-")
    text = re.sub(r"\s{2,}", " ", text)
    return text


def _acceptable_mention(candidate: str) -> bool:
    if not candidate or len(candidate) > 40:
        return False
    words = candidate.split()
    if not words or len(words) > 3:
        return False
    if not re.search(r"[A-Za-z]", candidate):
        return False
    if re.fullmatch(r"[\d\W]+", candidate):
        return False
    if candidate[:1].isdigit():
        return False  # "2 guests", "3 courts" — counts, not names
    if normalize(candidate) in _NON_NAME_WORDS:
        return False
    if _find_clock(candidate) is not None and len(candidate) <= 6:
        return False
    if re.search(r"\d", candidate) and len(words) > 2:
        # "fee is 150 each" is prose, "Player 7" is a person label.
        return False
    return True


_MENTION_PREFIX_NOISE = frozenset(
    {
        "night", "game", "games", "play", "playing", "open", "session", "pickleball",
        "so", "then", "also", "and", "with", "plus", "in", "at", "on", "for", "the",
        "guys", "everyone", "we", "are", "is", "confirmed", "confirm", "joining",
        "coming", "going", "attending", "will", "be", "there", "joining",
    }
)


def _strip_mention_prefix_noise(candidate: str) -> str:
    """``"night game lina"`` -> ``"lina"`` (keep the last 1..3 meaningful words)."""

    words = candidate.split()
    noise = {word.lower().strip(".,!?") for word in words}
    if noise and all(word in _MENTION_PREFIX_NOISE for word in noise):
        return candidate
    while len(words) > 1 and words[0].lower().strip(".,!?") in _MENTION_PREFIX_NOISE:
        words.pop(0)
    return " ".join(words)


def _split_mention_list(segment: str) -> list[str]:
    """Split ``lina, mikey + jess and @rob`` into individual mentions."""

    found: list[str] = []

    def push(candidate: str) -> None:
        cleaned = _strip_mention_prefix_noise(_clean_mention(candidate))
        # Drop prose lead-ins ("who's in lina" -> "lina") so a roll-call
        # introduced by plain prose still yields the person, not a sentence.
        cleaned = _strip_prose_glue_prefix(cleaned)
        if _acceptable_mention(cleaned):
            found.append(cleaned)

    for part in _MENTION_SPLIT_RE.split(segment):
        part = part.strip()
        if not part:
            continue
        if "@" in part:
            # "@lina @mikey @jess" is space-separated, not comma-separated.
            handles = list(_AT_MENTION_RE.finditer(part))
            if handles:
                for handle in handles:
                    push(handle.group("name"))
                remainder = _AT_MENTION_RE.sub(" ", part).strip(" ,;:+-&")
                if remainder:
                    push(remainder)
                continue
        push(part)
    return found


_NAME_TAIL_WORDS = frozenset(
    {
        "are", "is", "was", "were", "will", "be", "in", "out", "confirmed", "confirm",
        "joining", "playing", "going", "coming", "attending", "available", "free",
        "game", "games", "tonight", "later", "only", "again", "too", "na", "ba",
        "pls", "please", "all", "guys", "everyone", "and", "plus", "with", "for",
        "this", "next", "on", "at", "the", "a", "an", "solid", "sure", "yes", "no",
        "can", "cant", "cannot", "play", "join", "list", "roster", "count", "me", "us",
    }
)


def _name_list_core(text: str, roster: Sequence[RosterEntry]) -> bool:
    """Validate a *candidate* list region as a comma/plus/and separated name list."""

    stripped = text.strip(" ,;:!?-")
    if not _NAME_LIST_LINE_RE.match(stripped):
        return False
    parts = [part.strip() for part in _MENTION_SPLIT_RE.split(stripped) if part.strip()]
    if len(parts) < 2:
        return False
    alias_keys: set[str] = set()
    for entry in roster:
        alias_keys.update(key for key, _source in entry.all_keys())
    resolved = 0
    capitalised = 0
    meaningful = 0
    for part in parts:
        cleaned = _clean_mention(part)
        if not cleaned:
            continue
        words = cleaned.split()
        if len(words) > 3 or re.search(r"\d", cleaned):
            return False
        if words and words[-1].strip(".,;:!?()").lower() in _NAME_TAIL_WORDS:
            return False  # "...Mikey are" — a verb tail, not a name
        meaningful += 1
        if any(word[:1].isupper() for word in words):
            capitalised += 1
        if normalize(cleaned) in alias_keys:
            resolved += 1
    if meaningful < 2:
        return False
    if resolved:
        return resolved * 2 >= meaningful
    # Without roster hits, only accept a fully capitalised list ("Lina, Mikey").
    return capitalised == meaningful and meaningful >= 2


def _name_list_prefix(line: str, roster: Sequence[RosterEntry]) -> str:
    """Return the name-list part of ``line``, tolerating a short verb tail.

    ``"Lina, Jess and Mikey are in!"`` -> ``"Lina, Jess and Mikey"``.
    """

    stripped = _BULLET_RE.sub("", line).strip()
    if _name_list_core(stripped, roster):
        return stripped.strip(" ,;:!?-")

    # Trim a trailing verb/filler tail ("... are in!", "... everyone") one
    # separator-delimited PART at a time; trimming inside a part could slice a
    # real name list up ("open play" would become "open").
    parts = [part.strip() for part in _MENTION_SPLIT_RE.split(stripped) if part.strip()]
    if not parts:
        return ""
    while len(parts) > 1 and _part_is_tail(parts[-1]):
        parts.pop()
    # A trailing tail inside the last part ("Mikey are in") is trimmed word-wise.
    words = parts[-1].split()
    while len(words) > 1 and _is_tail_word(words[-1]):
        words.pop()
    parts[-1] = " ".join(words)
    candidate = ", ".join(parts).strip(" ,;:!?-")
    if len(parts) < 2 or not _name_list_core(candidate, roster):
        return ""
    if _has_tail_contamination(candidate):
        return ""
    return candidate


def _is_tail_word(word: str) -> bool:
    """True for a trailing verb/filler word ("are", "in", "everyone")."""

    cleaned = str(word).strip(".,;:!?()").lower()
    return cleaned in _NAME_TAIL_WORDS or _word_key(cleaned) in _PROSE_TOKEN_STOP


def _part_is_tail(part: str) -> bool:
    """True when an entire list part is verb/filler ("are in", "everyone")."""

    words = [word for word in re.split(r"\s+", part.strip()) if word]
    return bool(words) and all(_is_tail_word(word) for word in words)


def _has_tail_contamination(candidate: str) -> bool:
    """True when a list part still ends with a verb/filler ("Mikey are")."""

    for part in _MENTION_SPLIT_RE.split(candidate):
        words = [_clean_mention(part)] if part.strip() else []
        last = (words[0].split() or [""])[-1].strip(".,;:!?()").lower() if words else ""
        if last in _NAME_TAIL_WORDS:
            return True
    return False


def _mention_line_is_name_list(line: str, roster: Sequence[RosterEntry]) -> bool:
    """True when ``line`` is (essentially) only a comma/plus/and separated name list."""

    return bool(_name_list_prefix(line, roster))


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_SUB_SEGMENT_SPLIT_RE = re.compile(r"\s[-\u2013\u2014|]+\s|\s[|]+\s")


def _segments(text: str) -> list[str]:
    """Split chat text into sentence-ish segments (newlines and ``. ! ?``).

    Working per segment keeps a mention list in the middle of a sentence from
    leaking into the title/notes, e.g.
    ``"Tuesday 7-9pm. Lina, Jess and Mikey are in! Bring balls pls."``.
    """

    return [segment.strip() for segment in _SENTENCE_SPLIT_RE.split(text) if segment.strip()]


# --- prose-introduced attendee groups -------------------------------------
# A chat author often introduces the roster with plain prose ("Who's in:",
# "Game at 7pm, who's in -", "count me in,", "tARA:") instead of a colon label
# this module recognises. Those groups still read as
# "name, name + name and name" separated by the same punctuation as an explicit
# list, so they are detected structurally instead of by their label.
#
# NOTE: heuristic (owned by backend-parser; qa's tests should assert this
# shape). A candidate group must
#   (a) be a run of 2+ tokens joined ONLY by `,` `;` `+` `&` `/` `and`/`plus`/
#       `with` (so ordinary prose, dates and times never qualify),
#   (b) carry an ANCHOR: at least one token is an exact roster hit (alias,
#       display name or email local part) or the group contains an `@handle`;
#       without an anchor the group is treated as ordinary text,
#   (c) have every kept token survive three filters: `is_skippable` (so
#       "court 3"/"open play"/"everyone" never become attendees), ordinary
#       sentence words (so "said hi" or "who's in" don't), and the usual
#       name-shape checks in `_acceptable_mention`.
# Non-anchoring tokens inside an anchoring group are KEPT and surface as
# `unresolved`/`suggested` attendees — that is the point: an unknown player can
# still be resolved in the UI.
#
# Two companions to this rule: a prose lead-in inside a token is trimmed
# ("who's in lina" -> "lina", see `_strip_prose_glue_prefix`), and the usual
# invitation phrasing ("who's in", "count me in", "sino gusto", "cot") is
# stripped from titles/notes by `_INVITE_PHRASE_RE` — detection never depends on
# guessing the label, only on the anchor in (b).
_PROSE_GROUP_TOKEN = r"@?[A-Za-z][\w'.\-]*(?:[ \t]+[\w'.\-]+){0,2}"
_PROSE_GROUP_SEPARATORS = r"(?:[ \t]*(?:[,;+&/]|\band\b|\bplus\b|\bwith\b)[ \t]*)+"
_PROSE_GROUP_RE = re.compile(
    rf"{_PROSE_GROUP_TOKEN}{_PROSE_GROUP_SEPARATORS}{_PROSE_GROUP_TOKEN}"
    rf"(?:{_PROSE_GROUP_SEPARATORS}{_PROSE_GROUP_TOKEN})*",
    re.IGNORECASE,
)

#: Words that disqualify a non-roster token from a prose group (sentence glue,
#: filler and tagalog chat shorthand — an exact roster hit always wins first).
_PROSE_TOKEN_STOP = frozenset(
    {
        "said", "says", "told", "can", "cant", "cannot", "could", "would", "should",
        "haha", "hahaha", "lol", "salamat", "grabe", "lang", "yung", "sino", "gusto",
        "hindi", "oo", "sige", "tara", "tayo", "kayo", "siya", "kami", "kita",
        "count", "game", "session", "players", "guys", "team", "later", "early",
        "free", "available", "please", "thanks", "pls", "thx", "okay", "maybe",
    }
)


def _prose_group_tokens(raw: str) -> list[str]:
    """Split a prose group into cleaned tokens ("lina, mark, + juan" -> 3)."""

    tokens: list[str] = []
    for part in _MENTION_SPLIT_RE.split(raw):
        cleaned = _strip_mention_prefix_noise(_clean_mention(part))
        cleaned = _strip_prose_glue_prefix(cleaned)
        if cleaned:
            tokens.append(cleaned)
    return tokens


def _prose_token_is_sentence_glue(token: str) -> bool:
    """True when a token is ordinary prose rather than a person's name."""

    words = [word for word in re.split(r"[^\w']+", token) if word]
    return any(_is_stop_word(word) for word in words)


def _strip_prose_glue_prefix(token: str) -> str:
    """``"who's in lina"`` -> ``"lina"``: drop leading prose/filler words."""

    words = token.split()
    while len(words) > 1 and _is_stop_word(words[0].strip(".,;:!?()")):
        words.pop(0)
    return " ".join(words)


def _segment_index(text: str, position: int) -> int:
    """Index of the :func:`_segments` entry that contains ``position``."""

    return len(_segments(text[:position])) - 1 if position > 0 else 0


def _find_mentions(
    text: str,
    roster: Sequence[RosterEntry] = (),
) -> tuple[list[str], set[int]]:
    """Collect attendee mentions from the cleaned chat text (order preserved).

    Returns ``(mentions, consumed_line_indexes)`` so the caller can keep the
    attendee lines out of the ``notes`` field.
    """

    mentions: list[str] = []
    consumed: set[int] = set()
    seen: set[str] = set()

    def push_all(candidates: Iterable[str]) -> None:
        for candidate in candidates:
            key = normalize(candidate)
            if key and key not in seen:
                seen.add(key)
                mentions.append(candidate)

    # Normalized spellings that count as a confident roster hit (the anchor for
    # the prose-group heuristic in step 4).
    alias_keys = {key for entry in roster for key, _source in entry.all_keys()}

    # 1. Explicit @handles anywhere in the text.
    push_all(_clean_mention(m.group("name")) for m in _AT_MENTION_RE.finditer(text))

    # 2. Keyword-anchored lists ("Confirmed: lina, mikey + jess").
    for match in _MENTION_KEYWORD_RE.finditer(text):
        push_all(_split_mention_list(match.group("list")))
        consumed.add(_segment_index(text, match.start("list")))

    # 3. Standalone name-list segments ("Lina, Mike, Jess and Rob", and
    #    "Lina, Jess and Mikey are in!" once the verb tail is trimmed).
    segments = _segments(text)
    for index, segment in enumerate(segments):
        stripped = _BULLET_RE.sub("", segment).strip()
        if not stripped or index in consumed:
            continue
        # A trailing list after a dash/pipe separator ("Court 3 - lina, mikey")
        # is checked first, then the segment as a whole.
        parts = [part for part in _SUB_SEGMENT_SPLIT_RE.split(stripped) if part.strip()]
        hit = False
        for part in reversed(parts):
            prefix = _name_list_prefix(part, roster)
            if prefix:
                push_all(_split_mention_list(prefix))
                hit = True
                break
        if hit:
            consumed.add(index)

    # 4. Prose-introduced groups ("Who's in: lina, mark", "who's in - lina,
    #    mark, + juan"): structural detection with a roster/@handle anchor.
    for index, segment in enumerate(segments):
        if index in consumed:
            continue
        group_tokens: list[str] = []
        anchored = False
        for match in _PROSE_GROUP_RE.finditer(_BULLET_RE.sub("", segment).strip()):
            raw = match.group(0)
            tokens = _prose_group_tokens(raw)
            if len(tokens) < 2:
                continue
            kept: list[str] = []
            group_anchored = "@" in raw
            for token in tokens:
                if normalize(token) in alias_keys:
                    group_anchored = True
                    kept.append(token)
                elif is_skippable(token):
                    continue  # "court 3", "open play", "everyone"
                elif _prose_token_is_sentence_glue(token):
                    continue
                elif not _acceptable_mention(token):
                    continue
                else:
                    kept.append(token)
            if group_anchored and kept:
                anchored = True
                group_tokens.extend(kept)
        if anchored and group_tokens:
            push_all(group_tokens)
            consumed.add(index)

    # 5. A block of one-name-per-segment entries ("lina\nmikey\njess"). Only
    #    accepted for roster hits or single-word names, so a standalone venue
    #    line ("Sunset Park") or weekday header ("Friday") is not a person.
    bare: list[tuple[int, str]] = []
    for index, segment in enumerate(segments):
        if index in consumed:
            continue
        match = _BARE_NAME_RE.match(_BULLET_RE.sub("", segment).strip())
        if match is None:
            continue
        name = _clean_mention(match.group("name"))
        if not _acceptable_mention(name):
            continue
        if normalize(name) not in alias_keys and len(name.split()) > 1:
            continue
        bare.append((index, name))
    if len(bare) >= 2:
        push_all(_clean_mention(name) for _index, name in bare)
        consumed.update(index for index, _name in bare)

    return mentions, consumed


# ---------------------------------------------------------------------------
# Attendee matching (shared by both parser paths)
# ---------------------------------------------------------------------------


def build_attendees(
    mentions: Iterable[str],
    roster: Sequence[RosterEntry] | None,
) -> list[dict[str, Any]]:
    """Map mention strings onto the roster using ``alias_resolution``.

    ``match_type`` is decided here (CONTRACT §4.4: the router must not recompute
    it): skippable filler -> ``skipped``, then ``classify(resolve_mention(...))``.
    ``player_id``/``display_name``/``email`` carry the best candidate so the
    caller can expand them into full ``Player`` payloads (``routers/sessions.py``
    re-hydrates from its own roster map; :func:`expand_attendees` is the
    equivalent helper for tests).

    ``save_alias`` semantics consumed by the UI: ``True`` when the hit came from
    a display name or email local part (remembering the chat spelling is
    useful), ``False`` when it matched a stored alias, and ``True`` for
    ``suggested`` (the user is about to confirm the link); never set for
    ``unresolved``/``skipped``.
    """

    attendees: list[dict[str, Any]] = []
    roster = list(roster or [])
    for raw_mention in mentions or ():
        mention = _clean_mention(str(raw_mention))
        if not mention:
            continue

        if is_skippable(mention):
            attendees.append(
                {
                    "mention": mention,
                    "match_type": "skipped",
                    "confidence": 0.0,
                    "save_alias": False,
                    "player_id": None,
                    "display_name": None,
                    "email": None,
                    "suggestions": [],
                }
            )
            continue

        candidates = resolve_mention(mention, roster, limit=3)
        match_type = classify(candidates)
        best = candidates[0] if candidates else None
        confidence = round(float(best.score), 4) if best else 0.0
        if match_type == "exact":
            # Offer to remember the spelling when it matched a display name or
            # email local part but was not already a stored alias.
            save_alias = bool(best and best.matched_on != "alias")
        elif match_type == "suggested":
            save_alias = True
        else:
            save_alias = False

        suggestions: list[dict[str, Any]] = []
        if match_type == "suggested":
            suggestions = [
                {
                    "player_id": candidate.player_id,
                    "display_name": candidate.display_name,
                    "email": candidate.email,
                    "confidence": round(float(candidate.score), 4),
                }
                for candidate in candidates
            ]

        attendees.append(
            {
                "mention": mention,
                "match_type": match_type,
                "confidence": confidence if match_type != "unresolved" else 0.0,
                "save_alias": save_alias,
                "player_id": best.player_id if best else None,
                "display_name": best.display_name if best else None,
                "email": best.email if best else None,
                "suggestions": suggestions,
            }
        )
    return attendees


def expand_attendees(
    attendees: Sequence[Mapping[str, Any]],
    players_by_id: Mapping[Any, Any],
) -> list[dict[str, Any]]:
    """Convert light-weight attendee dicts into the CONTRACT §4.4 shape.

    ``players_by_id`` maps ``player_id`` -> whatever the caller serializes as a
    ``Player`` (dict or ORM row -> ``schemas.Player``). Unknown ids are dropped
    rather than leaking a dangling reference.
    """

    expanded: list[dict[str, Any]] = []
    for attendee in attendees or ():
        best = players_by_id.get(attendee.get("player_id"))
        suggestions = [
            players_by_id.get(item.get("player_id"))
            for item in attendee.get("suggestions") or ()
        ]
        suggestions = [player for player in suggestions if player is not None]
        expanded.append(
            {
                "mention": attendee.get("mention", ""),
                "match_type": attendee.get("match_type", "unresolved"),
                "player": best,
                "suggestions": suggestions,
                "confidence": float(attendee.get("confidence") or 0.0),
                "save_alias": bool(attendee.get("save_alias")),
            }
        )
    return expanded


# ---------------------------------------------------------------------------
# Deterministic fallback parser
# ---------------------------------------------------------------------------


def _default_title(start_at: datetime) -> str:
    return f"{start_at.strftime('%A')} Pickleball"


def _mention_pattern(mentions: Sequence[str]) -> re.Pattern[str] | None:
    """Regex matching any resolved mention (longest first), for scrubbing."""

    names = sorted({mention for mention in mentions if mention}, key=len, reverse=True)
    if not names:
        return None
    alternatives = "|".join(re.escape(name) for name in names)
    # The leading "@" is optional so "@lina" is scrubbed as well as "lina".
    return re.compile(rf"(?<![\w])@?(?:{alternatives})(?![\w])", re.IGNORECASE)


def _scrub_line(line: str, reference_local: datetime) -> str:
    """Remove date/time/court/venue noise from a single segment.

    Offsets are computed **per segment**: whole-text spans must never be applied
    to a shorter string (that silently corrupts neighbouring words).
    """

    work = _ISO_DATETIME_RE.sub(" ", line)
    date_hit = _find_date(work, reference_local)
    if date_hit is not None and date_hit.source == "explicit":
        # Weekday/relative words read naturally in a title ("Tuesday night
        # pickleball"); explicit dates do not, so only those get scrubbed.
        work = _strip_spans(work, [date_hit.span])
    clock_hit = _find_clock(work)
    if clock_hit is not None:
        work = _strip_spans(work, clock_hit.spans)
    _court, court_spans = _find_court(work)
    if court_spans:
        work = _strip_spans(work, court_spans)
    _venue, venue_spans = _find_venue(work)
    if venue_spans:
        work = _strip_spans(work, venue_spans)
    return work


def _scrub_segment(
    segment: str,
    reference_local: datetime,
    mention_re: re.Pattern[str] | None,
) -> str:
    """Strip dates, times, court/venue markers and attendee names from a segment."""

    work = segment
    if mention_re is not None:
        work = mention_re.sub(" ", work)
    work = _scrub_line(work, reference_local)
    work = work.replace("@", " ")
    work = _INVITE_PHRASE_RE.sub(" ", work)
    work = _BULLET_RE.sub("", work)
    work = re.sub(r"[,;+&/|]+", " ", work)
    work = re.sub(r"\.{2,}", " ", work)
    return _clean_phrase(work, limit=140)


# Invitation/roll-call phrasing that commonly introduces an attendee group
# ("who's in: lina, mark", "count me in", "sino gusto", "cot: lina").
_INVITE_PHRASE_RE = re.compile(
    r"\b(?:who'?s\s+(?:in|playing|coming|free|available)|who\s+is\s+in|whose\s+in|"
    r"who'?re\s+in|count\s+(?:me|us)\s+in|sino\s+gusto|sino|tara|tayo|"
    r"cot|game\s+at|we\s+have|we\s+play)\b\s*[:\-\u2013\u2014]?\s*",
    re.IGNORECASE,
)

_LABEL_LINE_RE = re.compile(r"^\s*(?:@)?[A-Za-z][A-Za-z /']{0,18}\s*:\s+\S")
_LEADING_LABEL_RE = re.compile(r"^\s*(?:@)?[A-Za-z][A-Za-z /']{0,18}\s*:\s*")

_TITLE_NOISE_WORDS = frozenset(
    {
        "am", "pm", "noon", "midnight", "today", "tonight", "tomorrow", "tomorow",
        "tmrw", "tmr", "tmw", "night", "nights", "morning", "afternoon", "evening",
        "onwards", "onward", "this", "next", "coming", "upcoming", "by", "at", "on",
        "in", "and", "the", "a", "an", "to", "of", "for", "is", "are", "was", "were",
        "we", "will", "be", "there", "starting", "starts", "from", "till", "until",
        "sharp", "guys", "everyone", "all", "so", "then", "also", "pls", "please",
        "confirmed", "confirm", "joining", "coming", "going", "attending", "in",
        "yes", "no", "ok", "okay", "sure", "with", "plus", "who", "want", "wants",
        "anyone", "someone", "up", "out",
        *{name.lower() for name in _WEEKDAY_NAMES},
        *{name.lower() for name in _WEEKDAY_INDEX},
        *_MONTH_INDEX.keys(),
    }
)

#: Leading greetings that should never survive into a title.
_POSSESSIVE_RE = re.compile(r"['\u2019]s$", re.IGNORECASE)


def _word_key(word: str) -> str:
    """Comparison key for one word, folding possessives and punctuation.

    ``"who's"`` -> ``"who"`` so prose filler ("who's in", "court's") can be
    recognised as a stop word rather than leaking into titles or mentions.
    """

    return normalize(_POSSESSIVE_RE.sub("", str(word)))


def _is_stop_word(word: str) -> bool:
    """True for sentence glue / chat filler that is never a name or a title word."""

    key = _word_key(word)
    return bool(key) and (key in _TITLE_NOISE_WORDS or key in _PROSE_TOKEN_STOP)


_INTERJECTIONS = ("hey guys", "hey all", "hi guys", "hi all", "hello guys", "hey", "hi",
                  "hello", "ok", "okay", "so", "yo", "guys", "yall", "y'all")


def _strip_interjections(text: str) -> str:
    words = text.split()
    while words and words[0].lower().strip(",;:!") in _INTERJECTIONS:
        words.pop(0)
    while words and words[-1].lower().strip(",;:!") in _INTERJECTIONS:
        words.pop()
    return " ".join(words)


def _is_noise_line(cleaned: str) -> bool:
    """True when a segment has no content left after date/time/filler words."""

    words = [word for word in re.split(r"[\s,;:!?]+", cleaned) if re.search(r"[A-Za-z]", word)]
    if not words:
        return True
    return all(_word_key(word) in _TITLE_NOISE_WORDS for word in words)


def _title_from_lines(
    lines: Sequence[str],
    *,
    reference_local: datetime,
    mentions: Sequence[str],
    roster: Sequence[RosterEntry],
    venue: str,
    start_at: datetime,
) -> tuple[str, list[int]]:
    """Pick the most informative segment as the title; return (title, used indexes)."""

    mention_keys = {normalize(mention) for mention in mentions}
    mention_re = _mention_pattern(mentions)
    ranked: list[tuple[int, str, int]] = []
    for index, line in enumerate(lines):
        if _MENTION_KEYWORD_RE.search(line):
            continue  # "confirmed: lina, mikey" is an attendee list, not a title
        if _mention_line_is_name_list(line, roster):
            continue
        if _LABEL_LINE_RE.match(_BULLET_RE.sub("", line)):
            continue  # "Guest: coach marco", "Venue: ..." are labels, not headlines
        cleaned = _strip_interjections(
            _scrub_segment(line, reference_local, mention_re)
        ).strip(" ,;:.-|/")
        if len(re.sub(r"[^A-Za-z0-9]", "", cleaned)) < 3:
            continue
        if _is_noise_line(cleaned):
            continue
        if normalize(cleaned) in mention_keys:
            continue
        if venue and normalize(cleaned) == normalize(venue):
            continue
        score = 0
        if re.search(r"\b(?:play|pickleball|session|game|open|tournament)\b",
                     cleaned, re.IGNORECASE):
            score += 3
        if len(cleaned.split()) >= 2:
            score += 1
        if index == 0:
            score += 2
        if re.search(r"\d", cleaned):
            score -= 2  # "we play 3 courts" is a detail, not a title
        if score < 3:
            continue
        ranked.append((score, cleaned, index))

    if not ranked:
        return _default_title(start_at), []

    ranked.sort(key=lambda item: (-item[0], item[2]))
    _best_score, best_title, best_index = ranked[0]
    return _polish_title(best_title), [best_index]


_WEEKDAY_ABBREV_RE = re.compile(
    r"\b(mon|tue|tues|wed|weds|thu|thur|thurs|fri|sat|sun)\b", re.IGNORECASE
)


def _polish_title(title: str) -> str:
    """Expand weekday abbreviations and tidy casing of a short plain title."""

    def expand(match: re.Match[str]) -> str:
        index = _WEEKDAY_INDEX.get(match.group(1).lower())
        return _WEEKDAY_NAMES[index] if index is not None else match.group(1)

    title = _WEEKDAY_ABBREV_RE.sub(expand, title[:120]).strip()
    words = title.split()
    if not words:
        return _FALLBACK_TITLE
    if len(words) <= 5 and title == title.lower():
        return " ".join(word[:1].upper() + word[1:] for word in words)
    return title[:1].upper() + title[1:]


def _notes_from_lines(
    lines: Sequence[str],
    *,
    reference_local: datetime,
    consumed: Sequence[int],
    mentions: Sequence[str],
    roster: Sequence[RosterEntry],
    venue: str = "",
) -> str | None:
    """Keep one or two leftover segments ("bring extra balls") as display notes."""

    mention_keys = {normalize(mention) for mention in mentions}
    mention_re = _mention_pattern(mentions)
    leftovers: list[str] = []
    for index, line in enumerate(lines):
        if index in consumed:
            continue
        if _MENTION_KEYWORD_RE.search(line) or _mention_line_is_name_list(line, roster):
            continue
        cleaned = _scrub_segment(line, reference_local, mention_re).strip(" ,;:.-|/")
        cleaned = _LEADING_LABEL_RE.sub("", cleaned)  # drop dangling "cot:" style labels
        cleaned = _clean_phrase(cleaned, limit=160).strip(" ,;:.-|/")
        if not cleaned:
            continue
        key = normalize(cleaned)
        if not key or key in mention_keys or _is_noise_line(cleaned):
            continue
        if venue and key == normalize(venue):
            continue  # the venue already has its own field
        if len(cleaned.split()) < 2:
            continue
        leftovers.append(cleaned)
        if len(leftovers) == 2:
            break
    if not leftovers:
        return None
    return " / ".join(leftovers)[:300]


#: Warning preface used when the deterministic parser is the one that ran.
_WARN_NOT_CONFIGURED_FALLBACK_HEADLINE = (
    "Used the deterministic offline parser instead of Gemini. Review every field before saving."
)


def parse_fallback(
    raw_text: str,
    reference: datetime | None,
    roster: Sequence[RosterEntry] | None,
    settings: "Settings" | None = None,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Deterministic chat parser — no network, no LLM.

    Always returns ``degraded=True`` with a warning (that is its contract role).
    Returns ``([], True, warning)`` only when the text has neither a date nor a
    clock time; a date without a time assumes an evening session
    (``DEFAULT_START_HOUR``) and a time without a date uses the reference day.
    """

    timezone_name = getattr(settings, "DEFAULT_TIMEZONE", None) if settings else None
    tz = _tz(timezone_name or "Asia/Manila")
    reference_local = _local_reference(reference, tz)
    text = _prepare_text(raw_text or "")

    if not text:
        return [], True, "There was no chat text to parse."

    lines = _segments(text)

    # 0) A full ISO datetime carrying an explicit UTC offset wins outright.
    absolute_start: datetime | None = None
    iso_match = _ISO_DATETIME_RE.search(text)
    if iso_match is not None:
        try:
            parsed = dateutil_parser.parse(iso_match.group(0))
        except (ValueError, OverflowError):
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            absolute_start = parsed

    # 1) Dates first, so "2024-11-12" cannot be mistaken for an 11:00-12:00 range.
    date_hit = _find_date(text, reference_local)
    remaining = _strip_spans(text, [date_hit.span]) if date_hit else text
    if absolute_start is not None and iso_match is not None:
        remaining = _strip_spans(remaining, [iso_match.span()])

    # 2) Clock times.
    clock_hit = None if absolute_start is not None else _find_clock(remaining)
    if clock_hit:
        remaining = _strip_spans(remaining, clock_hit.spans)

    if absolute_start is None and date_hit is None and clock_hit is None:
        return [], True, _WARN_NOT_CONFIGURED_FALLBACK_HEADLINE + _WARN_NO_TIME

    # 3) Court label, then venue (a venue never contains its court label).
    court_label, court_spans = _find_court(remaining)
    if court_spans:
        remaining = _strip_spans(remaining, court_spans)
    venue, venue_spans = _find_venue(remaining)
    if venue_spans:
        remaining = _strip_spans(remaining, venue_spans)

    # 4) Mentions from the fully scrubbed text.
    roster_list = list(roster or [])
    mentions, mentions_consumed = _find_mentions(remaining, roster_list)

    # 5) Assemble start/end.
    if date_hit is not None:
        day = date_hit.value
        date_source = date_hit.source
    else:
        day = reference_local.date()
        date_source = "default"

    start_time = clock_hit.start if clock_hit else time(DEFAULT_START_HOUR, 0)
    start_at = absolute_start or datetime.combine(day, start_time, tzinfo=tz)

    if absolute_start is not None:
        end_at = start_at + DEFAULT_DURATION
    elif clock_hit is not None and clock_hit.end is not None:
        end_at = datetime.combine(day, clock_hit.end, tzinfo=tz)
        if end_at <= start_at:
            rolled = end_at + timedelta(hours=12)
            if rolled > start_at:
                end_at = rolled
            else:
                end_at = end_at + timedelta(days=1)
            if end_at <= start_at:
                end_at = start_at + DEFAULT_DURATION
    else:
        end_at = start_at + DEFAULT_DURATION

    # A session in the past is almost certainly next week (weekday mentions) or
    # the next day (relative words / defaulted date).
    if start_at <= reference_local:
        if date_source == "weekday":
            start_at += timedelta(days=7)
            end_at += timedelta(days=7)
        elif date_source in {"relative", "default"}:
            start_at += timedelta(days=1)
            end_at += timedelta(days=1)

    title, title_consumed = _title_from_lines(
        lines,
        reference_local=reference_local,
        mentions=mentions,
        roster=roster_list,
        venue=venue,
        start_at=start_at,
    )

    notes = _notes_from_lines(
        lines,
        reference_local=reference_local,
        consumed=set(title_consumed) | mentions_consumed,
        mentions=mentions,
        roster=roster_list,
        venue=venue,
    )

    draft = {
        "id": "draft-1",
        "title": title,
        "venue": venue,
        "court_label": court_label,
        "start_at": start_at.isoformat(),
        "end_at": end_at.isoformat(),
        "notes": notes,
        "attendees": build_attendees(mentions, roster_list),
    }
    return [draft], True, _WARN_NOT_CONFIGURED_FALLBACK_HEADLINE


# ---------------------------------------------------------------------------
# Gemini path
# ---------------------------------------------------------------------------

_GEMINI_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "sessions": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING"},
                    "venue": {"type": "STRING"},
                    "court_label": {"type": "STRING"},
                    "start_at": {"type": "STRING"},
                    "end_at": {"type": "STRING"},
                    "notes": {"type": "STRING"},
                    "mentions": {"type": "ARRAY", "items": {"type": "STRING"}},
                },
                "required": ["title", "start_at", "end_at", "mentions"],
            },
        }
    },
    "required": ["sessions"],
}


def _gemini_prompt(raw_text: str, reference_local: datetime, tz: tzinfo) -> str:
    timezone_name = getattr(tz, "key", None) or str(tz)
    return (
        "You extract pickleball session details from messy Messenger group-chat text.\n"
        "\n"
        f"REFERENCE MOMENT (the moment the chat text was written/pasted): {reference_local.isoformat()}\n"
        f"ASSUMED TIMEZONE: {timezone_name}\n"
        "\n"
        "Rules:\n"
        "1. Return one entry in `sessions` per pickleball session mentioned.\n"
        "2. Resolve every relative date (today, tonight, tomorrow, next Tuesday, this Friday) "
        "against the REFERENCE MOMENT, not against any other date.\n"
        f"3. Emit `start_at` and `end_at` as ISO 8601 datetimes WITH an explicit UTC offset, "
        f"using {timezone_name} when no timezone is stated.\n"
        f"4. If the text gives a start time but no end time, assume a {DEFAULT_DURATION_HOURS}-hour "
        "session.\n"
        "5. `venue` is the place name (e.g. 'Paseo Verde Courts'); `court_label` is the specific "
        "court (e.g. 'Court 3', 'Courts 2 & 3'). Use an empty string when the text does not say.\n"
        "6. `mentions` lists the people mentioned, exactly as written, one per string, without a "
        "leading '@'. Never put venue names, court labels or filler words in `mentions`.\n"
        "7. `notes` carries any other useful instruction from the chat (fees, bring water, "
        "substitute players) or an empty string.\n"
        "8. `title` is a short human title, e.g. 'Tuesday Night Pickleball'.\n"
        "\n"
        "CHAT TEXT:\n"
        f"\"\"\"\n{raw_text.strip()}\n\"\"\"\n"
    )


def _gemini_endpoint(settings: "Settings") -> str:
    base = (
        getattr(settings, "GEMINI_BASE_URL", None)
        or getattr(settings, "GEMINI_BASE", None)
        or GEMINI_BASE_URL
    )
    model = getattr(settings, "GEMINI_MODEL", "gemini-2.0-flash") or "gemini-2.0-flash"
    api_key = getattr(settings, "GEMINI_API_KEY", "") or ""
    return f"{str(base).rstrip('/')}/v1beta/models/{model}:generateContent?key={api_key}"


def _gemini_payload(raw_text: str, reference_local: datetime, tz: tzinfo) -> dict[str, Any]:
    return {
        "contents": [
            {"role": "user", "parts": [{"text": _gemini_prompt(raw_text, reference_local, tz)}]}
        ],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
            "responseSchema": _GEMINI_RESPONSE_SCHEMA,
        },
    }


def _retry_after_seconds(response: httpx.Response) -> float:
    """Parse ``Retry-After`` (seconds form only), capped so a request never stalls."""

    raw = (response.headers or {}).get("retry-after") or ""
    try:
        seconds = float(str(raw).strip())
    except (TypeError, ValueError):
        seconds = RATE_LIMIT_SLEEP_SECONDS
    return max(0.0, min(seconds, RATE_LIMIT_MAX_SLEEP_SECONDS))


async def _request_gemini(payload: dict[str, Any], settings: "Settings") -> httpx.Response:
    """Single HTTP POST to Gemini (separate function so tests can monkeypatch it)."""

    url = _gemini_endpoint(settings)
    async with httpx.AsyncClient(timeout=GEMINI_TIMEOUT_SECONDS) as client:
        return await client.post(url, json=payload)


def _extract_json_object(raw: str) -> dict[str, Any]:
    """Parse a JSON object from a model response, tolerating code fences."""

    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise _GeminiError("response was not JSON")
        try:
            parsed = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:  # pragma: no cover - defensive
            raise _GeminiError(f"response was not JSON ({exc})") from exc
    if not isinstance(parsed, dict):
        raise _GeminiError("response JSON was not an object")
    return parsed


def _response_text(data: dict[str, Any]) -> str:
    """Pull the concatenated text parts out of a ``generateContent`` response."""

    candidates = data.get("candidates") or []
    if not candidates:
        # A prompt blocked by safety filters has no candidates.
        feedback = data.get("promptFeedback") or {}
        reason = feedback.get("blockReason") or "no candidates returned"
        raise _GeminiError(f"Gemini returned no candidates ({reason})")
    first = candidates[0] or {}
    parts = ((first.get("content") or {}).get("parts")) or []
    chunks = [part.get("text") for part in parts if isinstance(part, dict) and part.get("text")]
    if not chunks:
        finish = first.get("finishReason") or "unknown"
        raise _GeminiError(f"Gemini returned no text (finishReason={finish})")
    return "".join(chunks)


async def _call_gemini(
    raw_text: str,
    reference_local: datetime,
    tz: tzinfo,
    settings: "Settings",
) -> list[dict[str, Any]]:
    """Call Gemini and return the raw ``sessions`` list; ``_GeminiError`` on failure."""

    payload = _gemini_payload(raw_text, reference_local, tz)
    response: httpx.Response | None = None

    try:
        response = await _request_gemini(payload, settings)
        if response.status_code == 429:
            await asyncio.sleep(_retry_after_seconds(response))
            response = await _request_gemini(payload, settings)
    except httpx.HTTPError as exc:
        raise _GeminiError(f"network error: {exc.__class__.__name__}") from exc

    if response is None:  # pragma: no cover - defensive
        raise _GeminiError("no response from Gemini")

    if response.status_code == 429:
        raise _GeminiError("rate limited", rate_limited=True)
    if response.status_code >= 400:
        detail = ""
        try:
            body = response.json()
            detail = str((body.get("error") or {}).get("message") or "")[:160]
        except (ValueError, AttributeError):
            detail = ""
        raise _GeminiError(f"HTTP {response.status_code}{': ' + detail if detail else ''}")

    try:
        body = response.json()
    except ValueError as exc:
        raise _GeminiError("response body was not JSON") from exc
    if not isinstance(body, dict):
        raise _GeminiError("response body was not a JSON object")

    data = _extract_json_object(_response_text(body))
    sessions = data.get("sessions")
    if sessions is None:
        raise _GeminiError("response JSON had no 'sessions' key")
    if not isinstance(sessions, list):
        raise _GeminiError("'sessions' was not a list")
    return sessions


def _coerce_datetime(value: Any, tz: tzinfo) -> datetime | None:
    """Coerce a model-supplied ``start_at``/``end_at`` into an aware datetime."""

    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = dateutil_parser.parse(value.strip())
        except (ValueError, OverflowError, TypeError):
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz)


def _mentions_from_gemini(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return _split_mention_list(value)
    mentions: list[str] = []
    for item in value:
        if isinstance(item, str):
            cleaned = _clean_mention(item)
        elif isinstance(item, Mapping):
            cleaned = _clean_mention(str(item.get("mention") or item.get("name") or ""))
        else:
            cleaned = ""
        if cleaned:
            mentions.append(cleaned)
    return mentions


def _normalize_gemini_sessions(
    sessions: Sequence[Any],
    *,
    reference_local: datetime,
    tz: tzinfo,
    roster: Sequence[RosterEntry] | None,
) -> list[dict[str, Any]]:
    """Turn Gemini sessions into contract drafts, dropping unusable entries."""

    drafts: list[dict[str, Any]] = []
    for item in sessions:
        if not isinstance(item, Mapping):
            continue
        start_at = _coerce_datetime(item.get("start_at") or item.get("start"), tz)
        if start_at is None:
            continue
        end_at = _coerce_datetime(item.get("end_at") or item.get("end"), tz)
        if end_at is None or end_at <= start_at:
            end_at = start_at + DEFAULT_DURATION
        title = _clean_phrase(item.get("title"), limit=120) or _default_title(start_at)
        venue = _clean_phrase(item.get("venue"), limit=80)
        court_label = _clean_phrase(item.get("court_label"), limit=60)
        notes_value = _clean_phrase(item.get("notes"), limit=300)
        attendees = build_attendees(_mentions_from_gemini(item.get("mentions")), roster)
        drafts.append(
            {
                "id": f"draft-{len(drafts) + 1}",
                "title": title,
                "venue": venue,
                "court_label": court_label,
                "start_at": start_at.isoformat(),
                "end_at": end_at.isoformat(),
                "notes": notes_value or None,
                "attendees": attendees,
            }
        )
    return drafts


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


async def parse_schedule(
    raw_text: str,
    reference: datetime,
    roster: list[RosterEntry],
    settings: "Settings",
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Parse chat text into session drafts.

    Returns ``(drafts, degraded, warning)`` exactly as documented in CONTRACT §5
    and §4.4. Gemini is used when configured; any failure degrades to
    :func:`parse_fallback` with ``degraded=True`` and an actionable ``warning``.
    """

    text = (raw_text or "").strip()
    if not text:
        return [], False, None

    timezone_name = getattr(settings, "DEFAULT_TIMEZONE", None) if settings else None
    tz = _tz(timezone_name or "Asia/Manila")
    reference_local = _local_reference(reference, tz)

    configured = bool(getattr(settings, "GEMINI_API_KEY", "")) if settings else False
    if not configured:
        drafts, _degraded, _warning = parse_fallback(raw_text, reference, roster, settings)
        warning = _WARN_NOT_CONFIGURED
        if not drafts:
            warning += _WARN_NO_TIME
        return drafts, True, warning

    try:
        sessions = await _call_gemini(text, reference_local, tz, settings)
    except _GeminiError as exc:
        if exc.rate_limited:
            reason = _WARN_RATE_LIMITED
        else:
            reason = _WARN_UPSTREAM.format(error=str(exc) or "unknown error")
        drafts, _degraded, fallback_warning = parse_fallback(raw_text, reference, roster, settings)
        warning = reason
        if not drafts:
            warning += _WARN_NO_TIME
        elif fallback_warning and "could not find" in fallback_warning:
            warning += _WARN_NO_TIME
        return drafts, True, warning

    drafts = _normalize_gemini_sessions(
        sessions, reference_local=reference_local, tz=tz, roster=roster
    )
    if drafts:
        return drafts, False, None

    # Gemini answered but produced nothing usable: never return [] undegraded.
    drafts, _degraded, _warning = parse_fallback(raw_text, reference, roster, settings)
    warning = _WARN_EMPTY
    if not drafts:
        warning += _WARN_NO_TIME
    return drafts, True, warning
