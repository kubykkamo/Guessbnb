"""The actor: one room, one queue, one task, plus `RoomSupervisor`, which reaps orphaned rooms.

Running a room is here; speaking to a socket is in `api/ws.py`. `emit` is injected so this module
never imports the transport.

The `call_at` handle has no authority: it is a producer of `DeadlineReached`, queued like any other
command, and a stale round token makes `handle()` discard it.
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
    """Epoch milliseconds, not the monotonic seconds `loop.time()` speaks: `deadline_ms` is shown to
    clients, so it must be wall-clock. The timer bridges the gap by scheduling from the remaining
    time, never from `deadline_ms`.
    """

    def now(self) -> int:
        return int(time.time() * 1000)


class RoomActor:
    """Owns one room's queue, its one task and its one deadline handle."""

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
        """The only way in. `room.handle()` is called by the actor's task and nowhere else."""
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
        """Bring the deadline handle in step with the events a command just produced.

        The events are the signal; `room.phase` is never read here. One command can emit a chain, so
        the scan runs backwards and the last event mentioning a deadline wins.

        An event with no deadline leaves the live handle alone. Cancelling on `GuessAck` or
        `PlayerLeft` is how a round ends up never closing: a guess is neither the end of a round nor
        the start of one.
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
    """Reaps rooms with no connected player. Teardown only: one fact per room, one timestamp, one
    `stop()`. It takes the registries as plain dicts so it never holds the FastAPI app.

    `ROOM_GRACE_SECONDS` is both this class's TTL and the window a disconnected player has to
    `resume`; there is one window, not two.

    Reaping is per room, never per absent player — a ghost seat stays in a live room and keeps
    scoring 0.
    """

    def __init__(self, rooms: dict, actors: dict, seqs: dict, bus, *,
                 clock: SystemClock | None = None,
                 grace_ms: int = ROOM_GRACE_SECONDS * 1000,
                 every: float = ROOM_SWEEP_SECONDS):
        """Registries are passed by reference, not looked up: `main.py`'s lifespan owns them. `seqs`
        is included so a reaped room leaves nothing behind — a reused code must not resume at a stale
        event number.
        """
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

        Split from `_sweep` so a test can advance a FakeClock instead of waiting out a 90 s grace. It
        walks the actors, not the rooms, because the actor is what must be stopped; the two are added
        and dropped together.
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
        """No CONNECTED player — `connected`, not seats, the same count ws.py uses for 4004."""
        room = self.rooms.get(code)
        if room is None:
            return True
        return not any(p.connected for p in room.players.values())

    # --- teardown ------------------------------------------------------------------

    def reap(self, code: str) -> bool:
        """Stop the actor and drop the room from every registry. True if there was one to stop.

        Called from the TTL sweep and from `close_room`, which must agree. Sends no frame: the case
        this exists for has no recipient, and `close_room` has already broadcast its own
        `room_closed`. The bus is emptied per seat because that is the bus's API and `unregister` is
        idempotent.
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
        """Every room, now. `main.py`'s lifespan `finally` calls this so no room task outlives the
        app. It sends nothing to the players still connected.
        """
        self.stop()
        for code in list(self.actors):
            self.reap(code)
