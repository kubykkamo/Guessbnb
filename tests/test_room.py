"""The actor itself: `src/game/room.py`, the room that arrived in F3 step 2.

Not one of the two files the step 2 card mandates — step 2 is a move and said "all 48 tests
still green, not one changed", so its net was F2's suite and nothing new. These exist because
that net has a hole you can only see from underneath: the 48 tests prove a room still answers,
not that the thing answering is an actor with its own queue and task. Step 3 puts a
`loop.call_at` handle in this same class, and a timer on an actor nobody pinned is a timer on a
task that can die silently — so pin it first.

Two halves, and they need different fixtures for the same reason conftest.py says so:

    top     no socket, no app — a fake room, so the actor's own contract is tested directly
    bottom  the `client` fixture, because "the endpoint really starts an actor" is only visible
            through app.state

The fake room is deliberately not `state.Room`: recording what it was asked, in order, is the
whole test, and a real Room would answer the same question less legibly.
"""
import asyncio
import time

from src.game.room import RoomActor, SystemClock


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
