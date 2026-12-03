"""The three end-to-end claims F3 makes about a whole game (step 8).

1. **The query budget** (#L204). Counted on the connection itself, over a game that actually
   reaches `game_finished` — not over `draw_listings` in isolation, which `test_draw_listings.py`
   already proves is one statement. What a game costs is the sum of everything that happens
   between `create_room` and the final frame, and only a wrapper in front of the app's own
   connection can say what that sum is.
2. **No listing is dealt twice in one game**, over several games and several cities. The repository
   version of this exists; this one goes through the policy layer, which is the layer that could
   pad a short city and hand round 3 somebody else's flat.
3. **A late guess is refused on the wire** — through `ws.py` and `protocol.py`, which is what
   `test_state.py` cannot reach: it asserts the phase machine in the abstract, and the path a real
   frame takes to that machine and back is new code.

Nothing here opens `data/` (#L260): every DB is `connect(":memory:")`, seeded, and handed to the
app in place of the lifespan's. That swap is also what makes the count deterministic — a game drawn
from the live file would depend on how many listings the ETL happened to fetch.
"""

import time

import pytest

import src.game.state as state
from src.game.selection import select_game_listings
from src.repositories.db import connect
from tests.conftest import CountingConn, seed_city
from tests.wsclient import connect as ws_connect      # `connect` here means the DB
from tests.wsclient import create_room, recv, send


class Wire:
    """A `TestClient` socket that reads forward to the frame it wants and remembers the rest.

    Reading forward rather than expecting an exact sequence is deliberate: `guess_ack` and
    `guess_count` for one guess are ordered per recipient, not globally, so a test that pinned the
    order would be testing the bus's queueing rather than the game. What is NOT tolerant is the
    absence of the frame — that fails here, naming every frame it did see, instead of the next line
    quietly asserting on the wrong dict.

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
    """#L204 budgets **two** statements for a game, and a whole game today executes **one**: the
    draw. The second was always meant to be the write of the result, and F6 has not written it —
    `game_finished` still arrives with `persisted=False`, which is that absence made visible on the
    wire rather than a bug to route around.

    So the number is 1, and it is 1 because somebody read what the statements were, not because the
    assertion was edited until it went green. When F6 lands, this test failing at 2 is the news
    that the write exists; if it ever fails at 3, something is querying per round, per guess, or per
    reconnect, and the acceptance bullet about a game being two queries is dead.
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

    assert finished["persisted"] is False, "something started writing results; update this test"
    assert counted_app.n == 1, (
        f"a whole game cost {counted_app.n} statements. The budget (#L204) is two, and today the "
        f"second one — F6's write of the result — does not exist. Read what the statements ARE "
        f"before changing this number; a per-guess or per-reconnect query would satisfy it too.")


# --- 2. no listing twice in one game ---------------------------------------------------

async def test_no_listing_is_dealt_twice_in_one_game(db):
    """Five rounds means five flats, and a repeat is a player who saw the answer in an earlier
    round — the price was revealed with the results. `select_game_listings` is the layer that could
    cause it: it must refuse a short city rather than pad, and a padded list looks exactly like a
    successful draw in every test that draws once.

    Three cities and five games each, because `RANDOM()` gets one chance per game: a draw that
    repeats within one game but varies between games, or one that never varies at all, both hide
    from a single call. The last assertion is what stops "no repeats" being satisfied by a draw that
    is simply stuck on the same five rows.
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

class Tap:
    """The same read-forward idea as `Wire`, for a `live` socket — and this one has a deadline.

    Which fixture these two tests sit on is not a preference. A `TestClient` read is a blocking call
    with no timeout, so when the mutation check neutered `state.py`'s token guard this file HUNG for
    ninety seconds instead of failing: a refused guess stopped producing frames, and "no frame will
    ever come" is invisible to a reader that has none. `live` + `wsclient.recv` fail in two seconds
    and name what they saw, which is the reason conftest built that second world in the first place
    (devlog `2026-11-29-04`, twenty-two minutes of nothing).
    """

    def __init__(self, ws):
        self.ws, self.seen = ws, []

    async def until(self, *wanted, within: float = 6.0) -> dict:
        deadline = time.monotonic() + within
        while True:
            event = await recv(self.ws, timeout=max(0.1, deadline - time.monotonic()))
            self.seen.append(event)
            if event["t"] in wanted:
                return event
            if deadline - time.monotonic() <= 0:
                raise AssertionError(
                    f"none of {wanted} within {within}s; saw {[e['t'] for e in self.seen]}")

    def count(self, kind: str) -> int:
        return sum(1 for event in self.seen if event["t"] == kind)


async def press_on(tap: Tap) -> None:
    """Settings, start. The seat is the host too, so `next_round` is legal without a
    second socket — which is what lets these tests cross a reveal without monkeypatching a
    subprocess they cannot reach."""
    await send(tap.ws, "set_settings", city="Prague", rounds=3)
    await send(tap.ws, "start_game")


async def first_round(tap: Tap) -> dict:
    """The first `round_started`, or a skip that names the reason.

    These are the only tests in the suite that ask the LIVE app to deal a game, which makes them the
    only ones whose green depends on `data/` holding three in-band Prague listings — and `data/` is
    gitignored (#L260), so a fresh clone has an empty one and `start_game` answers
    `NOT_ENOUGH_LISTINGS`. That is a missing dataset, not a broken game, and it should be written
    down as such instead of failing the suite for whoever clones next.
    """
    opened = await tap.until("round_started", "error")
    if opened["t"] == "error" and opened["data"]["code"] == "NOT_ENOUGH_LISTINGS":
        pytest.skip(f"the live DB cannot host three rounds: {opened['data']['message']}")
    assert opened["t"] == "round_started", f"start_game was refused: {opened['data']}"
    return opened["data"]


async def test_a_guess_after_the_round_closed_is_refused_on_the_socket(live):
    """The wire twin of `test_state.py`'s phase assertions: a second guess with a token whose round
    has already been scored must come back as an `error` frame and change nothing.

    That path is new in F3 and the abstract version cannot cover it — the frame has to be accepted
    by `protocol.py`'s `SubmitGuessPayload` (whose `round` field is only `ge=1`: a stale token is
    VALID input, which is why `state.py`'s check is the wall, #L7), routed by `ws.py`, refused by
    `state.py`, and turned back into a frame by `_wire`. Four places, and the state test exercises
    one of them.

    The reveal keeps its real 8 s here on purpose: the window this test lives in IS the reveal, and
    shrinking it would make the test race its own premise. It costs nothing, because the test ends
    inside the window.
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


async def test_todays_token_is_yesterdays_answer_rejected(live):
    """The other late guess: right phase, wrong round. Round 1's token replayed in round 2 must draw
    `STALE_ROUND`, and the fresh token must still work straight afterwards — a refusal that poisoned
    the round would be worse than no refusal at all.

    MEASURED, NOT ASSUMED: this test refuses a stale token (break `state.py`'s token check and it
    fails), but it CANNOT catch `_wire` putting `round_no` on the wire where the token belongs, and
    no test can today. `round_no` and `round_token` are both 0 at start and both incremented once per
    `_open_round`, so they are equal in EVERY round — trap 7's "equal only in round 1" understates it;
    they never diverge. The token therefore carries no information `round_no` does not, and it only
    earns its name if something starts rotating it (F4's resume is the obvious candidate). Until
    then, #L7's two-field distinction is a promise about a future the code does not yet keep. #deferred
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
