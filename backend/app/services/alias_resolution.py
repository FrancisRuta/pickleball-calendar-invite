"""Alias / player-mention resolution.

Pure, I/O-free matching helpers shared by the chat parser, the session router and
(when rendering suggestions) the frontend via the parse endpoint.

See ``docs/CONTRACT.md`` §5 for the normative interface. This module is owned by
the build captain: do not rewrite it, extend it by messaging the captain.

Design goals
------------
* Deterministic and dependency-free (``difflib`` + ``re`` only) so it is cheap to
  call for every mention on every parse request and trivial to unit test.
* Never returns a candidate below :data:`FUZZY_CUTOFF`, so callers can treat an
  empty result as "unresolved" without extra filtering.
* Duck-typed against whichever ORM objects the caller has loaded: anything with
  ``id``/``display_name``/``email``/``aliases`` works (:func:`build_roster`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Iterable, Sequence

__all__ = [
    "FUZZY_CUTOFF",
    "EXACT_SCORE",
    "SKIP_WORDS",
    "is_skippable",
    "Candidate",
    "RosterEntry",
    "build_roster",
    "classify",
    "is_skippable",
    "normalize",
    "resolve_mention",
]

#: Minimum fuzzy score reported as a usable suggestion (``match_type == "suggested"``).
FUZZY_CUTOFF: float = 0.72

#: Score assigned to a case-insensitive exact hit.
EXACT_SCORE: float = 1.0

#: Normalized chat tokens that look like mentions but are never people. The chat
#: parser maps these to ``match_type == "skipped"`` instead of "unresolved".
SKIP_WORDS: frozenset[str] = frozenset(
    {
        "court", "courts", "court 1", "court 2", "court 3", "court 4",
        "open play", "openplay", "pickleball", "game", "games", "session",
        "reserve", "reserved", "booking", "booked", "slot", "schedule",
        "everyone", "anyone", "all", "guys", "team", "players", "player",
        "we", "us", "you", "me", "i", "today", "tomorrow", "tonight",
        "am", "pm", "ok", "okay", "sure", "yes", "no", "thanks", "thx",
    }
)

#: Score at or above which a hit counts as ``exact`` rather than ``suggested``.
EXACT_THRESHOLD: float = 0.999

# Characters that are not name material: "@lina" and "(lin)" reduce to "lina".
_NON_WORD = re.compile(r"[^0-9a-z]+")


def normalize(text: str | None) -> str:
    """Fold ``text`` into a comparison key.

    Lowercases, strips chat noise, and collapses any run of non-alphanumeric
    characters into a single space. ``"@Lina_R."`` -> ``"lina r"``.
    """

    if not text:
        return ""
    folded = str(text).casefold()
    folded = _NON_WORD.sub(" ", folded)
    return " ".join(folded.split())


@dataclass(frozen=True, slots=True)
class RosterEntry:
    """A player plus every spelling we know for them, all pre-normalized."""

    player_id: Any
    display_name: str
    email: str
    aliases: tuple[str, ...] = ()
    #: ``(normalized_key, matched_on)`` pairs used for scoring.
    keys: tuple[tuple[str, str], ...] = field(default=(), repr=False, compare=False)

    @property
    def email_local(self) -> str:
        return normalize(self.email.split("@", 1)[0])

    def all_keys(self) -> tuple[tuple[str, str], ...]:
        """Return every ``(normalized_key, matched_on)`` pair, memoized per instance."""

        if self.keys:
            return self.keys
        pairs: list[tuple[str, str]] = []
        seen: set[str] = set()

        def push(raw: str | None, source: str) -> None:
            key = normalize(raw)
            if key and key not in seen:
                seen.add(key)
                pairs.append((key, source))

        push(self.display_name, "display_name")
        for alias in self.aliases:
            push(alias, "alias")
        local = self.email_local
        if local:
            push(local, "email")
        object.__setattr__(self, "keys", tuple(pairs))
        return self.keys


@dataclass(frozen=True, slots=True)
class Candidate:
    """One possible player for a mention."""

    player_id: Any
    display_name: str
    email: str
    score: float
    matched_on: str

    @property
    def is_exact(self) -> bool:
        return self.score >= EXACT_THRESHOLD


def build_roster(players: Iterable[Any]) -> list[RosterEntry]:
    """Adapt ORM/API ``players`` into :class:`RosterEntry` objects.

    Accepts objects exposing ``id``/``display_name``/``email``/``aliases``.
    ``aliases`` may hold either strings or alias objects with a ``display_alias``
    or ``alias`` attribute, so both the ORM rows and API payloads work.
    """

    entries: list[RosterEntry] = []
    for player in players or ():
        get = player.get if isinstance(player, dict) else lambda k, p=player: getattr(p, k, None)
        player_id = get("id")
        if player_id is None:
            continue
        raw_aliases = get("aliases") or ()
        aliases: list[str] = []
        for alias in raw_aliases:
            if alias is None:
                continue
            if isinstance(alias, str):
                aliases.append(alias)
            else:
                text = getattr(alias, "display_alias", None) or getattr(alias, "alias", None)
                if text:
                    aliases.append(str(text))
        entries.append(
            RosterEntry(
                player_id=player_id,
                display_name=str(get("display_name") or ""),
                email=str(get("email") or ""),
                aliases=tuple(aliases),
            )
        )
    return entries


def _score_one(query: str, key: str) -> float:
    """Rate how plausible it is that ``query`` refers to the roster ``key``."""

    if not query or not key:
        return 0.0
    if query == key:
        return EXACT_SCORE

    ratio = SequenceMatcher(None, query, key).ratio()
    score = ratio

    q_tokens, k_tokens = query.split(), key.split()
    # "lina" vs "lina reyes": a whole-token subset is a strong signal.
    if q_tokens and k_tokens and set(q_tokens) <= set(k_tokens):
        score = max(score, 0.9 if len(query) >= 3 else 0.75)
    elif k_tokens and set(k_tokens) <= set(q_tokens):
        score = max(score, 0.86)
    # "lins" vs "lina": shared prefix of 3+ characters.
    elif len(query) >= 3 and key.startswith(query[: max(3, len(query) - 1)]):
        score = max(score, 0.78)
    elif len(key) >= 3 and query.startswith(key[: max(3, len(key) - 1)]):
        score = max(score, 0.78)

    # Penalize large length gaps so "court" never matches "courtney" names at 0.72+.
    if len(query) >= 4 and len(key) >= 4:
        length_gap = abs(len(query) - len(key)) / max(len(query), len(key))
        score -= 0.30 * length_gap

    return max(0.0, min(score, EXACT_SCORE))


def resolve_mention(
    mention: str,
    roster: Sequence[RosterEntry],
    limit: int = 3,
) -> list[Candidate]:
    """Return up to ``limit`` players matching ``mention``, best first.

    An empty list means the mention is unresolved. The head of the list is always
    the best candidate; callers may persist ``candidates[0]`` or ask the user.
    """

    query = normalize(mention)
    if not query:
        return []

    best: dict[Any, Candidate] = {}
    for entry in roster or ():
        entry_score = 0.0
        entry_source = ""
        for key, source in entry.all_keys():
            score = _score_one(query, key)
            if score > entry_score:
                entry_score, entry_source = score, source
        if entry_score < FUZZY_CUTOFF:
            continue
        previous = best.get(entry.player_id)
        if previous is not None and previous.score >= entry_score:
            continue
        best[entry.player_id] = Candidate(
            player_id=entry.player_id,
            display_name=entry.display_name,
            email=entry.email,
            score=round(entry_score, 4),
            matched_on=entry_source,
        )

    ranked = sorted(best.values(), key=lambda c: (-c.score, c.display_name.casefold()))
    return ranked[: max(1, limit)]


def is_skippable(mention: str) -> bool:
    """True when ``mention`` is chat filler rather than a person reference."""

    return normalize(mention) in SKIP_WORDS


def classify(candidates: Sequence[Candidate]) -> str:
    """Map a candidate list onto the parse contract's ``match_type`` vocabulary."""

    if not candidates:
        return "unresolved"
    return "exact" if candidates[0].is_exact else "suggested"
