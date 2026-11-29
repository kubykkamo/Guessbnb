"""Who is listening: one asyncio.Queue per live connection. F2 step 3, `InProcessBus` (#L191).

Lives under src/game/ because #L189 puts the bus there, next to the state it delivers — not
under src/api/, which is the socket side of the house. It knows nothing about sockets, which is
the point: game logic hands it events and never learns a WebSocket exists (#L24), and swapping
this class for Redis pub/sub is the reason the roadmap calls it a protocol (#L24).

Queues, not sockets — a seat with no queue is a disconnected player still in the roster (#L73),
so delivery must tolerate a missing key rather than assume every seat answers.
"""

import asyncio


class InProcessBus:
    """KNOWN LIMIT, deferred on purpose in F2/step 3: the registry is flat, so `broadcast`
    reaches every connection in the process rather than every player of one room. Correct for
    as long as one room exists, which is all step 3's check needs, and wrong the moment a
    second one opens — lobby A's roster would land in lobby B's sockets.

    The fix, when a second room is real: register(room_code, player_id, queue), a per-room
    lookup in broadcast, and an `exclude=` on the two call sites in ws.py so a newcomer is not
    told about themselves. Nothing else changes.
    """

    def __init__(self):
        self.queues: dict[str, asyncio.Queue] = {}

    def register(self, player_id, queue: asyncio.Queue) -> None:
        self.queues[player_id] = queue

    def unregister(self, player_id) -> None:
        self.queues.pop(player_id, None)

    def broadcast(self, event):
        for queue in self.queues.values():
            queue.put_nowait(event)

    def send(self, player_id, event):
        if player_id in self.queues:
            self.queues[player_id].put_nowait(event)
        else:
            return

    