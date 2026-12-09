"""Roster endpoint tests: players and aliases (CONTRACT §4.1 / §4.3).

Every route is admin-only; the ``auth_client`` fixture carries a valid session.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Player, PlayerAlias


# ---------------------------------------------------------------------------
# GET /api/players
# ---------------------------------------------------------------------------


async def test_list_players_empty(auth_client: httpx.AsyncClient) -> None:
    response = await auth_client.get("/api/players")

    assert response.status_code == 200
    assert response.json() == {"players": []}


async def test_list_players_sorted_by_display_name(
    auth_client: httpx.AsyncClient, player_factory
) -> None:
    await player_factory(display_name="Zoe Cruz", email="zoe@example.com")
    await player_factory(display_name="ana lim", email="ana@example.com")

    response = await auth_client.get("/api/players")

    names = [player["display_name"] for player in response.json()["players"]]
    assert names == ["ana lim", "Zoe Cruz"]


# ---------------------------------------------------------------------------
# POST /api/players
# ---------------------------------------------------------------------------


async def test_create_player_returns_201_with_contract_shape(auth_client: httpx.AsyncClient) -> None:
    response = await auth_client.post(
        "/api/players",
        json={"display_name": "  Lina Reyes  ", "email": "  Lina@Example.com "},
    )

    assert response.status_code == 201
    payload = response.json()
    assert payload["display_name"] == "Lina Reyes"
    assert payload["email"] == "lina@example.com"  # normalized lowercase
    assert payload["timezone"] == "Asia/Manila"
    assert payload["aliases"] == []
    uuid.UUID(payload["id"])  # valid uuid
    assert payload["created_at"]
    assert payload["created_at"].endswith("Z") or "+" in payload["created_at"]


async def test_create_player_accepts_explicit_timezone(auth_client: httpx.AsyncClient) -> None:
    response = await auth_client.post(
        "/api/players",
        json={"display_name": "Mark Cruz", "email": "mark@example.com", "timezone": "Asia/Tokyo"},
    )

    assert response.status_code == 201
    assert response.json()["timezone"] == "Asia/Tokyo"


async def test_create_player_duplicate_email_409(auth_client: httpx.AsyncClient, player_factory) -> None:
    await player_factory(display_name="Lina Reyes", email="lina@example.com")

    response = await auth_client.post(
        "/api/players",
        json={"display_name": "Lina Duplicate", "email": "LINA@example.com"},
    )

    assert response.status_code == 409
    assert "already on the roster" in response.json()["detail"]


@pytest.mark.parametrize("email", ["not-an-email", "two@@example.com", "no-at-sign", "a b@example.com"])
async def test_create_player_invalid_email_422(auth_client: httpx.AsyncClient, email: str) -> None:
    response = await auth_client.post("/api/players", json={"display_name": "X", "email": email})

    assert response.status_code == 422
    assert response.json()["detail"]


async def test_create_player_requires_auth(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/players", json={"display_name": "X", "email": "x@example.com"})

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# PATCH /api/players/{id}
# ---------------------------------------------------------------------------


async def test_patch_player_updates_fields(auth_client: httpx.AsyncClient, player_factory) -> None:
    player = await player_factory(display_name="Lina Reyes", email="lina@example.com")

    response = await auth_client.patch(
        f"/api/players/{player.id}",
        json={"display_name": "Lina R.", "timezone": "Asia/Tokyo"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["display_name"] == "Lina R."
    assert payload["timezone"] == "Asia/Tokyo"
    assert payload["email"] == "lina@example.com"  # untouched


async def test_patch_player_duplicate_email_409(
    auth_client: httpx.AsyncClient, player_factory
) -> None:
    await player_factory(display_name="Lina Reyes", email="lina@example.com")
    other = await player_factory(display_name="Mark Cruz", email="mark@example.com")

    response = await auth_client.patch(
        f"/api/players/{other.id}", json={"email": "lina@example.com"}
    )

    assert response.status_code == 409
    assert response.json()["detail"]


async def test_patch_unknown_player_404(auth_client: httpx.AsyncClient) -> None:
    response = await auth_client.patch(f"/api/players/{uuid.uuid4()}", json={"display_name": "Ghost"})

    assert response.status_code == 404


async def test_patch_malformed_player_id_404(auth_client: httpx.AsyncClient) -> None:
    response = await auth_client.patch("/api/players/not-a-uuid", json={"display_name": "Ghost"})

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# DELETE /api/players/{id}
# ---------------------------------------------------------------------------


async def test_delete_player_removes_row_and_cascades_aliases(
    auth_client: httpx.AsyncClient,
    player_factory,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    player = await player_factory(display_name="Lina Reyes", email="lina@example.com", aliases=("lin", "lina"))

    response = await auth_client.delete(f"/api/players/{player.id}")

    assert response.status_code == 204
    async with session_factory() as session:
        assert await session.scalar(select(Player).where(Player.id == player.id)) is None
        remaining = list(await session.scalars(select(PlayerAlias).where(PlayerAlias.player_id == player.id)))
        assert remaining == []


async def test_delete_unknown_player_404(auth_client: httpx.AsyncClient) -> None:
    response = await auth_client.delete(f"/api/players/{uuid.uuid4()}")

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# Aliases
# ---------------------------------------------------------------------------


async def test_add_alias_returns_updated_player(auth_client: httpx.AsyncClient, player_factory) -> None:
    player = await player_factory(display_name="Lina Reyes", email="lina@example.com")

    response = await auth_client.post(f"/api/players/{player.id}/aliases", json={"alias": " Lin "})

    assert response.status_code == 200
    payload = response.json()
    assert payload["aliases"] == ["Lin"]  # display form preserved, normalized key stored


async def test_add_alias_is_case_insensitively_unique(
    auth_client: httpx.AsyncClient, player_factory
) -> None:
    lina = await player_factory(display_name="Lina Reyes", email="lina@example.com")
    mark = await player_factory(display_name="Mark Cruz", email="mark@example.com")

    first = await auth_client.post(f"/api/players/{lina.id}/aliases", json={"alias": "lin"})
    assert first.status_code == 200

    clash_other = await auth_client.post(f"/api/players/{mark.id}/aliases", json={"alias": "LIN"})
    assert clash_other.status_code == 409
    assert "Lina Reyes" in clash_other.json()["detail"]

    clash_same = await auth_client.post(f"/api/players/{lina.id}/aliases", json={"alias": "Lin"})
    assert clash_same.status_code == 409


async def test_add_alias_blank_422(auth_client: httpx.AsyncClient, player_factory) -> None:
    player = await player_factory(display_name="Lina Reyes", email="lina@example.com")

    response = await auth_client.post(f"/api/players/{player.id}/aliases", json={"alias": "   "})

    assert response.status_code == 422


async def test_add_alias_unknown_player_404(auth_client: httpx.AsyncClient) -> None:
    response = await auth_client.post(
        f"/api/players/{uuid.uuid4()}/aliases", json={"alias": "lina"}
    )

    assert response.status_code == 404


async def test_remove_alias_returns_updated_player(
    auth_client: httpx.AsyncClient, player_factory
) -> None:
    player = await player_factory(display_name="Lina Reyes", email="lina@example.com", aliases=("lin", "lina"))

    response = await auth_client.delete(f"/api/players/{player.id}/aliases/Lin")

    assert response.status_code == 200
    assert response.json()["aliases"] == ["lina"]


async def test_remove_alias_unknown_404(auth_client: httpx.AsyncClient, player_factory) -> None:
    player = await player_factory(display_name="Lina Reyes", email="lina@example.com")

    response = await auth_client.delete(f"/api/players/{player.id}/aliases/nope")

    assert response.status_code == 404


async def test_list_players_includes_sorted_display_aliases(
    auth_client: httpx.AsyncClient, player_factory
) -> None:
    player = await player_factory(
        display_name="Lina Reyes", email="lina@example.com", aliases=("zz", "lin", "Lina R.")
    )

    response = await auth_client.get("/api/players")

    payload = response.json()["players"][0]
    assert payload["id"] == str(player.id)
    # sorted case-insensitively on the display forms
    assert payload["aliases"] == ["lin", "Lina R.", "zz"]
