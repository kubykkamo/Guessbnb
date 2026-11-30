"""Who is listening: one asyncio.Queue per live connection, filed under its room.

F2 step 3 introduced this as `InProcessBus` (#L191); the room scoping arrived in step 5, when
close_room gave the flat version a consequence. Lives under src/game/ because #L189 puts the bus
there, next to the state it delivers — not under src/api/, which is the socket side of the house.
It knows nothing about sockets, which is the point: game logic hands it events and never learns a
WebSocket exists (#L24), and swapping this class for Redis pub/sub is the reason the roadmap
calls it a protocol (#L24).

Queues, not sockets — a seat with no queue is a disconnected player still in the roster (#L73),
so every delivery treats a missing queue as normal: the roster owns membership, this only owns
attention, and the two disagree by design between a dropped connection and F4's TTL.
"""

import asyncio
from collections import defaultdict


class InProcessBus:
    """Two levels — room, then player — because both delivery modes are real: a lobby event
    belongs to every queue of ONE room, an error belongs to the one player who caused it.

    Room-scoped, not process-wide, for two reasons that only became visible together:

      * lobby A's roster must not land in lobby B's sockets, where a client would cheerfully
        render A's players as B's lobby; and
      * room_closed is obeyed — ws.py's write() hangs the socket up when it sends one — so a
        process-wide broadcast lets one host's close_room disconnect every client in the
        process. Measured 2026-11-30: host of room A calls close_room, the host of an unrelated
        room B receives room_closed and drops.

    A player is assumed to hold one seat in one room, which ws.py enforces at the socket: one
    connection, one seat, so there is nothing here to keep in sync.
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
        """Every queue of one room. `exclude` skips one player, which the join fan-out uses so a
        newcomer is not announced to themselves — `room_joined` already listed them.
        """
        for pid, queue in self.rooms.get(room_code, {}).items():
            if pid != exclude:
                queue.put_nowait(event)

    def send(self, room_code: str, player_id: str, event) -> None:
        """One player of one room: a refusal, which must not reach their peers (#L129's error is
        per-player, and the F2 acceptance turns on exactly that). Silently dropped if that seat
        has no queue — disconnected, still seated, nothing to deliver to.
        """
        queue = self.rooms.get(room_code, {}).get(player_id)
        if queue is not None:
            queue.put_nowait(event)
