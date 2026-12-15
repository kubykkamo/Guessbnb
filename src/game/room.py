"""The actor: one room, one queue, one task. F3 step 2, the card's `src/game/room.py` (#L198).

Everything about *running* a room lives here; everything about *speaking* to a socket stays in
api/ws.py. The actor therefore does not know how to build an event: `emit` is handed in by the
side that does, which is what keeps #L24's rule intact after the move — game logic never sees a
socket, and now never imports the file that does.

Step 3 added the third member: one `call_at` handle, armed from the events a command produced.
The timer has no authority — it is a producer of `DeadlineReached`, pushed into the same queue a
guess arrives on, and `handle()` throws it away if the token is stale (#L171).

F4 added the third thing that lives here: `RoomSupervisor` (#L75, promised in F0 and finally built).
It belongs in this file because it is the thing that knows how to reach an actor and stop it, and
because reaching an actor is the only room-management it does — it never reads game state to decide
anything except who is still connected.
"""

import time
import asyncio
import logging

from src.config import ROOM_GRACE_SECONDS, ROOM_SWEEP_SECONDS
from src.game.state import DeadlineReached, GameFinished, Room, RoundEnded, RoundStarted

# See api/ws.py for why this is a logger and not a print. The two `except Exception` arms below are
# the reason it matters most here: both exist so one bad command cannot kill a room, and a room that
# swallows its own death is exactly the bug that looks like a hang rather than a crash.
log = logging.getLogger("guessbnb.room")


class SystemClock:
    """Epoch-ms clock for real Rooms — the production twin of conftest.py's FakeClock.

    Epoch milliseconds, deliberately not the monotonic seconds `loop.time()` speaks: `deadline_ms`
    is a number the clients are shown, so it has to be a wall-clock time. Step 3's timer bridges
    the two by scheduling from the REMAINING time, never from `deadline_ms` itself (Part 0b).
    """

    def now(self) -> int:
        return int(time.time() * 1000)


class RoomActor:
    """Owns one room's queue, its one task (#L48) and its one deadline handle."""

    def __init__(self, room: Room, emit):
        self.room, self.emit = room, emit
        self.queue = asyncio.Queue()
        self.task: asyncio.Task | None = None
        self.timer: asyncio.TimerHandle | None = None

    def start(self) -> None:
        self.task = asyncio.create_task(self._drain())

    def stop(self) -> None:
        """Both halves, because both outlive a popped dict entry: a task parked on `get()` and a
        timer that would push into a queue nobody drains after `close_room`."""
        self._cancel_timer()
        if self.task is not None:
            self.task.cancel()


    def submit(self, cmd) -> None:
        """The only way in. Never call `room.handle()` from anywhere else — that is the whole
        point of the actor, and the reason F2's endpoint writes were a debt."""
        self.queue.put_nowait(cmd)

    async def _drain(self) -> None:
        while True:
            cmd = await self.queue.get()
            try:
                events = await self.room.handle(cmd)
                # Before emit, not after: the timer is the room's business, and a socket that
                # cannot be written to must not be able to leave a round without a deadline.
                self._sync_timer(events)
                await self.emit(cmd, events)
            except Exception:                 # the actor must outlive any one command
                # A dead task is a room that hangs, not a room that errors — and a client sees no
                # difference, which is why this arm must never raise itself. The room code is read
                # with getattr for exactly that reason: `self.room.room_code` blew up on
                # test_room.py's duck-typed FakeRoom and took the actor down with the report still
                # unsent — the failure this handler exists to survive, caused by the reporting.
                log.exception("room %s dropped %s",
                              getattr(self.room, "room_code", "<unnamed>"), type(cmd).__name__)

    def _sync_timer(self, events: list) -> None:
        """Bring the deadline handle in step with what the room just did (step 3).

        Events are the only signal — reading `room.phase` here would put the #L333 ban back in —
        and one command can emit a chain (`StartGame` → `[GameStarted, RoundStarted]`), so the
        scan runs backwards and the last event that speaks of a deadline wins.

        Anything that carries no deadline — `GuessAck`, `GuessCount`, `PlayerLeft`, `LobbyUpdated` —
        leaves the live handle exactly where it is. Cancelling on those is how a round ends up
        never closing at all: a guess is not the end of a round, and it is not the start of one.
        """
        loop = asyncio.get_running_loop()

        for event in reversed(events):
            if isinstance(event, GameFinished):
                self._cancel_timer()          # no replacement: the game is over, nothing is due
                return

            if isinstance(event, (RoundStarted, RoundEnded)):
                # Remaining, never the absolute (Part 0b): loop.time() is monotonic seconds and
                # deadline_ms is epoch ms, so converting the absolute would end the round in 1970.
                # max() because a deadline already behind us should fire on the next loop turn.
                seconds_left = max(0.0, (event.deadline_ms - self.room.clock.now()) / 1000)
                self._cancel_timer()          # cancel-AND-replace; see _evaluate for why both
                self.timer = loop.call_at(
                    loop.time() + seconds_left,
                    self.queue.put_nowait,
                    DeadlineReached(event.round),      # `round` is the token on both events
                )
                return

    def _cancel_timer(self) -> None:
        if self.timer is not None:
            # False when it already fired, and that is fine: the token check inside handle() is
            # what makes a late DeadlineReached harmless, not this call (#L201, trap 2).
            self.timer.cancel()
            self.timer = None


class RoomSupervisor:
    """Reaps the rooms nobody is connected to any more — #L75, #L209, and #L166's unkept promise.

    What it owns is teardown, and nothing else: it looks at one fact per room (`is anyone
    connected?`), keeps one timestamp per orphaned room, and calls `stop()` on the actor. It does
    not run rounds, does not touch a queue's contents and does not know a socket exists — the same
    wall #L24 puts between game logic and the transport, kept by taking the registries as plain
    dicts rather than taking `app`.

    **The grace period is this class's TTL, not a second timer.** #L209 names a "grace period" and
    #L75 names "a TTL" in the same sentence about the same thing, and one room needs exactly one
    window: the time it stays alive with no connected player IS the time its last player has to
    `resume` back into it. Two numbers would be two answers to "how long do I have to reconnect",
    and they would disagree. `ROOM_GRACE_SECONDS` is therefore both, and it is the only one.

    A ghost seat is never dropped from a live room. #L214 asks for the round to evaluate "with a
    ghost seat in the roster" — the absent player keeps their seat, keeps scoring 0 for the rounds
    they miss, and appears in the results. Reaping happens to a ROOM, once nothing in it is
    connected; that is also why an orphaned room is not reaped the instant it becomes orphaned.
    """

    def __init__(self, rooms: dict, actors: dict, seqs: dict, bus, *,
                 clock: SystemClock | None = None,
                 grace_ms: int = ROOM_GRACE_SECONDS * 1000,
                 every: float = ROOM_SWEEP_SECONDS):
        """The four registries are handed in by reference, not looked up: main.py's lifespan owns
        them (#L166), and a supervisor that reached for `app.state` would be game logic holding a
        FastAPI app. `seqs` is here so a reaped room leaves nothing behind — it is the fourth dict
        ws.py writes to, and half-cleaned teardown is how a code that comes back later starts at a
        stale event number."""
        self.rooms, self.actors, self.seqs, self.bus = rooms, actors, seqs, bus
        self.clock, self.grace_ms, self.every = clock or SystemClock(), grace_ms, every
        self.orphaned_since: dict[str, int] = {}
        self.task: asyncio.Task | None = None

    # --- the sweep -----------------------------------------------------------------

    def start(self) -> None:
        self.task = asyncio.create_task(self._sweep())

    def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            self.task = None

    async def _sweep(self) -> None:
        while True:
            await asyncio.sleep(self.every)
            try:
                self.sweep_once()
            except Exception:                 # a supervisor that dies is a room leak, silently
                log.exception("room sweep failed — rooms may be surviving their grace window")

    def sweep_once(self) -> list[str]:
        """One pass over the live actors; returns what it reaped.

        Split out from `_sweep` so a test can advance a FakeClock and call this, instead of waiting
        out a 90 s grace in real time. It walks the ACTORS and not the rooms because the actor is
        what must be stopped: a room in `rooms` with no actor cannot hurt anyone, and today the two
        are always added and dropped together (`create_room`, `reap`) — if that ever stops being
        true, this is the loop to read.
        """
        reaped = []
        now = self.clock.now()
        for code in list(self.actors):
            if not self.is_orphaned(code):
                self.orphaned_since.pop(code, None)    # somebody is back: the window restarts
                continue
            since = self.orphaned_since.setdefault(code, now)
            if now - since >= self.grace_ms:
                self.reap(code)
                reaped.append(code)

        # A room that left the registry by some route that did not come through `reap` must not keep
        # a window either — codes are random so the collision is unreachable, but a stale entry
        # would be the one thing here that could outlive a room.
        for code in list(self.orphaned_since):
            if code not in self.actors:
                del self.orphaned_since[code]
        return reaped

    def is_orphaned(self, code: str) -> bool:
        """No CONNECTED player. `connected`, not seats: a room whose whole roster left is empty for
        every purpose this class has, and ws.py counts the same way at 4004 (#L351)."""
        room = self.rooms.get(code)
        if room is None:
            return True
        return not any(p.connected for p in room.players.values())

    # --- teardown ------------------------------------------------------------------

    def reap(self, code: str) -> bool:
        """Stop the actor and drop the room from every registry. True if there was one to stop.

        Called from two places that must agree (#L75 names both): the TTL above, and `close_room`
        on the socket. No frame is sent — the case this exists for has no one left to receive one,
        and `close_room` has already broadcast its own `room_closed` before it gets here. The bus is
        emptied by seat rather than by room because `unregister` is the API the bus has, and it is
        idempotent; a reaped room normally has no queues left in it at all, since a socket that
        died unregisters itself in the endpoint's finally.
        """
        self.orphaned_since.pop(code, None)
        actor = self.actors.pop(code, None)
        room = self.rooms.pop(code, None)
        self.seqs.pop(code, None)
        if room is not None:
            for player_id in room.players:
                self.bus.unregister(code, player_id)
        if actor is None:
            return False
        actor.stop()                            # both halves: the parked task and the armed timer
        return True

    def shutdown(self) -> None:
        """Every room, now. F6 needs this — #L75: "F6 also needs it, because `SIGTERM` has to reach
        every room" — and until F6 exists, main.py's lifespan `finally` calls it, which is what
        stops a room task outliving the app. F6's part is the `room_closed` broadcast for each room
        on the way out; that is deliberately not guessed at here."""
        self.stop()
        for code in list(self.actors):
            self.reap(code)
