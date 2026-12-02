"""The actor: one room, one queue, one task. F3 step 2, the card's `src/game/room.py` (#L198).

Everything about *running* a room lives here; everything about *speaking* to a socket stays in
api/ws.py. The actor therefore does not know how to build an event: `emit` is handed in by the
side that does, which is what keeps #L24's rule intact after the move — game logic never sees a
socket, and now never imports the file that does.

Step 3 added the third member: one `call_at` handle, armed from the events a command produced.
The timer has no authority — it is a producer of `DeadlineReached`, pushed into the same queue a
guess arrives on, and `handle()` throws it away if the token is stale (#L171).

F4's `RoomSupervisor` (#L75, promised in F0 and never built) belongs in this file too: it is the
thing that knows how to reach an actor and stop it.
"""

import time
import asyncio
import traceback

from src.game.state import DeadlineReached, GameFinished, Room, RoundEnded, RoundStarted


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
                traceback.print_exc()         # a dead task is a room that hangs, not an error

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
