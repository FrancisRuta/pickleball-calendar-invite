"""Unit tests for :mod:`app.services.alias_resolution`.

CONTRACT §5 freezes this module's behaviour: callers (``chat_parser``,
``routers/sessions``) derive ``match_type`` from :func:`classify` and must check
:func:`is_skippable` first. These tests pin that contract down so the service
modules can rely on it.
"""

from __future__ import annotations

import uuid

import pytest

from app.models import Player, PlayerAlias
from app.services.alias_resolution import (
    EXACT_SCORE,
    FUZZY_CUTOFF,
    SKIP_WORDS,
    Candidate,
    RosterEntry,
    build_roster,
    classify,
    is_skippable,
    normalize,
    resolve_mention,
)


# ---------------------------------------------------------------------------
# normalize
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Lina", "lina"),
        ("  LiNa  ", "lina"),
        ("@Lina_R.", "lina r"),
        ("(lin)", "lin"),
        ("Lina   Reyes", "lina reyes"),
        ("lina-reyes", "lina reyes"),
        ("", ""),
        (None, ""),
        ("Court 3!", "court 3"),
        # non-ASCII letters are folded to separators (a documented limitation)
        ("MÜLLER", "m ller"),
    ],
)
def test_normalize(raw: str | None, expected: str) -> None:
    assert normalize(raw) == expected


# ---------------------------------------------------------------------------
# Roster building
# ---------------------------------------------------------------------------


def _roster(*, aliases: tuple[str, ...] = ("lina", "lin")) -> list[RosterEntry]:
    return [
        RosterEntry(
            player_id=uuid.uuid4(),
            display_name="Lina Reyes",
            email="lina@example.com",
            aliases=aliases,
        ),
        RosterEntry(
            player_id=uuid.uuid4(),
            display_name="Mark Cruz",
            email="mark@example.com",
            aliases=("macky",),
        ),
        RosterEntry(
            player_id=uuid.uuid4(),
            display_name="Lino Bautista",
            email="lino@example.com",
            aliases=(),
        ),
    ]


def test_build_roster_from_orm_players_uses_display_aliases() -> None:
    player = Player(id=uuid.uuid4(), display_name="Lina Reyes", email="lina@example.com")
    player.aliases = [
        PlayerAlias(alias="lin", display_alias="Lin"),
        PlayerAlias(alias="l r", display_alias="L.R."),
    ]

    roster = build_roster([player])

    assert len(roster) == 1
    entry = roster[0]
    assert entry.player_id == player.id
    assert entry.display_name == "Lina Reyes"
    assert entry.email == "lina@example.com"
    # display forms, not normalized keys, are what the roster carries
    assert entry.aliases == ("Lin", "L.R.")


def test_build_roster_accepts_api_dicts_and_plain_string_aliases() -> None:
    roster = build_roster(
        [
            {
                "id": "8f1c",
                "display_name": "Lina Reyes",
                "email": "lina@example.com",
                "aliases": ["lin", "L.R."],
            }
        ]
    )

    assert roster[0].player_id == "8f1c"
    assert roster[0].aliases == ("lin", "L.R.")


def test_build_roster_skips_entries_without_an_id() -> None:
    assert build_roster([{"display_name": "Ghost", "email": "ghost@example.com"}]) == []


def test_roster_entry_all_keys_cover_display_name_aliases_and_email_local() -> None:
    entry = _roster(aliases=("lin", "L.R."))[0]
    keys = {key for key, _source in entry.all_keys()}

    assert {"lina reyes", "lin", "l r", "lina"} <= keys


# ---------------------------------------------------------------------------
# resolve_mention — exact / fuzzy / unresolved
# ---------------------------------------------------------------------------


def test_exact_alias_match_scores_one_and_classifies_exact() -> None:
    candidates = resolve_mention("LINA", _roster())

    assert candidates, "exact alias hit must produce a candidate"
    best = candidates[0]
    assert best.display_name == "Lina Reyes"
    assert best.score == EXACT_SCORE
    assert classify(candidates) == "exact"


def test_exact_display_name_match_is_punctuation_insensitive() -> None:
    candidates = resolve_mention("lina   reyes!", _roster())

    assert candidates and candidates[0].score == EXACT_SCORE
    assert candidates[0].matched_on == "display_name"


def test_exact_email_local_part_match() -> None:
    roster = _roster(aliases=())
    candidates = resolve_mention("mark", roster)

    assert candidates and candidates[0].display_name == "Mark Cruz"
    assert candidates[0].matched_on in {"email", "display_name"}


def test_fuzzy_typo_is_suggested_not_exact() -> None:
    candidates = resolve_mention("macki", _roster())

    assert candidates, "a one-letter typo must still reach the fuzzy cutoff"
    best = candidates[0]
    assert best.display_name == "Mark Cruz"
    assert FUZZY_CUTOFF <= best.score < 0.999
    assert classify(candidates) == "suggested"


def test_suggestions_are_sorted_by_score_and_capped_at_three() -> None:
    roster = [
        RosterEntry(player_id=i, display_name=name, email=f"{i}@example.com", aliases=())
        for i, name in enumerate(
            ["Lina Reyes", "Lino Bautista", "Linda Cruz", "Lionel Tan", "Lin Manuel"], start=1
        )
    ]

    candidates = resolve_mention("lin", roster)

    assert len(candidates) <= 3
    scores = [candidate.score for candidate in candidates]
    assert scores == sorted(scores, reverse=True)


def test_limit_argument_is_honoured() -> None:
    candidates = resolve_mention("lin", _roster(), limit=1)
    assert len(candidates) == 1


def test_unresolved_mention_returns_empty_list() -> None:
    assert resolve_mention("zzzqqq", _roster()) == []
    assert classify([]) == "unresolved"


@pytest.mark.parametrize("mention", ["", "   ", "@@@"])
def test_blank_mentions_are_unresolved(mention: str) -> None:
    assert resolve_mention(mention, _roster()) == []


def test_one_player_reported_once_even_when_several_keys_match() -> None:
    candidates = resolve_mention("lin", _roster(aliases=("lin", "lina", "l. r.")))

    ids = [candidate.player_id for candidate in candidates]
    assert len(ids) == len(set(ids))


# ---------------------------------------------------------------------------
# classify / is_skippable
# ---------------------------------------------------------------------------


def test_classify_exact_at_threshold() -> None:
    candidate = Candidate(player_id=1, display_name="X", email="x@example.com", score=0.999, matched_on="alias")
    assert classify([candidate]) == "exact"


@pytest.mark.parametrize("mention", ["court", "Court 3", "open play", "pickleball", "thanks", "OK"])
def test_is_skippable_recognises_chat_filler(mention: str) -> None:
    assert is_skippable(mention) is True


@pytest.mark.parametrize("mention", ["Lina", "mark", "Courtney"])
def test_is_skippable_rejects_real_names(mention: str) -> None:
    assert is_skippable(mention) is False
    # a real name must never be swallowed by the skip list
    assert normalize(mention) not in SKIP_WORDS


def test_skip_words_are_already_normalized() -> None:
    # Guards against a future entry like "Open Play" silently never matching.
    assert all(normalize(word) == word for word in SKIP_WORDS)
