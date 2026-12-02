"""The actor itself: `src/game/room.py` — the card's file from F3 step 2, carrying step 3's timer.

Not one of the files the cards mandate. Step 2 was a move whose net was F2's suite ("all 48 tests
still green, not one changed"), and step 3's card asks for a REPL check with real 30-second
timers and then says *"Use a monkeypatched small ROUND_SECONDS for the version you keep"*
(trap 8). This file is that kept version, and it exists because F2's suite has a hole you can only
see from underneath: those 48 tests prove a room still answers, not that the answerer is an actor
with a queue, a task and one deadline handle — and a timer on an actor nobody pinned is a timer
that can die silently.

Three halves, and they need different fixtures for the same reason conftest.py says so:

    fake room       no socket, no app — the actor's own contract, tested directly
    real Room       conftest's FakeClock plus ROUND_SECONDS patched to ~1 s: the deadline is
                    exercised in real monotonic seconds without ever waiting thirty of them
    `client` fixture "the endpoint really starts an actor" is only visible through app.state

The fake room is deliberately not `state.Room` — recording what it was asked, in order, is the
whole test there. The deadline tests need the real one, because `deadline_ms` is computed inside
`_open_round` and `_evaluate`, and faking it would only ever test the fake.
"""
import asyncio
import time

import src.game.state as state
from src.game.room import RoomActor, SystemClock
from src.game.state import (Phase, Player, Room, RoundEnded, RoundStarted, SetSettings,
                            StartGame, SubmitGuess)
from src.models.listing import Listing


# --- the actor, with no socket and no app --------------------------------------------

class FakeRoom:
    """Stands in for state.Room: records the commands it was handed, can fail on one."""

    def __init__(self, explode_on=None):
        self.seen, self.explode_on = [], explode_on

    async def handle(self, cmd):
        self.seen.append(cmd)
        if cmd == self.explode_on:
            raise RuntimeError("injected failure inside handle()")
        return [f"event-for-{cmd}"]


async def _drain(seconds: float = 0.05) -> None:
    """Give the actor the loop's attention so it empties its queue.

    A sleep, not a counted number of loop turns: the actor parks on `await queue.get()`, so what
    it needs is a slice of time, and 50 ms of it is orders of magnitude more than five dict
    appends take. Nothing here is tuned against a timeout, so nothing here flakes.
    """
    await asyncio.sleep(seconds)


async def test_actor_hands_over_every_command_in_order():
    """One queue, one task, one command at a time (#L48). Reordering here is the race the actor
    exists to prevent, so it is worth pinning even though it looks obvious."""
    room, emitted = FakeRoom(), []
    actor = RoomActor(room, lambda cmd, events: emitted.append((cmd, tuple(events))))
    actor.start()
    for cmd in ["a", "b", "c"]:
        actor.submit(cmd)
    await _drain()
    actor.stop()

    assert room.seen == ["a", "b", "c"], f"handle() saw them out of order: {room.seen}"
    assert [e[0] for e in emitted] == ["a", "b", "c"], f"emit order lost: {emitted}"
    assert [e[1] for e in emitted] == [("event-for-a",), ("event-for-b",), ("event-for-c",)]


async def test_actor_survives_a_raising_command():
    """room.py's own comment says it: a dead task is a room that hangs, not an error. Nothing in
    F2's suite can see this failure mode — a dead actor answers nothing, which from outside looks
    exactly like a client that stopped sending."""
    room = FakeRoom(explode_on="poison")
    delivered = []
    actor = RoomActor(room, lambda cmd, events: delivered.append(cmd))
    actor.start()
    for cmd in ["poison", "after"]:
        actor.submit(cmd)
    await _drain()

    assert not actor.task.done(), "the actor DIED on a raising command — every later round hangs"
    assert room.seen == ["poison", "after"], "commands after the failure were never handled"
    assert delivered == ["after"], f"nothing was emitted after the failure: {delivered}"
    actor.stop()


async def test_stop_cancels_the_task():
    """close_room reaches this. A task left running after its room is popped keeps the room alive
    forever, so the coupling is tested from this side rather than trusted."""
    actor = RoomActor(FakeRoom(), lambda cmd, events: None)
    actor.start()
    await _drain(0)
    actor.stop()
    await _drain(0)

    assert actor.task.cancelled() or actor.task.done()


def test_systemclock_is_epoch_ms_not_monotonic():
    """Part 0b's trap in one line: `room.deadline_ms` is epoch ms from clock.now(), while
    `loop.call_at` wants monotonic seconds. If this clock ever starts returning the other unit,
    step 3's rounds end in 1970 or in 2140."""
    assert abs(SystemClock().now() - int(time.time() * 1000)) < 2000


# --- the deadline, on a real Room and a patched clock ---------------------------------

def a_draw(n: int):
    """n stand-in listings, no photos. `_open_round` only ever indexes this list, so a photo would
    be scenery."""
    return [(Listing(id=i, external_id=f"x{i}", city="Prague", country="Czechia",
                     name=f"Flat {i}", property_type="Entire home", room_type="Entire home/apt",
                     accommodates=2, price=4200), []) for i in range(1, n + 1)]


def a_room(clock, *players) -> Room:
    return Room(room_code="TIMER", clock=clock, players={p.player_id: p for p in players})


def a_host() -> Player:
    return Player(player_id="h", display_name="Host", is_host=True, connected=True, score=0)


def count_of(log: list, kind) -> int:
    return sum(1 for event in log if isinstance(event, kind))


async def open_a_round(monkeypatch, room: Room, round_s: float, reveal_s: float, rounds: int = 3):
    """Patch the two numbers, start an actor, open round 1, hand back (actor, event log).

    Patched on `src.game.state`, never on `src.config`: state.py:7 imported the values by name, so
    the config module is already shadowed and patching there changes nothing. That is trap 8, and
    it is the reason this file runs in seconds rather than the 30 + 8 the card's REPL check spent.
    """
    monkeypatch.setattr(state, "ROUND_SECONDS", round_s)
    monkeypatch.setattr(state, "REVEAL_SECONDS", reveal_s)

    log: list = []

    async def record(cmd, events):
        log.extend(events)

    actor = RoomActor(room, record)
    actor.start()
    actor.submit(SetSettings(player_id="h", city="Prague", rounds=rounds))
    await asyncio.sleep(0.02)                      # settings first: StartGame needs LOBBY behind it
    actor.submit(StartGame(player_id="h", listings=a_draw(rounds)))
    await asyncio.sleep(0.02)
    return actor, log


async def test_a_round_closes_itself_once_and_the_reveal_follows(monkeypatch, clock):
    """Step 3's Check, kept fast: nobody guesses, `round_ended` arrives exactly once, and
    REVEALING closes itself afterwards (#L90) — the game advances with nobody at the keyboard,
    which is the demo at #L203 in miniature."""
    room = a_room(clock, a_host())
    actor, log = await open_a_round(monkeypatch, room, round_s=1, reveal_s=1)

    await asyncio.sleep(2.6)      # round due ~1s, reveal due ~2s, round 2 due ~3s (so: not yet)
    actor.stop()

    assert count_of(log, RoundEnded) == 1, "a round evaluated more than once with nobody guessing"
    opened = [e for e in log if isinstance(e, RoundStarted)]
    assert len(opened) == 2, f"REVEALING never closed itself: {[e.round_no for e in opened]}"
    assert opened[1].round_no == 2
    assert (room.phase, room.round_no) == (Phase.ROUND_OPEN, 2)


async def test_a_guess_that_does_not_close_the_round_leaves_the_deadline_armed(monkeypatch, clock):
    """A guess is not the end of a round and not the start of one, so `[GuessAck, GuessCount]` must
    not touch the handle. Getting this wrong does not crash anything — it leaves a room open forever,
    which is the one failure a timer is supposed to prevent."""
    room = a_room(clock, a_host(), Player(player_id="g", display_name="Guest"))   # guest stays quiet
    actor, log = await open_a_round(monkeypatch, room, round_s=1, reveal_s=1)

    actor.submit(SubmitGuess(player_id="h", round=room.round_token, price=4300))
    await asyncio.sleep(2.0)                      # well past the deadline the guess must not cancel
    actor.stop()

    assert count_of(log, RoundEnded) == 1, "the round never closed — a guess disarmed its deadline"


async def test_the_stale_round_timer_does_not_skip_the_reveal(monkeypatch, clock):
    """The window where the token does NOT save you. `round_token` is not bumped when a round
    closes, so a round timer that survived into REVEALING carries a token `handle()` still accepts,
    and `_deadline()` would answer it with `advance()` — a reveal skipped and a round swallowed.

    Only one arrangement can tell cancel-and-replace apart from mere replace: closing the round
    inside the last REVEAL seconds, so the old deadline falls due while still revealing. That is
    why the guess lands at 0.6 s of a 1 s round with a 3 s reveal, and the sample at 1.3 s — past
    the old deadline (1.0), nowhere near the reveal's (3.6)."""
    room = a_room(clock, a_host())                 # one seat: the first guess closes the round
    actor, log = await open_a_round(monkeypatch, room, round_s=1, reveal_s=3)

    await asyncio.sleep(0.6)
    actor.submit(SubmitGuess(player_id="h", round=room.round_token, price=4300))
    await asyncio.sleep(0.7)
    mid = (room.phase, room.round_no)
    actor.stop()

    assert mid == (Phase.REVEALING, 1), f"the reveal was skipped: {mid[0].value}, round {mid[1]}"
    assert count_of(log, RoundEnded) == 1


async def test_stop_cancels_the_deadline(monkeypatch, clock):
    """`close_room` pops the actor and cancels its task. A handle left armed pushes
    `DeadlineReached` into a queue nobody will ever drain — silent, and inherited by F4's
    supervisor, so it is cheaper to assert it here."""
    room = a_room(clock, a_host())
    actor, log = await open_a_round(monkeypatch, room, round_s=0.5, reveal_s=1)

    await asyncio.sleep(0.1)                       # round open, deadline due at 0.5
    actor.stop()
    await asyncio.sleep(1.0)

    assert actor.queue.qsize() == 0, "a deadline landed in the queue of a stopped actor"
    assert count_of(log, RoundEnded) == 0


# --- the endpoint really starts one, and really stops it -----------------------------

def test_create_room_creates_a_live_actor(client):
    """Before step 2 this was `app.state.room_queues` + `room_tasks`. Both registries are gone,
    which is what makes the actor the only way in. The identity assertion is the point: the actor
    must own THE room the registry holds, not a second Room built from the same code."""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"t": "create_room", "seq": 0, "data": {"display_name": "host"}})
        code = ws.receive_json()["data"]["room_state"]["code"]

        assert not hasattr(client.app.state, "room_queues"), "the old queue registry is still alive"
        assert not hasattr(client.app.state, "room_tasks"), "the old task registry is still alive"

        actor = client.app.state.actors[code]
        assert isinstance(actor, RoomActor), f"a room is not an actor, it is {type(actor).__name__}"
        assert actor.task is not None and not actor.task.done(), "the actor was never started"
        assert actor.room is client.app.state.rooms[code], "the actor owns a different room"

        # the round trip a lobby test already does, read the other way round: this reply could
        # only have come from the actor draining the queue, because nothing else calls handle()
        ws.send_json({"t": "set_settings", "seq": 0, "data": {"city": "Prague", "rounds": 5}})
        evt = ws.receive_json()
        assert evt["t"] == "lobby_updated", evt
        assert evt["data"]["settings"]["city"] == "Prague", evt
        assert not actor.task.done(), "answering killed the actor"

        ws.send_json({"t": "close_room", "seq": 0, "data": {}})

    assert code not in client.app.state.actors, "close_room left the actor behind"


def test_close_room_cancels_the_task(client):
    """Popping the dict entry is not enough — the task would sit on queue.get() forever with
    nobody left to serve. This is the half a leak would hide behind."""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"t": "create_room", "seq": 0, "data": {"display_name": "host"}})
        code = ws.receive_json()["data"]["room_state"]["code"]
        task = client.app.state.actors[code].task

        ws.send_json({"t": "close_room", "seq": 0, "data": {}})
        ws.receive_json()                                  # room_closed, then the socket hangs up

    assert task.cancelled() or task.done(), "the room task outlived its room"


def test_two_rooms_get_two_actors(client):
    """Room-scoped bus, room-scoped queue. One queue shared between two rooms would show up as a
    cross-room event leak long before it showed up as this line."""
    codes = []
    for name in ("h1", "h2"):
        with client.websocket_connect("/ws") as ws:        # sequential: one socket per test
            ws.send_json({"t": "create_room", "seq": 0, "data": {"display_name": name}})
            codes.append(ws.receive_json()["data"]["room_state"]["code"])

    first, second = (client.app.state.actors[c] for c in codes)
    assert first is not second
    assert first.queue is not second.queue, "two rooms share one queue"
    assert first.room is not second.room
