"""Chat-parser and ``POST /api/sessions/parse`` contract tests.

CONTRACT §4.4 / §5. Two layers are covered:

* the router, with ``app.routers.sessions.parse_schedule`` stubbed to return an
  LLM-shaped payload (mention expansion happens in the router);
* the real parser in :mod:`app.services.chat_parser`, exercising Gemini success,
  the ``429`` degradation path and the deterministic regex fallback.

No network: Gemini is always monkeypatched.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.services import chat_parser
from app.services.alias_resolution import build_roster
from app.services.chat_parser import parse_fallback, parse_schedule

MANILA = timezone(timedelta(hours=8))
REFERENCE = datetime(2024, 11, 5, 10, 0, tzinfo=MANILA)
REFERENCE_ISO = REFERENCE.isoformat()

ROSTER_PAYLOADS = [
    {"id": 1, "display_name": "Lina Reyes", "email": "lina@example.com", "aliases": ["lin"]},
    {"id": 2, "display_name": "Mark Cruz", "email": "mark@example.com", "aliases": ["macky"]},
]


# ---------------------------------------------------------------------------
# Router with a stubbed LLM payload
# ---------------------------------------------------------------------------


@pytest.fixture
def stubbed_parse(monkeypatch: pytest.MonkeyPatch):
    """Install a fake ``parse_schedule`` returning the given drafts."""

    def install(drafts: list[dict], degraded: bool = False, warning: str | None = None):
        async def fake_parse(raw_text, reference, roster, settings):
            return drafts, degraded, warning

        monkeypatch.setattr("app.routers.sessions.parse_schedule", fake_parse)

    return install


async def test_parse_expands_mentions_into_contract_matches(
    auth_client: httpx.AsyncClient, player_factory, stubbed_parse
) -> None:
    await player_factory(display_name="Lina Reyes", email="lina@example.com", aliases=("lin",))
    await player_factory(display_name="Mark Cruz", email="mark@example.com", aliases=("macky",))

    stubbed_parse(
        [
            {
                "id": "draft-1",
                "title": "Tuesday Night Pickleball",
                "venue": "Paseo Verde Courts",
                "court_label": "Court 3",
                "start_at": "2024-11-12T19:00:00+08:00",
                "end_at": "2024-11-12T21:00:00+08:00",
                "notes": "Bring extra balls",
                "mentions": ["lin", "Macki", "juan", "court"],
            }
        ]
    )

    response = await auth_client.post(
        "/api/sessions/parse", json={"raw_text": "chat text", "reference_iso": REFERENCE_ISO}
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["degraded"] is False
    assert payload["warning"] is None
    assert len(payload["drafts"]) == 1

    draft = payload["drafts"][0]
    assert draft["id"] == "draft-1"
    assert draft["title"] == "Tuesday Night Pickleball"
    assert draft["venue"] == "Paseo Verde Courts"
    assert draft["court_label"] == "Court 3"
    assert draft["notes"] == "Bring extra balls"
    assert draft["start_at"].startswith("2024-11-12T19:00:00")
    assert draft["end_at"].startswith("2024-11-12T21:00:00")

    matches = {match["mention"]: match for match in draft["attendees"]}
    assert matches["lin"]["match_type"] == "exact"
    assert matches["lin"]["player"]["email"] == "lina@example.com"
    assert matches["lin"]["confidence"] == pytest.approx(1.0)
    assert matches["Macki"]["match_type"] == "suggested"
    assert matches["Macki"]["player"]["email"] == "mark@example.com"
    assert 0.0 < matches["Macki"]["confidence"] < 1.0
    assert len(matches["Macki"]["suggestions"]) >= 1
    assert matches["juan"]["match_type"] == "unresolved"
    assert matches["juan"]["player"] is None
    assert matches["juan"]["confidence"] == 0.0
    assert matches["court"]["match_type"] == "skipped"


async def test_parse_suggestions_are_capped_at_three(
    auth_client: httpx.AsyncClient, player_factory, stubbed_parse
) -> None:
    for index, name in enumerate(["Lina Reyes", "Lino Bautista", "Linda Cruz", "Lin Manuel"], start=1):
        await player_factory(display_name=name, email=f"player{index}@example.com")

    stubbed_parse(
        [
            {
                "id": "draft-1",
                "title": "Pickleball",
                "start_at": "2024-11-12T19:00:00+08:00",
                "end_at": "2024-11-12T21:00:00+08:00",
                "mentions": ["lina"],
            }
        ]
    )

    response = await auth_client.post(
        "/api/sessions/parse", json={"raw_text": "x", "reference_iso": REFERENCE_ISO}
    )

    match = response.json()["drafts"][0]["attendees"][0]
    assert len(match["suggestions"]) <= 3


async def test_parse_propagates_degraded_flag_and_warning(
    auth_client: httpx.AsyncClient, stubbed_parse
) -> None:
    stubbed_parse([], degraded=True, warning="Gemini rate-limited the request (HTTP 429)")

    response = await auth_client.post(
        "/api/sessions/parse", json={"raw_text": "x", "reference_iso": REFERENCE_ISO}
    )

    payload = response.json()
    assert response.status_code == 200
    assert payload["degraded"] is True
    assert "429" in payload["warning"]


async def test_parse_forces_degraded_when_llm_returns_nothing_for_text(
    auth_client: httpx.AsyncClient, stubbed_parse
) -> None:
    stubbed_parse([], degraded=False, warning=None)

    response = await auth_client.post(
        "/api/sessions/parse",
        json={"raw_text": "Pickleball tuesday 7pm", "reference_iso": REFERENCE_ISO},
    )

    payload = response.json()
    assert payload["degraded"] is True
    assert payload["warning"]


async def test_parse_survives_a_parser_exception(auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(raw_text, reference, roster, settings):
        raise RuntimeError("parser exploded")

    monkeypatch.setattr("app.routers.sessions.parse_schedule", boom)

    response = await auth_client.post(
        "/api/sessions/parse", json={"raw_text": "x", "reference_iso": REFERENCE_ISO}
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["degraded"] is True
    assert "RuntimeError" in payload["warning"]


async def test_parse_skips_blank_mentions(auth_client: httpx.AsyncClient, stubbed_parse) -> None:
    stubbed_parse(
        [
            {
                "id": "draft-1",
                "title": "Pickleball",
                "start_at": "2024-11-12T19:00:00+08:00",
                "end_at": "2024-11-12T21:00:00+08:00",
                "mentions": ["", "   "],
            }
        ]
    )

    response = await auth_client.post(
        "/api/sessions/parse", json={"raw_text": "x", "reference_iso": REFERENCE_ISO}
    )

    assert response.json()["drafts"][0]["attendees"] == []


@pytest.mark.parametrize(
    "body",
    [
        {"raw_text": "", "reference_iso": REFERENCE_ISO},
        {"raw_text": "x", "reference_iso": "2024-11-05T10:00:00"},  # naive
        {"reference_iso": REFERENCE_ISO},  # missing raw_text
    ],
)
async def test_parse_rejects_invalid_bodies(auth_client: httpx.AsyncClient, body: dict) -> None:
    response = await auth_client.post("/api/sessions/parse", json=body)

    assert response.status_code == 422


async def test_parse_requires_auth(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/sessions/parse", json={"raw_text": "x", "reference_iso": REFERENCE_ISO}
    )

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Real parser: deterministic fallback (no GEMINI_API_KEY configured)
# ---------------------------------------------------------------------------


def _roster():
    return build_roster(ROSTER_PAYLOADS)


def test_fallback_extracts_when_time_venue_and_mentions_are_present() -> None:
    drafts, degraded, warning = parse_fallback(
        "Tuesday 7pm-9pm court 3 at Paseo Verde Courts, Court 3\nPlayers: lin, macky, juan",
        REFERENCE,
        _roster(),
    )

    assert degraded is True
    assert warning
    assert len(drafts) == 1
    draft = drafts[0]
    assert draft["start_at"].startswith("2024-11-05T19:00:00")
    assert draft["end_at"].startswith("2024-11-05T21:00:00")
    assert draft["venue"] == "Paseo Verde Courts"
    assert draft["court_label"] == "Court 3"
    assert draft["title"]

    matches = {item["mention"]: item for item in draft["attendees"]}
    assert matches["lin"]["match_type"] == "exact"
    assert matches["macky"]["match_type"] == "exact"
    assert matches["juan"]["match_type"] == "unresolved"


def test_fallback_understands_month_day_and_clock_formats() -> None:
    drafts, degraded, _warning = parse_fallback(
        "Nov 12, 7:00 pm @ Paseo Verde Courts", REFERENCE, _roster()
    )

    assert degraded is True
    assert drafts
    assert drafts[0]["start_at"].startswith("2024-11-12T19:00:00")
    assert drafts[0]["venue"] == "Paseo Verde Courts"


def test_fallback_defaults_to_two_hour_duration_when_no_end_given() -> None:
    drafts, _degraded, _warning = parse_fallback("Nov 12 7pm open play", REFERENCE, _roster())

    assert drafts
    start = datetime.fromisoformat(drafts[0]["start_at"])
    end = datetime.fromisoformat(drafts[0]["end_at"])
    assert end - start == timedelta(hours=2)


def test_fallback_returns_no_draft_without_a_date_or_time() -> None:
    drafts, degraded, warning = parse_fallback("hey guys who's playing", REFERENCE, _roster())

    assert drafts == []
    assert degraded is True
    assert "could not find" in warning


def test_fallback_never_crashes_on_empty_text() -> None:
    drafts, degraded, _warning = parse_fallback("   ", REFERENCE, _roster())

    assert drafts == []
    assert degraded is True


# ---------------------------------------------------------------------------
# Real parser: degraded paths through parse_schedule
# ---------------------------------------------------------------------------


async def test_parse_schedule_without_api_key_uses_fallback(settings) -> None:
    cfg = settings(GEMINI_API_KEY="")

    drafts, degraded, warning = await parse_schedule(
        "Tuesday 7pm court 3 at Paseo Verde\nPlayers: lin, macky",
        REFERENCE,
        _roster(),
        cfg,
    )

    assert degraded is True
    assert "gemini" in warning.lower()
    assert "review every field" in warning.lower()
    assert len(drafts) == 1
    assert drafts[0]["start_at"]
    assert drafts[0]["venue"] == "Paseo Verde"


async def test_parse_schedule_degrades_on_rate_limit(
    settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = settings(GEMINI_API_KEY="test-key")

    async def rate_limited(raw_text, reference_local, tz, settings_):
        raise chat_parser._GeminiError("rate limited", rate_limited=True)

    monkeypatch.setattr(chat_parser, "_call_gemini", rate_limited)

    drafts, degraded, warning = await parse_schedule(
        "Tuesday 7pm court 3 at Paseo Verde", REFERENCE, _roster(), cfg
    )

    assert degraded is True
    assert "429" in warning
    assert drafts, "the fallback must still produce a draft for recognisable text"


async def test_parse_schedule_degrades_on_upstream_error(
    settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = settings(GEMINI_API_KEY="test-key")

    async def failing(raw_text, reference_local, tz, settings_):
        raise chat_parser._GeminiError("HTTP 500")

    monkeypatch.setattr(chat_parser, "_call_gemini", failing)

    drafts, degraded, warning = await parse_schedule(
        "Nov 12 7pm at Paseo Verde Courts", REFERENCE, _roster(), cfg
    )

    assert degraded is True
    assert "HTTP 500" in warning
    assert drafts


async def test_parse_schedule_uses_llm_payload_when_available(
    settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = settings(GEMINI_API_KEY="test-key")

    async def gemini_ok(raw_text, reference_local, tz, settings_):
        return [
            {
                "title": "Tuesday Night Pickleball",
                "venue": "Paseo Verde Courts",
                "court_label": "Court 3",
                "start_at": "2024-11-12T19:00:00+08:00",
                "end_at": "2024-11-12T21:00:00+08:00",
                "notes": "Bring extra balls",
                "mentions": ["lin", "juan"],
            }
        ]

    monkeypatch.setattr(chat_parser, "_call_gemini", gemini_ok)

    drafts, degraded, warning = await parse_schedule(
        "any chat text", REFERENCE, _roster(), cfg
    )

    assert degraded is False
    assert warning is None
    assert len(drafts) == 1
    draft = drafts[0]
    assert draft["title"] == "Tuesday Night Pickleball"
    assert draft["venue"] == "Paseo Verde Courts"
    assert draft["notes"] == "Bring extra balls"
    match_types = [item["match_type"] for item in draft["attendees"]]
    assert match_types == ["exact", "unresolved"]


async def test_parse_schedule_degrades_when_llm_returns_nothing_usable(
    settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = settings(GEMINI_API_KEY="test-key")

    async def gemini_empty(raw_text, reference_local, tz, settings_):
        return []

    monkeypatch.setattr(chat_parser, "_call_gemini", gemini_empty)

    drafts, degraded, warning = await parse_schedule(
        "Nov 12 7pm at Paseo Verde Courts", REFERENCE, _roster(), cfg
    )

    assert degraded is True
    assert warning
    assert drafts, "empty LLM output must fall back, never degrade to no drafts"


async def test_parse_schedule_returns_empty_only_for_empty_text(settings) -> None:
    cfg = settings(GEMINI_API_KEY="")

    drafts, degraded, warning = await parse_schedule("   ", REFERENCE, _roster(), cfg)

    assert drafts == []
    assert degraded is False
    assert warning is None


# ---------------------------------------------------------------------------
# Router + real parser (no stubs): the degraded fallback end to end
# ---------------------------------------------------------------------------


async def test_parse_endpoint_uses_real_fallback_when_gemini_unconfigured(
    auth_client: httpx.AsyncClient, settings, player_factory
) -> None:
    settings(GEMINI_API_KEY="")
    await player_factory(display_name="Lina Reyes", email="lina@example.com", aliases=("lin",))
    await player_factory(display_name="Mark Cruz", email="mark@example.com", aliases=("macky",))

    response = await auth_client.post(
        "/api/sessions/parse",
        json={
            "raw_text": "Tuesday 7pm-9pm @ Paseo Verde Courts, Court 3\nPlayers: lin, macky, juan",
            "reference_iso": REFERENCE_ISO,
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["degraded"] is True
    assert payload["warning"]
    assert len(payload["drafts"]) == 1

    draft = payload["drafts"][0]
    assert draft["start_at"].startswith("2024-11-05T19:00:00")
    assert draft["venue"] == "Paseo Verde Courts"
    assert draft["court_label"] == "Court 3"
    matches = {match["mention"]: match for match in draft["attendees"]}
    assert matches["lin"]["player"]["email"] == "lina@example.com"
    assert matches["macky"]["player"]["email"] == "mark@example.com"
    assert matches["juan"]["match_type"] == "unresolved"


# ---------------------------------------------------------------------------
# Prose-introduced mention lists ("Who's in: lina, mark") — t5 follow-up
# ---------------------------------------------------------------------------


def test_fallback_reads_mentions_introduced_by_prose() -> None:
    drafts, degraded, _warning = parse_fallback(
        "Pickleball this Tuesday 7pm-9pm at Paseo Verde Courts, Court 3\nWho's in: lina, mark",
        REFERENCE,
        _roster(),
    )

    assert degraded is True
    assert drafts, "prose lead-ins must not swallow the mention list"
    draft = drafts[0]
    matches = {item["mention"]: item for item in draft["attendees"]}
    assert set(matches) == {"lina", "mark"}
    # display-name / email-local hits are exact and offer to remember the spelling
    assert all(item["match_type"] == "exact" for item in matches.values())
    assert matches["lina"]["display_name"] == "Lina Reyes"


def test_fallback_reads_question_form_and_plus_and_separators() -> None:
    drafts, _degraded, _warning = parse_fallback(
        "Nov 12 7pm @ Paseo Verde\nWho's in? lina + macky and juan",
        REFERENCE,
        _roster(),
    )

    assert drafts
    matches = {item["mention"]: item for item in drafts[0]["attendees"]}
    assert set(matches) == {"lina", "macky", "juan"}
    assert matches["macky"]["match_type"] == "exact"
    assert matches["juan"]["match_type"] == "unresolved"
