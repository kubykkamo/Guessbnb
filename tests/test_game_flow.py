"""End-to-end claims about a whole game, over sockets.

The query budget is counted on the app's own connection across a game that reaches `game_finished`, since
only that covers everything between `create_room` and the final frame. No listing is dealt twice, checked
through the policy layer rather than the repository. A late guess is refused on the wire, which is the
path `test_state.py` cannot reach.

No test opens `data/`: every database is `connect(":memory:")`, seeded, and passed to the app in place of
the lifespan's. That swap is also what makes the query count deterministic.
"""

import time

import pytest

import src.game.state as state
from src import config
from src.game.selection import select_game_listings
from src.repositories.db import connect
from tests.conftest import CountingConn, Tap, seed_city
from tests.wsclient import connect as ws_connect      # aliased: bare `connect` is the DB one, above
from tests.wsclient import create_room, recv, send


class Wire:
    """A `TestClient` socket that reads forward to the frame it wants and remembers the rest.

    Tolerant of order, never of absence. `guess_ack` and `guess_count` for one guess are ordered per
    recipient, so pinning the sequence would test the bus's queueing rather than the game; a missing
    frame fails here, naming every frame it did see.

    A `TestClient` socket has no read timeout, so the bound is frame count. A socket that falls
    silent still hangs, which is a property of the fixture this file inherited (see conftest's note
    on the two socket worlds), not of these tests.
    """

    def __init__(self, ws):
        self.ws, self.seen = ws, []

    def send(self, kind, **data) -> None:
        self.ws.send_json({"t": kind, "seq": 0, "data": data})

    def until(self, *wanted, within: int = 30) -> dict:
        for _ in range(within):
            frame = self.ws.receive_json()
            self.seen.append(frame)
            if frame["t"] in wanted:
                return frame
        raise AssertionError(
            f"none of {wanted} within {within} frames; saw {[f['t'] for f in self.seen]}")

    def count(self, kind: str) -> int:
        return sum(1 for frame in self.seen if frame["t"] == kind)


def seat_a_solo_game(wire: Wire, rounds: int = 3) -> str:
    """create → settings → start, and the room code back. One seat, so every guess this test
    submits is also the last one the round was waiting for. Synchronous throughout: a `TestClient`
    socket speaks `send_json`/`receive_json`, not `await`."""
    wire.send("create_room", display_name="solo")
    code = wire.until("room_joined")["data"]["room_state"]["code"]
    wire.send("set_settings", city="Prague", rounds=rounds)
    wire.send("start_game")
    return code


@pytest.fixture
async def db():
    conn = await connect(":memory:")
    yield conn
    await conn.close()


@pytest.fixture
async def counted_app(client):
    """The app's DB replaced by a counted, seeded in-memory one.

    The swap has to happen after `client` has run lifespan — lifespan is what opens the real
    connection — and `ws.py` reads `app.state.conn` when `start_game` arrives rather than at boot,
    so replacing it between those two moments is enough.
    """
    conn = await connect(":memory:")
    await seed_city(conn, "Prague", 6)
    counted = CountingConn(conn)
    client.app.state.conn = counted
    yield counted
    await conn.close()


# --- 1. the query budget ---------------------------------------------------------------

async def test_a_whole_game_executes_the_draw_and_nothing_else(client, counted_app, monkeypatch):
    """A whole game of guests executes one statement: the draw. The result write exists but costs
    nothing here, because `record_game` returns before its first statement when no seat has an account.

    If the count changes, read the statements before touching the number. With accounts in the room the
    honest figure is 1 draw + 1 gate + 1 INSERT + one score bump per account — and a per-guess or
    per-reconnect query would satisfy that formula too while being exactly the thing worth finding.
    """
    monkeypatch.setattr(state, "REVEAL_SECONDS", 0.05)   # the reveals, not the budget: 8 s x 3 of
    with client.websocket_connect("/ws") as ws:          # them would just slow the suite down
        wire = Wire(ws)
        seat_a_solo_game(wire, rounds=3)
        for _round in range(3):
            opened = wire.until("round_started", "error")["data"]
            assert "round" in opened, f"start_game was refused: {opened}"
            wire.send("submit_guess", round=opened["round"], price=1234)
            wire.until("round_ended")
        finished = wire.until("game_finished", within=20)["data"]

    assert finished["persisted"] is True, (
        "the write exists since F5/4. True for an all-guest game means the write RAN and had nothing to "
        "write — the field's own meaning, 'False when the write failed' (#L149, #L255). If this is False "
        "again, the write broke, and the room said so out loud rather than losing the points quietly.")
    assert counted_app.n == 1, (
        f"a whole guest game cost {counted_app.n} statements. It should be the draw alone: "
        f"`record_game` issues zero of them when no seat has an account. Anything above 1 here is a query "
        f"nobody named — read the statements before changing this number.")


# --- 2. no listing twice in one game ---------------------------------------------------

async def test_no_listing_is_dealt_twice_in_one_game(db):
    """Five rounds means five flats: a repeat is a player who already saw the answer with the previous
    results. `select_game_listings` must refuse a short city rather than pad it, and a padded list looks
    exactly like a successful draw in any test that draws once.

    Five games per city because `RANDOM()` gets one chance per game. The last assertion is what stops
    "no repeats" being satisfied by a draw stuck on the same five rows.
    """
    cities = ("Prague", "Kladno", "Beroun")
    for city in cities:
        await seed_city(db, city, 12)

    for city in cities:
        draws = set()
        for game in range(5):
            drawn = await select_game_listings(db, city=city, rounds=5)
            ids = [listing.id for listing, _photos in drawn]

            assert len(ids) == 5, f"{city} game {game}: got {len(ids)} listings"
            assert len(set(ids)) == 5, f"{city} game {game} repeated a flat: {ids}"
            assert {listing.city for listing, _photos in drawn} == {city}, "a game mixed two cities"
            draws.add(frozenset(ids))
        assert len(draws) > 1, f"{city}: five games, one draw — RANDOM() is not doing its job"


# --- 3. a late guess, on the wire ------------------------------------------------------

# `Tap` — the read-forward reader with a deadline — lives in conftest.py now: F4's disconnect tests
# needed it, and this file's own predecessor (`CountingConn`) is the precedent for moving a helper
# to conftest rather than writing the meter twice.

async def press_on(tap: Tap) -> None:
    """Settings, start. The seat is the host too, so `next_round` is legal without a
    second socket — which is what lets these tests cross a reveal without monkeypatching a
    subprocess they cannot reach."""
    await send(tap.ws, "set_settings", city="Prague", rounds=3)
    await send(tap.ws, "start_game")


async def first_round(tap: Tap) -> dict:
    """The first `round_started`, or a skip that names the reason.

    These are the only tests that ask the live app to deal a game, so their result depends on `data/`
    holding three in-band Prague listings. `data/` is gitignored, so a fresh clone gets
    `NOT_ENOUGH_LISTINGS` — a missing dataset, not a broken game.
    """
    opened = await tap.until("round_started", "error")
    if opened["t"] == "error" and opened["data"]["code"] == "NOT_ENOUGH_LISTINGS":
        pytest.skip(f"the live DB cannot host three rounds: {opened['data']['message']}")
    assert opened["t"] == "round_started", f"start_game was refused: {opened['data']}"
    return opened["data"]


async def test_a_guess_after_the_round_closed_is_refused_on_the_socket(live):
    """The wire twin of `test_state.py`'s phase assertions: a guess carrying a token whose round was
    already scored comes back as an `error` and changes nothing.

    A stale token is valid input to `SubmitGuessPayload` (`round` is only `ge=1`), so `state.py` is the
    wall — and this path crosses four components where the state test exercises one.

    The reveal keeps its real 8 seconds: the test lives inside that window, and shrinking it would make
    the test race its own premise.
    """
    async with ws_connect(live) as ws:
        tap = Tap(ws)
        await create_room(ws, "solo")
        await press_on(tap)

        opened = await first_round(tap)
        await send(ws, "submit_guess", round=opened["round"], price=4321)

        ended = await tap.until("round_ended", "error")
        assert "actual_price" in ended["data"], f"the round did not close: {ended['data']}"

        await send(ws, "submit_guess", round=opened["round"], price=9999)             # too late
        refused = await tap.until("error")
        assert refused["data"]["code"] == "INVALID_STATE", refused["data"]

        assert tap.count("guess_ack") == 1, "the refused guess was acknowledged anyway"
        assert tap.count("round_ended") == 1, "a second evaluation ran"
        # nothing was scored twice: the reveal's own standings are the only ones there are
        assert ended["data"]["standings"][0]["score"] == ended["data"]["results"][0]["points"]


async def test_the_reveal_says_when_the_next_round_opens(live):
    """`round_ended` carries the deadline the reveal screen counts down to, on the wire and end to end.

    The bound is the point, not the presence: a `deadline_ms` that arrived as a copy of the round's own
    30 s would still tick, at the wrong moment. `round_ended` fires as soon as the room has everybody's
    guess, so the reveal window is measured from the frame itself.
    """
    async with ws_connect(live) as ws:
        tap = Tap(ws)
        await create_room(ws, "solo")
        await press_on(tap)

        opened = await first_round(tap)
        await send(ws, "submit_guess", round=opened["round"], price=4321)
        ended = await tap.until("round_ended", "error")
        assert "deadline_ms" in ended["data"], f"the reveal frame cannot say when it ends: {ended['data']}"

        left_ms = ended["data"]["deadline_ms"] - time.time() * 1000
        assert 0 < left_ms <= (config.REVEAL_SECONDS + 2) * 1000, (
            f"{left_ms / 1000:.1f} s left, expected about {config.REVEAL_SECONDS} — the wrong deadline "
            "rode out")


async def test_todays_token_is_yesterdays_answer_rejected(live):
    """The other late guess: right phase, wrong round. Round 1's token replayed in round 2 draws
    `STALE_ROUND`, and the fresh token still works immediately afterwards — a refusal that poisoned the
    round would be worse than no refusal.

    Known limit: `round_no` and `round_token` are incremented together and never diverge, so the token
    carries nothing `round_no` does not, and a swapped pair is invisible to this test and to every other
    one today.
    """
    async with ws_connect(live) as ws:
        tap = Tap(ws)
        await create_room(ws, "solo")
        await press_on(tap)

        first = await first_round(tap)
        await send(ws, "submit_guess", round=first["round"], price=4321)
        await tap.until("round_ended")

        await send(ws, "next_round")                      # step 6's command, crossing reveal 1
        second = (await tap.until("round_started"))["data"]
        assert second["round_no"] == 2 and second["round"] != first["round"], \
            f"round_no {second['round_no']}, tokens {first['round']}/{second['round']}"

        await send(ws, "submit_guess", round=first["round"], price=7777)   # yesterday's token
        refused = await tap.until("error")
        assert refused["data"]["code"] == "STALE_ROUND", refused["data"]

        await send(ws, "submit_guess", round=second["round"], price=7778)  # today's still works
        assert (await tap.until("guess_ack", "error"))["t"] == "guess_ack"
        assert tap.count("round_ended") == 1, "the replay closed round 2 as well"
