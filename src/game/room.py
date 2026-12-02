"""The actor: one room, one queue, one task. F3 step 2, the card's `src/game/room.py` (#L198).

Everything about *running* a room lives here; everything about *speaking* to a socket stays in
api/ws.py. The actor therefore does not know how to build an event: `emit` is handed in by the
side that does, which is what keeps #L24's rule intact after the move — game logic never sees a
socket, and now never imports the file that does.

F4's `RoomSupervisor` (#L75, promised in F0 and never built) belongs in this file too: it is the
thing that knows how to reach an actor and stop it.
"""

import time
import asyncio
import traceback

from src.game.state import Room          # and Clock, if you annotate


class SystemClock:                        # was _SystemClock in ws.py; public now that it travels
     def now(self) -> int:
        return int(time.time() * 1000)                            # body: ws.py lines 48-57, unchanged


class RoomActor:
    """Owns one room's queue and its one task (#L48). Step 3 gives it a third member: the
    `loop.call_at` handle for the current deadline."""

    def __init__(self, room: Room, emit):
        self.room, self.emit = room, emit
        self.queue = asyncio.Queue()
        self.task: asyncio.Task | None = None

    def start(self) -> None:
        self.task = asyncio.create_task(self._drain())

    def stop(self) -> None:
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
                await self.emit(cmd, await self.room.handle(cmd))
            except Exception:                 # the actor must outlive any one command
                traceback.print_exc()         # a dead task is a room that hangs, not an error