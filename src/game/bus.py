"""Who is listening: one asyncio.Queue per live connection, filed under its room.

It knows nothing about sockets — game logic hands it events and never learns a WebSocket exists.
A missing queue is normal, not an error: the roster owns membership, the bus owns attention, and
between a dropped connection and the supervisor's TTL those two disagree by design.
"""

import asyncio
from collections import defaultdict


class InProcessBus:
    """Two levels, room then player, because both delivery modes are real: a lobby event belongs to
    every queue of one room, a refusal to the one player who caused it.

    Room-scoped rather than process-wide for two reasons that only appeared together: lobby A's roster
    would render in lobby B, and `room_closed` is obeyed — `ws.py`'s write() hangs the socket up on one
    — so a process-wide broadcast lets one host's close_room disconnect every client in the process.
    """

    def __init__(self):
        self.rooms: dict[str, dict[str, asyncio.Queue]] = defaultdict(dict)

    def register(self, room_code: str, player_id: str, queue: asyncio.Queue) -> None:
        self.rooms[room_code][player_id] = queue

    def unregister(self, room_code: str, player_id: str) -> None:
        """Drop one queue. Idempotent, and tolerates a room that is already gone."""
        seats = self.rooms.get(room_code)
        if seats is None:
            return
        seats.pop(player_id, None)
        if not seats:
            del self.rooms[room_code]      # empty rooms must not accumulate in the registry

    def broadcast(self, room_code: str, event, exclude: str | None = None) -> None:
        """Every queue of one room. `exclude` skips the newcomer, who is not announced to themselves."""
        for pid, queue in self.rooms.get(room_code, {}).items():
            if pid != exclude:
                queue.put_nowait(event)

    def send(self, room_code: str, player_id: str, event) -> None:
        """One player of one room: a refusal, which must not reach their peers. Dropped silently if
        that seat has no queue — disconnected, still seated, nothing to deliver to.
        """
        queue = self.rooms.get(room_code, {}).get(player_id)
        if queue is not None:
            queue.put_nowait(event)
