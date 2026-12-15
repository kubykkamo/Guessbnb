"""F4 — chaos resilience, as reduced on 2026-11-29 (#L206-214).

Four claims, each on the lowest level that can actually show it:

1. **A departure does not freeze the round** (#L213, and the docx's one connection sentence — about
   the OTHER players not freezing). Two sockets, one vanishes, the round closes on the guess of the
   one who stayed, with the absent player still in the roster and still in the results (#L214's
   "ghost seat in the roster"). Needs `live`: the only fixture with two real sockets. A second
   `TestClient` context does not merely ignore the first, it tears it down (conftest, the two worlds).
2. **`resume` answers with the phase, round number and round token the player is actually in**
   (#L214). Also `live` — a reconnect is a second socket by definition.
3. **A room nobody is connected to stops existing, after a grace window** (#L75, #L209). Needs
   neither: a 90 s grace cannot be waited out in a suite, so the supervisor gets a `FakeClock` and a
   `sweep_once()` to call, which is exactly why that method is split out from its own loop.
4. **A seat that comes back is waited for again** — `state.py` alone, no transport in sight.

What is deliberately NOT here: no replay buffer (cut, #L289), no host transfer (cut), no soak and no
RSS number (cut — nothing in either requirements file can read another process's memory). `resume`
answers with a snapshot plus the ONE frame that describes the phase it found, never with the range of
frames the player missed — `last_seq` is accepted by `protocol.py` and read by nobody, which is the
reduced scope rather than an omission.
"""

import asyncio
import time

from src.game.bus import InProcessBus
from src.game.room import RoomSupervisor
from src.game.state import (PeerLeft, PeerReconnected, Player, PlayerLeft, PlayerReconnected, Room)
from src.models.listing_public import ListingPublic
from tests.conftest import FakeClock, StubActor, Tap
from tests.test_game_flow import first_round, press_on
from tests.wsclient import assert_no_price_leak
from tests.wsclient import connect as ws_connect      # `connect` here means the socket
from tests.wsclient import join_room, recv, recv_closed, send


async def drain(ws, seconds: float = 1.0) -> list[dict]:
    """Everything that arrives within `seconds`, in arrival order — for when the question is what a
    socket does NOT get. `wsclient.recv_nothing` asserts total silence, which is the wrong shape here:
    the peers of a returning player SHOULD hear `player_reconnected`, they just must not hear a second
    `round_started` that was addressed to somebody else.
    """
    got, end = [], time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        if left <= 0:
            return got
        try:
            got.append(await recv(ws, timeout=left))
        except AssertionError:          # recv's own deadline message; the window simply closed
            return got

GRACE = 90_000      # ms. Written out rather than imported from config so these windows cannot shrink
                    # below the shipped one without someone having to decide to do it.


# --- 4. the seat, at state level ---------------------------------------------------------

async def test_a_seat_that_comes_back_is_waited_for_again(room_with_two_players):
    """`PeerLeft` took Franta out of `_waiting()`, which is the whole reason a round can close while
    somebody's browser is dead. `PeerReconnected` has to put him back in it: a player who returns
    mid-round must be able to guess in that round, which is the point of resuming at all.

    Silence is asserted twice, for the two ways a resume arrives that is not a change — the seat
    never left, and there is no such seat. Both answer with nothing, because the alternative is a
    `player_reconnected` for a player who was already sitting there, and a reload that races its own
    old socket would then render the same seat twice.
    """
    room = room_with_two_players

    assert await room.handle(PeerLeft(player_id="p2")) == [PlayerLeft("p2", "Franta")]
    assert room.players["p2"].connected is False
    assert [p.player_id for p in room._waiting()] == ["p1"]

    events = await room.handle(PeerReconnected(player_id="p2"))
    assert [type(e).__name__ for e in events] == ["PlayerReconnected", "LobbyUpdated"], (
        "the roster every client is holding still says he left — that is what the second frame is for")
    assert events[0] == PlayerReconnected("p2", "Franta")
    assert room.players["p2"].connected is True
    assert [p.player_id for p in room._waiting()] == ["p1", "p2"]

    assert await room.handle(PeerReconnected(player_id="p1")) == []      # never left
    assert await room.handle(PeerReconnected(player_id="nobody")) == []   # never existed


# --- 3. the supervisor's arithmetic, no sockets anywhere ---------------------------------

def make_room(connected: bool, clock: FakeClock) -> Room:
    """One room, one seat, and `connected` is the ONLY input the supervisor reads."""
    return Room(room_code="GHOST", clock=clock, players={
        "p1": Player(player_id="p1", display_name="Ada", is_host=True, connected=connected)})


def make_supervisor(room, clock, *, grace_ms: int = GRACE):
    """The four registries as plain dicts plus a real bus, handed over exactly as main.py hands them.

    A `StubActor` and not a real `RoomActor`, because the supervisor's whole job is to reach an actor
    and stop it: no queue, task or timer is needed, and the fact that it works without touching those
    three is worth more here than a fixture that provides them.
    """
    rooms, actors = {room.room_code: room}, {}
    seqs, bus = {room.room_code: 7}, InProcessBus()
    actor = StubActor()
    actors[room.room_code] = actor
    bus.register(room.room_code, "p1", asyncio.Queue())
    supervisor = RoomSupervisor(rooms, actors, seqs, bus, clock=clock,
                                grace_ms=grace_ms, every=0.01)
    return supervisor, rooms, actors, seqs, bus, actor


def test_a_room_somebody_is_still_in_is_never_reaped():
    """The half a wrong `is_orphaned` would break silently: a room with a live player in it survives
    any number of sweeps, however far the clock runs."""
    clock = FakeClock()
    supervisor, rooms, actors, seqs, _bus, actor = make_supervisor(make_room(True, clock), clock)

    for _ in range(20):
        clock.advance(GRACE)
        assert supervisor.sweep_once() == []

    assert "GHOST" in rooms and "GHOST" in actors and seqs == {"GHOST": 7}
    assert actor.stopped is False


def test_an_orphaned_room_gets_its_grace_and_then_goes():
    """The window IS the deadline to reconnect — #L209's "grace period" and #L75's "TTL" are one
    thing, and one room needs one answer to "how long do I have". At 89 s the room is still there for
    the player mid-reload; at 91 s it is gone.

    Both halves come from the same supervisor because the bug worth catching is the window being
    absent (a reload kills your own room) and the one after it is the window being forever (an
    abandoned room resident until the process dies).
    """
    clock = FakeClock()
    supervisor, rooms, actors, seqs, bus, actor = make_supervisor(make_room(False, clock), clock)

    clock.advance(GRACE - 1_000)
    assert supervisor.sweep_once() == [], "reaped before the grace ran out — a reload is a race"
    assert "GHOST" in actors and actor.stopped is False

    clock.advance(2_000)
    assert supervisor.sweep_once() == ["GHOST"]
    assert actor.stopped is True, "dropped from the dicts but its task is still parked on get()"
    assert rooms == {} and actors == {} and seqs == {}, "teardown left a registry behind"
    assert "GHOST" not in bus.rooms, "a reaped room still has routes in the bus"


def test_a_player_who_gets_back_cancels_the_window():
    """The window restarts rather than resuming. Orphaned at t=0, seated again at t=80 s: nothing may
    be reaped at t=90 s, because somebody is IN the room. Run the clock out a second time and the
    room does go — the count restarted, it did not stop."""
    clock = FakeClock()
    room = make_room(False, clock)
    supervisor, _rooms, _actors, _seqs, _bus, actor = make_supervisor(room, clock)

    clock.advance(GRACE - 10_000)
    assert supervisor.sweep_once() == []

    room.players["p1"].connected = True          # in the real system this is `resume`
    clock.advance(10_000)
    assert supervisor.sweep_once() == []
    assert supervisor.orphaned_since == {}, "the window kept ticking while a player was seated"

    room.players["p1"].connected = False
    clock.advance(GRACE - 1)
    assert supervisor.sweep_once() == [], "the old window was still being counted"
    # A full window from THAT look is what closes the room. The clock starts on the sweep that first
    # SEES the room orphaned, not on the departure itself, which is exactly why config.py prices a
    # reap at GRACE + SWEEP and not at GRACE — this line is that sentence made executable.
    clock.advance(GRACE)
    assert supervisor.sweep_once() == ["GHOST"]
    assert actor.stopped is True


def test_reap_runs_once_and_close_room_shares_it():
    """#L75 says the supervisor kills actors "after a TTL **and on close_room**", so `close_room`
    calls this same method and the two routes cannot drift apart. Idempotent because they can also
    race: a host closing a room while the sweep is mid-pass must not raise in either of them."""
    clock = FakeClock()
    supervisor, rooms, actors, _seqs, _bus, actor = make_supervisor(make_room(True, clock), clock)

    assert supervisor.reap("GHOST") is True
    assert actor.stopped is True and actors == {} and rooms == {}
    assert supervisor.reap("GHOST") is False, "a second reap claimed to stop something"
    assert supervisor.reap("NEVER_EXISTED") is False


async def test_shutdown_takes_every_room_and_the_sweep_with_it():
    """F6's SIGTERM needs this (#L75); main.py's lifespan `finally` is what calls it today. What is
    checked beyond `reap` is that the LOOP stops too — a supervisor whose task outlives the app wakes
    every five seconds to find nothing, which in a test session is a task cancelled at teardown and
    a warning nobody reads. Hence `start()` first: asserting `task is None` on a supervisor that was
    never started would prove nothing.
    """
    clock = FakeClock()
    supervisor, _rooms, actors, _seqs, _bus, actor = make_supervisor(make_room(True, clock), clock)
    supervisor.start()
    await asyncio.sleep(0.02)                    # let the sweep run at least once, alive-and-well
    assert supervisor.task is not None and not supervisor.task.done()

    supervisor.shutdown()

    assert actor.stopped is True and actors == {}
    assert supervisor.task is None, "shutdown stopped the rooms but not the sweep that feeds them"


# --- 1. and 2. the two wire claims -------------------------------------------------------

async def open_room(ws, tap: Tap) -> tuple[str, str]:
    """`create_room` on this socket, and back come its code and the seat id it was handed.

    Not `wsclient.create_room`, which returns only the code: the id is the whole of F4 — the number
    the client keeps in sessionStorage (ws.js `rememberYou`) and the only thing `resume` carries.
    """
    await send(ws, "create_room", display_name="host")
    joined = await tap.until("room_joined")
    return joined["data"]["room_state"]["code"], joined["data"]["you"]["player_id"]


async def test_a_round_closes_around_a_seat_that_vanished(live):
    """The sentence the whole phase is measured against (#L299): the system notices a player is gone
    and does not let the game freeze for the others.

    Two players, one round. The second socket closes without `leave_room` — a dead tab, not a
    goodbye — and the host's single guess then has to close the round on its own, because `_waiting()`
    counts the connected only: the instant the guess lands nobody is outstanding, so `_evaluate` runs
    inline instead of idling thirty seconds for a timer that would have come anyway.

    The ghost is asserted IN the results and IN the standings — #L214's "round evaluates with a ghost
    seat in the roster". It scored 0 and guessed nothing and it still appears: a results list that
    quietly stopped listing the absent player would move the standings nobody agreed it could move.
    `guess_count` says the same thing as a number: with one seat gone, `of` is 1 and not 2 (Q-011b).
    """
    async with ws_connect(live) as host_ws, ws_connect(live) as gone_ws:
        host, ghost = Tap(host_ws), Tap(gone_ws)

        code, host_id = await open_room(host_ws, host)
        joined = await join_room(gone_ws, code, "walks out")
        ghost_id = joined["data"]["you"]["player_id"]

        await press_on(host)                       # set_settings Prague/3, then start_game
        opened = await first_round(host)           # skips with a named reason if data/ is empty
        await ghost.until("round_started")         # the ghost saw the round, then dropped

        await gone_ws.close()

        left = await host.until("player_left")
        assert left["data"]["player_id"] == ghost_id, "the room announced the wrong departure"

        await send(host_ws, "submit_guess", round=opened["round"], price=3333)
        tallied = await host.until("guess_count")
        assert (tallied["data"]["n"], tallied["data"]["of"]) == (1, 1), (
            f"the round is still waiting on a ghost: {tallied['data']}")

        ended = await host.until("round_ended", within=8)
        by_id = {row["player_id"]: row for row in ended["data"]["results"]}
        assert set(by_id) == {ghost_id, host_id}, "the roster that was scored is not the roster seated"
        assert by_id[ghost_id]["points"] == 0, "the absent player scored something out of nowhere"
        assert by_id[ghost_id]["guess"] is None
        assert {row["player_id"] for row in ended["data"]["standings"]} == set(by_id), (
            "the standings dropped the ghost")
        assert host.count("round_ended") == 1, "the round evaluated twice"


async def test_resume_answers_with_the_round_the_player_is_actually_in(live):
    """#L214, word for word: `resume` returns the phase, the round number and the round token the
    player is REALLY in. A solo seat, so the only seat in the room is the one coming back.

    The round token is the assertion with teeth. `phase` a client could have guessed; the token it
    cannot, and a returning player who does not have it cannot guess in their own round — every
    guess would come back `STALE_ROUND` (#L7). So this test does not stop at reading the token out:
    it sends a guess carrying the token from the snapshot and requires a `guess_ack`, which is the
    demo's actual end state (reconnect, and play on).

    The reconnect is a NEW socket after the old one closed, which is the sequence `TestClient`
    supports (sequentially) but cannot observe; `live` is what lets the old socket really die.
    """
    async with ws_connect(live) as first:
        tap = Tap(first)
        code, player_id = await open_room(first, tap)

        await send(first, "set_settings", city="Prague", rounds=3)
        await send(first, "start_game")
        opened = await first_round(tap)

        await first.close()                        # the vanished tab

    async with ws_connect(live) as back:
        tap = Tap(back)
        await send(back, "resume", player_id=player_id)

        answered = await tap.until("room_joined")
        state = answered["data"]["room_state"]
        assert state["code"] == code
        assert state["phase"] == "ROUND_OPEN", state["phase"]
        assert state["round_no"] == opened["round_no"], "the snapshot is from another round"
        assert state["round_token"] == opened["round"], (
            "the resumed player cannot guess in their own round without THIS token (#L7)")
        assert [p["player_id"] for p in state["players"]] == [player_id], "the seat was not still theirs"
        assert state["players"][0]["connected"] is False, (
            "the snapshot is a picture of the moment the question arrived — built in read() before "
            "PeerReconnected came off the queue. If this flips to True, the snapshot moved behind the "
            "actor; what still has to hold is that room_joined arrives before the corrected roster")

        # The room is told, and the roster the clients are holding is corrected. `lobby_updated` is
        # also this test's synchronisation point: it is emitted in the same batch as the seat being
        # marked connected, so the guess below cannot overtake its own reconnect.
        announced = await tap.until("player_reconnected")
        assert announced["data"]["player_id"] == player_id
        roster = (await tap.until("lobby_updated"))["data"]["players"]
        assert [p["connected"] for p in roster] == [True], "the seat list still shows them gone"

        await send(back, "submit_guess", round=state["round_token"], price=2020)
        acked = await tap.until("guess_ack", "error")
        assert acked["t"] == "guess_ack", f"a resumed player could not guess: {acked['data']}"


async def test_resume_for_a_seat_that_is_not_there_names_the_seat(live):
    """The common failure is not an attacker, it is a week-old sessionStorage entry pointing at a
    room the supervisor reaped long ago. The frame must answer and stay open — every refusal in this
    protocol is an event with the socket left alive — and it must say which half is missing. "No such
    room" would be a lie: the code is remembered client-side and was never looked up."""
    async with ws_connect(live) as ws:
        tap = Tap(ws)
        await send(ws, "resume", player_id="00000000-0000-4000-8000-000000000000")

        refused = await tap.until("error")
        assert refused["data"]["code"] == "NOT_SEATED", refused["data"]
        assert "00000000" in refused["data"]["message"]

        # Still on the wire, and free to sit in a real room afterwards: a refusal that ended the
        # connection would turn a stale id into a player who cannot get in at all.
        await open_room(ws, tap)


# --- 5. the frame that puts the player back INSIDE the round -----------------------------

async def test_a_resumed_player_is_handed_the_round_they_came_back_to(live):
    """#L213's demo, end to end: "they reconnect with the `player_id` the client kept, and `resume`
    answers with a snapshot of the round in progress". The snapshot (#L214) can say the round is number
    1 and which token it wants back; it cannot say WHICH FLAT is being priced, and a player who knows
    all that and cannot see the listing is a spectator for the rest of the round.

    So `resume` is followed on the same socket by the frame that describes the phase it found, and three
    things are asserted about it: that it arrives, that it is the same round with the same content, and
    that it is still redacted — `ListingPublic`'s own field set, with `price` unable to come back inside
    a key whose keys are pinned. That last half is the reason the re-send goes through `_wire` instead of
    assembling a payload here: two places that turn a `Listing` into a public listing is two places to
    get wrong (#L127).
    """
    async with ws_connect(live) as first:
        tap = Tap(first)
        _code, player_id = await open_room(first, tap)
        await press_on(tap)
        opened = await first_round(tap)
        await first.close()

    async with ws_connect(live) as back:
        tap = Tap(back)
        await send(back, "resume", player_id=player_id)

        handed = await tap.until("round_started", "error")
        assert handed["t"] == "round_started", f"no round was handed over: {handed['data']}"
        assert tap.seen[0]["t"] == "room_joined", (
            "the client takes its identity and seat list from the snapshot and paints the round over "
            f"them, so the order is the contract: {[f['t'] for f in tap.seen]}")

        frame = handed["data"]
        assert (frame["round_no"], frame["round"]) == (opened["round_no"], opened["round"]), (
            "a resumed player was handed a different round than the one the snapshot named")
        assert frame["deadline_ms"] == opened["deadline_ms"], (
            "the countdown counts down to this number; a newer one would be a round extended by a "
            "reconnect")
        assert frame["listing"]["name"] == opened["listing"]["name"], "a different flat"
        assert frame["photos"] == opened["photos"], "the gallery did not survive the re-send"
        assert_no_price_leak(frame, "frame[round_started]", top_level_only=("listing",))
        assert set(frame["listing"]) == set(ListingPublic.model_fields)

        await send(back, "submit_guess", round=frame["round"], price=2600)
        acked = await tap.until("guess_ack", "error")
        assert acked["t"] == "guess_ack", f"the handed-over token was not usable: {acked['data']}"


async def test_the_replayed_frame_is_addressed_to_the_returner_only(live):
    """The re-send is private, and `publish` is not involved in building it — which is precisely how a
    bug like this gets made. Broadcasting it would repaint every other player's screen, reset their
    photo and their countdown, and hand the listing out again as though the round had restarted.

    So the peer must hear the rejoin (`player_reconnected`, `lobby_updated`) and must not hear a second
    `round_started`. This is why `drain` exists rather than `recv_nothing`.
    """
    async with ws_connect(live) as host_ws, ws_connect(live) as gone_ws:
        host = Tap(host_ws)
        code, _host_id = await open_room(host_ws, host)
        joined = await join_room(gone_ws, code, "briefly away")
        peer_id = joined["data"]["you"]["player_id"]

        await press_on(host)
        await first_round(host)        # skips rather than failing when `data/` cannot deal a game
        await gone_ws.close()
        await host.until("player_left")

        async with ws_connect(live) as back:
            tap = Tap(back)
            await send(back, "resume", player_id=peer_id)
            handed = await tap.until("round_started", "error")
            assert handed["t"] == "round_started", handed

            heard = [frame["t"] for frame in await drain(host_ws, 1.0)]
            assert "player_reconnected" in heard, f"the room never learned: {heard}"
            assert "round_started" not in heard, f"a private re-send reached the room: {heard}"


async def test_a_player_who_returns_to_a_finished_game_sees_the_results(live):
    """A finished room is not reaped the moment it ends, so `resume` can land in `GAME_OVER`, and a
    client parked in the lobby of a game that already finished is worse than no rejoin at all.
    `game_finished` is rebuilt from the same standings the last `_advance` handed out, so the returning
    player sees the table they earned — and `persisted=False` still says the write does not exist (F6).
    """
    async with ws_connect(live) as first:
        tap = Tap(first)
        _code, player_id = await open_room(first, tap)
        await send(first, "set_settings", city="Prague", rounds=3)
        await send(first, "start_game")

        for _round in range(3):
            opened = await first_round(tap)     # skips rather than failing on an empty `data/`
            await send(first, "submit_guess", round=opened["round"], price=1500)
            await tap.until("round_ended")
            await send(first, "next_round")     # shortens the reveal; the 8 s timer is only a floor
        finished = (await tap.until("game_finished", within=10))["data"]
        await first.close()

    async with ws_connect(live) as back:
        tap = Tap(back)
        await send(back, "resume", player_id=player_id)

        again = await tap.until("game_finished", "error", within=4)
        assert again["t"] == "game_finished", f"a finished room handed nothing back: {again['data']}"
        assert tap.seen[0]["data"]["room_state"]["phase"] == "GAME_OVER", tap.seen[0]["data"]
        assert again["data"]["standings"] == finished["standings"], "the table changed after it ended"


async def test_a_host_who_leaves_cannot_start_the_game(live):
    """#L223's hostless rule, on the wire. This is the end-to-end half of `test_state.py:424`'s pair.

    `state.py` strips the crown only when `PeerLeft` arrives saying the departure was deliberate, and
    the one thing that says so is the `leave_room` arm of the endpoint. The state-level test passes
    that flag by hand, so it stayed green the whole time the wire was dropping it — which is the
    lesson #L223's own card already wrote down about `RestartGame` being unit-tested for three phases
    it could not reach (`protocol.py` still admits it): a unit test that constructs the flag proves
    the switch works and nothing about whether anyone ever presses it.

    `resume` is the only way to observe this. A player who has left holds no socket and so cannot act,
    which makes the crown invisible — until F4 gave that exact seat a way back. So the assertion is
    made from the leaving player's OWN seat, reattached on a fresh socket: press leave, come back, and
    the room must no longer take orders from you.

    It stays in LOBBY on purpose. `set_settings` is host-only and asks nothing of the database, so
    unlike the F3 tests above this one runs at full strength on a fresh clone with an empty `data/`.
    A second player stays connected throughout, because "hostless" and "nobody left" are different
    claims and this is only the first one — a room whose last player dropped would be reaped and would
    answer `NOT_SEATED`, which this test must not be able to pass by accident.
    """
    async with ws_connect(live) as stay_ws:
        async with ws_connect(live) as host_ws:
            host = Tap(host_ws)
            code, host_id = await open_room(host_ws, host)
            await join_room(stay_ws, code, "stays behind")

            # The crown has to be real BEFORE the leave, or a `NOT_HOST` afterwards proves nothing —
            # it is exactly what a room would answer for a player who was never host at all. The drain
            # is what makes that check mean anything: `player_joined` and whatever else the join
            # broadcasts are still in flight, and a `lobby_updated` read from THAT would look exactly
            # like a host command having worked.
            await host.until("player_joined")
            await drain(host_ws)
            await send(host_ws, "set_settings", city="Prague", rounds=3)
            await host.until("lobby_updated")

            await send(host_ws, "leave_room")
            await recv_closed(host_ws)                     # a leave hangs up, code 1000

        async with ws_connect(live) as back_ws:
            back = Tap(back_ws)
            await send(back_ws, "resume", player_id=host_id)
            answered = await back.until("room_joined")
            assert answered["data"]["room_state"]["code"] == code, "resumed into the wrong room"

            # Same trap, other end: a reconnect announces itself, and `PeerReconnected` answers with
            # `player_reconnected` plus a CORRECTIVE `lobby_updated` (state.py: the roster every client
            # holds still says this seat is disconnected). That frame is about the return, not about
            # the command sent next, so it has to be gone before the answer below can be attributed.
            await back.until("player_reconnected")
            await drain(back_ws)

            await send(back_ws, "set_settings", city="Berlin", rounds=3)
            answer = await back.until("error", "lobby_updated")
            assert answer["t"] == "error", (
                "the host who left is still host: set_settings was accepted, so close_room, "
                f"restart_game and next_round are too ({answer['t']} came back instead)")
            assert answer["data"]["code"] == "NOT_HOST", (
                f"a departure that was asked for answered {answer['data']['code']}, not NOT_HOST")
