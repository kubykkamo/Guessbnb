"""F6 — our own accounts. `tests/test_auth.py`: register, login, and what a token is worth.

No provider and no Docker: the secret lives in `config`, the hash lives in `users.password_hash`, and
the only identity question the socket asks is `resolve_user`.
"""

import time

import jwt
import pytest

from src import config
from src.api.auth import (DUMMY_HASH, PBKDF2_SCHEME, create_token, decode_token, hash_password,
                          resolve_user, verify_password)
from src.models import UserCreate
from src.repositories import user_repository
from src.repositories.db import connect
from tests.conftest import seed_city
from tests.test_persistence import Wire, _fast_reveals, play_to_the_end

PASSWORD = "right horse battery staple"


@pytest.fixture(autouse=True)
def _fast_pbkdf2(monkeypatch):
    """1000 rounds instead of production's 240 000: the cost is the point, the wait in a suite is not."""
    monkeypatch.setattr(config, "PBKDF2_ITERATIONS", 1_000)


@pytest.fixture
async def mem(client):
    """The app's connection replaced by an in-memory one — accounts are rows, `data/` is not ours."""
    conn = await connect(":memory:")
    client.app.state.conn = conn
    yield conn
    await conn.close()


@pytest.fixture
async def board(client):
    """`mem` plus a city to deal a game into, for the one test that plays a whole game."""
    conn = await connect(":memory:")
    await seed_city(conn, "Prague", 6)
    client.app.state.conn = conn
    yield conn
    await conn.close()


def register(client, username="ada", password=PASSWORD):
    return client.post("/api/register", json={"username": username, "password": password})


def login(client, username="ada", password=PASSWORD):
    return client.post("/api/login", json={"username": username, "password": password})


async def user_rows(conn) -> list[dict]:
    cursor = await conn.execute("SELECT * FROM users ORDER BY id")
    return [dict(r) for r in await cursor.fetchall()]


# --- registration ----------------------------------------------------------------------

async def test_registration_stores_a_hash_and_hands_back_a_token(client, mem):
    body = register(client).json()

    claims = decode_token(body["token"])
    assert claims["username"] == "ada" and claims["exp"] > claims["iat"]
    row = (await user_rows(mem))[0]
    assert row["id"] == int(claims["sub"]) and row["auth0_id"] == "local:ada"
    assert row["password_hash"].startswith(f"{PBKDF2_SCHEME}$1000$"), "self-describing: scheme$iterations"
    assert PASSWORD not in row["password_hash"] and "$" in row["password_hash"]


async def test_a_taken_username_is_refused_whatever_its_case(client, mem):
    """The username IS the credential now, so `Ada` and `aDa` are one account — the NOCASE index says so."""
    assert register(client, "Ada").status_code == 201

    refused = register(client, "aDa")
    assert refused.status_code == 409 and "taken" in refused.json()["detail"]
    assert len(await user_rows(mem)) == 1, "a refusal must not leave a row behind"


async def test_a_short_password_is_refused_before_anything_is_written(client, mem):
    assert register(client, password="short").status_code == 422
    assert await user_rows(mem) == []


# --- login ------------------------------------------------------------------------------

async def test_login_answers_a_token_that_opens_the_socket(client, mem, board, monkeypatch):
    """The whole promise in one run: a token from /api/login, sent on the wire, ends up in `game_result`."""
    await _fast_reveals(monkeypatch)
    register(client)
    token = login(client).json()["token"]

    with client.websocket_connect("/ws") as socket:
        wire = Wire(socket)
        wire.send("create_room", display_name="ada", token=token)
        wire.send("set_settings", city="Prague", rounds=3)
        wire.until("lobby_updated")
        finished = play_to_the_end(wire, rounds=3)

    assert finished["persisted"] is True
    cursor = await board.execute(
        "SELECT r.score, r.display_name, u.global_score FROM game_result r JOIN users u ON u.id = r.user_id")
    row = dict(await cursor.fetchone())
    assert row["score"] == row["global_score"] == finished["standings"][0]["score"]
    assert client.get("/api/leaderboard").json()["leaderboard"] == [
        {"username": "ada", "global_score": row["global_score"]}]


async def test_a_wrong_password_and_a_stranger_are_refused_identically(client, mem):
    """One body for both failures, so the endpoint cannot be used to enumerate accounts."""
    register(client)
    wrong = login(client, password="wrong but long enough")
    stranger = login(client, username="nobody", password="wrong but long enough")

    assert wrong.status_code == stranger.status_code == 401
    assert wrong.json()["detail"] == stranger.json()["detail"]


async def test_an_account_without_a_hash_cannot_log_in(client, mem):
    """NULL means "row exists, no password" — the shape every pre-F6 row has."""
    await user_repository.create_user(mem, UserCreate(auth0_id="local:legacy", username="legacy"))
    assert login(client, "legacy").status_code == 401


# --- the hash and the signature ---------------------------------------------------------

def test_a_password_verifies_against_its_own_hash_and_nothing_else():
    stored = hash_password(PASSWORD)
    assert verify_password(PASSWORD, stored)
    assert not verify_password(PASSWORD.upper(), stored)
    for not_a_hash in (None, "", "pbkdf2_sha256$notanumber$aa$bb", "bcrypt$1$aa$bb", "!!!"):
        assert not verify_password(PASSWORD, not_a_hash), f"{not_a_hash!r} must never verify"
    assert not verify_password("anything at all", DUMMY_HASH), "the timing decoy is not a way in"


async def test_a_forged_or_expired_token_is_no_account(mem):
    user = await user_repository.create_account(
        mem, auth0_id="local:ada", username="ada", password_hash=hash_password(PASSWORD))
    honest = create_token(user)
    later = int(time.time()) + 3600
    claims = {"sub": str(user.id), "username": "ada", "exp": later}

    other_secret = jwt.encode(claims, "a-different-secret-of-at-least-thirty-two-bytes", algorithm="HS256")
    flipped = honest[:-2] + ("ab" if not honest.endswith("ab") else "cd")
    unsigned = jwt.encode(claims, key=None, algorithm="none")

    for forged in (other_secret, flipped, unsigned):
        assert decode_token(forged) is None, f"{forged[:24]}… must not decode"
        assert await resolve_user(mem, forged) is None
    assert await resolve_user(mem, honest) is not None, "the honest one still works"


async def test_an_expired_token_is_no_account(mem, monkeypatch):
    monkeypatch.setattr(config, "JWT_TTL_SECONDS", -1)         # mint one already past its `exp`
    user = await user_repository.create_account(
        mem, auth0_id="local:ada", username="ada", password_hash=hash_password(PASSWORD))
    assert await resolve_user(mem, create_token(user)) is None


async def test_a_token_for_a_deleted_account_is_no_account(mem):
    """`sub` outlives nothing: the row is gone, so the claim points at nobody."""
    user = await user_repository.create_account(
        mem, auth0_id="local:ada", username="ada", password_hash=hash_password(PASSWORD))
    token = create_token(user)
    await user_repository.delete_user(mem, user.id)
    assert await resolve_user(mem, token) is None


async def test_a_secret_never_leaves_the_leaderboard(client, mem):
    """The public read walks the same table registration just put a hash in."""
    register(client)
    rows = client.get("/api/leaderboard").json()["leaderboard"]
    assert rows and all(set(row) == {"username", "global_score"} for row in rows)
