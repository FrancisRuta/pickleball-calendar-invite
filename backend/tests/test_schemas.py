"""Schema-level contract tests (``app.schemas``).

Two behaviours deviate from a naive reading of CONTRACT §4 and are covered here
deliberately (they are documented in the modules, not bugs):

1. ``DraftSession`` repairs instead of rejecting: a naive timestamp is attached to
   ``DEFAULT_TIMEZONE`` and an inverted range is swapped, because a draft is a
   review surface fed by an LLM/regex fallback.
2. ``SessionCreate`` / ``SessionUpdate`` are strict: naive datetimes and inverted
   ranges are ``422``s, because those payloads are writes.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.models import Player, PlayerAlias
from app.schemas import (
    AliasCreate,
    DraftSession,
    MentionMatch,
    ParseRequest,
    PlayerCreate,
    PlayerOut,
    SessionCreate,
    SessionOut,
    SessionUpdate,
)

MANILA = timezone(timedelta(hours=8))
START = datetime(2024, 11, 12, 19, 0, tzinfo=MANILA)
END = datetime(2024, 11, 12, 21, 0, tzinfo=MANILA)


# ---------------------------------------------------------------------------
# PlayerOut
# ---------------------------------------------------------------------------


def test_player_out_serializes_orm_alias_rows_as_sorted_display_forms() -> None:
    now = datetime.now(timezone.utc)
    player = Player(
        id=uuid.uuid4(),
        display_name="Lina Reyes",
        email="lina@example.com",
        timezone="Asia/Manila",
        created_at=now,
    )
    player.aliases = [
        PlayerAlias(alias="zz", display_alias="ZZ"),
        PlayerAlias(alias="lin", display_alias="Lin"),
        PlayerAlias(alias="l r", display_alias="L.R."),
    ]

    out = PlayerOut.model_validate(player)

    # display forms (as typed), not the normalized keys
    assert out.aliases == ["L.R.", "Lin", "ZZ"]


def test_player_out_accepts_plain_string_aliases() -> None:
    out = PlayerOut.model_validate(
        {
            "id": str(uuid.uuid4()),
            "display_name": "Mark Cruz",
            "email": "mark@example.com",
            "timezone": "Asia/Manila",
            "aliases": ["macky", "Mac"],
            "created_at": datetime.now(timezone.utc),
        }
    )

    # display forms preserved as typed, sorted case-insensitively
    assert out.aliases == ["Mac", "macky"]


def test_player_out_coerces_naive_created_at_to_default_timezone() -> None:
    out = PlayerOut.model_validate(
        {
            "id": str(uuid.uuid4()),
            "display_name": "Mark Cruz",
            "email": "mark@example.com",
            "timezone": "Asia/Manila",
            "aliases": [],
            "created_at": datetime(2024, 11, 5, 2, 11),  # naive, as SQLite returns it
        }
    )

    assert out.created_at.tzinfo is not None
    assert out.created_at.utcoffset() == timedelta(hours=8)


def test_player_create_strips_whitespace_and_defaults_timezone() -> None:
    created = PlayerCreate(display_name="  Lina Reyes  ", email="  lina@example.com ")

    assert created.display_name == "Lina Reyes"
    assert created.email == "lina@example.com"
    assert created.timezone == "Asia/Manila"


@pytest.mark.parametrize("payload", [{"display_name": "", "email": "a@b.c"}, {"display_name": "x", "email": ""}])
def test_player_create_rejects_empty_required_fields(payload: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        PlayerCreate(**payload)


def test_alias_create_rejects_blank_alias() -> None:
    with pytest.raises(ValidationError):
        AliasCreate(alias="   ")


# ---------------------------------------------------------------------------
# SessionCreate — strict writes
# ---------------------------------------------------------------------------


def test_session_create_accepts_tz_aware_range() -> None:
    payload = {"title": " Tuesday Night Pickleball ", "start_at": START, "end_at": END}

    created = SessionCreate(**payload)

    assert created.title == "Tuesday Night Pickleball"
    assert created.start_at == START
    assert created.end_at == END


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (datetime(2024, 11, 12, 19, 0), END),  # naive start
        (START, datetime(2024, 11, 12, 21, 0)),  # naive end
        (datetime(2024, 11, 12, 19, 0), datetime(2024, 11, 12, 21, 0)),  # both naive
    ],
)
def test_session_create_rejects_naive_datetimes(start: datetime, end: datetime) -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        SessionCreate(title="Pickleball", start_at=start, end_at=end)


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (END, START),  # inverted
        (START, START),  # zero length
    ],
)
def test_session_create_rejects_non_increasing_range(start: datetime, end: datetime) -> None:
    with pytest.raises(ValidationError):
        SessionCreate(title="Pickleball", start_at=start, end_at=end)


def test_session_create_cleans_attendee_emails() -> None:
    created = SessionCreate(
        title="Pickleball",
        start_at=START,
        end_at=END,
        attendee_emails=[" lina@example.com ", "", "mark@example.com"],
    )

    assert created.attendee_emails == ["lina@example.com", "mark@example.com"]


# ---------------------------------------------------------------------------
# SessionUpdate — optional, strict when supplied
# ---------------------------------------------------------------------------


def test_session_update_allows_a_single_field() -> None:
    update = SessionUpdate(title="Renamed")

    assert update.title == "Renamed"
    assert update.start_at is None
    assert update.status is None


def test_session_update_accepts_single_boundary_without_ordering_check() -> None:
    # Only one end supplied → the router compares against the stored row.
    assert SessionUpdate(start_at=START).end_at is None


def test_session_update_rejects_naive_datetime() -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        SessionUpdate(start_at=datetime(2024, 11, 12, 19, 0))


def test_session_update_rejects_inverted_range_when_both_given() -> None:
    with pytest.raises(ValidationError):
        SessionUpdate(start_at=END, end_at=START)


@pytest.mark.parametrize("status", ["confirmed", "cancelled"])
def test_session_update_accepts_contract_statuses(status: str) -> None:
    assert SessionUpdate(status=status).status == status


def test_session_update_rejects_unknown_status() -> None:
    with pytest.raises(ValidationError):
        SessionUpdate(status="deleted")


# ---------------------------------------------------------------------------
# DraftSession — repairing behaviour
# ---------------------------------------------------------------------------


def test_draft_session_swaps_inverted_range_instead_of_rejecting() -> None:
    draft = DraftSession(id="draft-1", title="Pickleball", start_at=END, end_at=START)

    assert draft.start_at == START
    assert draft.end_at == END


def test_draft_session_coerces_naive_timestamps_to_default_timezone() -> None:
    draft = DraftSession(
        id="draft-1",
        title="Pickleball",
        start_at=datetime(2024, 11, 12, 19, 0),
        end_at=datetime(2024, 11, 12, 21, 0),
    )

    assert draft.start_at.utcoffset() == timedelta(hours=8)
    assert draft.end_at.utcoffset() == timedelta(hours=8)


def test_draft_session_never_requires_attendees() -> None:
    draft = DraftSession(id="draft-1", title="Pickleball", start_at=START, end_at=END)

    assert draft.attendees == []
    assert draft.notes is None


def test_mention_match_rejects_out_of_range_confidence() -> None:
    with pytest.raises(ValidationError):
        MentionMatch(mention="lina", match_type="exact", confidence=1.5)


def test_mention_match_defaults_are_contract_shaped() -> None:
    match = MentionMatch(mention="lina", match_type="unresolved")

    assert match.player is None
    assert match.suggestions == []
    assert match.confidence == 0.0
    assert match.save_alias is False


# ---------------------------------------------------------------------------
# ParseRequest / SessionOut
# ---------------------------------------------------------------------------


def test_parse_request_requires_aware_reference() -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        ParseRequest(raw_text="pickleball tomorrow 7pm", reference_iso=datetime(2024, 11, 5, 10, 0))

    parsed = ParseRequest(raw_text="pickleball tomorrow 7pm", reference_iso=START)
    assert parsed.reference_iso == START


def test_parse_request_rejects_blank_text() -> None:
    with pytest.raises(ValidationError):
        ParseRequest(raw_text="", reference_iso=START)


def test_session_out_coerces_naive_sqlite_timestamps() -> None:
    now = datetime.now(timezone.utc)
    out = SessionOut.model_validate(
        {
            "id": str(uuid.uuid4()),
            "title": "Pickleball",
            "venue": "",
            "court_label": "",
            "start_at": datetime(2024, 11, 12, 19, 0),
            "end_at": datetime(2024, 11, 12, 21, 0),
            "attendee_emails": [],
            "attendees": [],
            "status": "confirmed",
            "google_event_id": None,
            "created_at": now,
            "updated_at": now,
        }
    )

    assert out.start_at.utcoffset() == timedelta(hours=8)
    assert out.status == "confirmed"
    assert out.google_event_id is None
