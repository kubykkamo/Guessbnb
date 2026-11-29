"""The /ws endpoint. F2 step 3 — a connection is two tasks, events arrive through a bus.

The endpoint's whole judgement is: which socket did this frame arrive on, and which sockets
does the answer belong to. No game logic here — legality is Room.handle()'s (#L24) — and no
DB and no clock arithmetic either. What does live here: the socket, the two tasks, the
routing, and the outbound snapshot.

Still absent, each owed to a step that is named rather than guessed at:
  * disconnect handling. When a client vanishes, read() raises and the write task stays
    parked on queue.get() — gather does not cancel its siblings — so bus.unregister is never
    called. Step 5 owns this, together with connected=False and player_left (#L73).
  * lobby_updated and the room's own command queue (#L48) — step 4.
  * close codes 4003 / 4004 (#L129) — step 5.
  * RoomSupervisor, promised on app.state by #L166 and never built; idle cleanup is F4.
  * fan-out is PROCESS-WIDE, not room-scoped, and so is the newcomer's own player_joined.
    Both are deferred on purpose for step 3, whose check needs exactly one room: see
    devlog 2026-11-29-03. The change when it is made is register(room_code, ...) plus an
    `if pid != me.player_id`, and nothing else.git
"""

import asyncio
import secrets
import time
import uuid
import traceback


from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from src.game.bus import InProcessBus
from src.config import CODE_ALPHABET, ROOM_CODE_LENGTH
from src.game.protocol import (
    CmdCreateRoom, CmdJoinRoom, CmdSetSettings,
    EvtError, EvtPlayerJoined, EvtRoomJoined, 
    ErrorPayload, PlayerPayload, EvtLobbyUpdated, LobbyUpdatedPayload,
    RoomJoinedPayload, YouPayload, decode_command, encode,
)
from src.game.state import Phase, Player, Room, SetSettings, LobbyUpdated, Error

router = APIRouter()

_CODE_RETRIES = 10    # picked. 32^6 codes makes exhaustion unreachable; the bound only
                      # stops the loop hanging if the registry is ever wrong.


class _SystemClock:
    """Epoch-ms clock for real Rooms — the production twin of conftest.py's FakeClock.

    Room requires one (state.py #L116) and until now only the tests had one. Inert in F2:
    nothing in LOBBY reads it, because deadline_ms stays None until a round opens. Moves
    to src/game/room.py in F3, next to the actor that reads it.
    """

    def now(self) -> int:
        return int(time.time() * 1000)


# --- pure helpers: module level on purpose, so step 4's room task and step 6's tests can
# --- reach them without a socket
# -------------------------------------------------------------------------------------

def _new_code(rooms: dict) -> str | None:
    """A free room code, retried on collision. CODE_ALPHABET says nothing about
    collisions (Q-010), so the retry is ours. Takes the registry, so `in` is a key test."""
    for _ in range(_CODE_RETRIES):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(ROOM_CODE_LENGTH))
        if code not in rooms:
            print(code)
            return code
    return None


def _seat(room: Room, display_name: str, *, host: bool = False) -> Player:
    """Put a player in the roster and hand back the seat.

    Room has no create command and no join command (#L98-109 lists neither): seating is
    registry work, not a phase transition, so it happens here and not in handle(). The
    direct write into room.players is planned debt — from step 4 on, only the room's own
    task touches state (#L48).
    """
    player = Player(player_id=str(uuid.uuid4()), display_name=display_name, is_host=host)
    room.players[player.player_id] = player
    return player


def _player_dict(p) -> dict:
    return {"player_id": p.player_id, "display_name": p.display_name,
                 "is_host": p.is_host, "connected": p.connected, "score": p.score}
                


def _snapshot(room: Room) -> dict:
    """What a client is allowed to see, built field by field. Never vars(room) (#L227).

    vars(room) would ship draw and listing — every remaining price in the game — plus
    guesses, which #L127 withholds even in guess_count. Those three are absent because
    this function never names them: a field added to Room stays invisible here until
    added by hand. That is also what makes it safe to reuse as F4's resume fallback
    ("if they slipped out, a full room_state snapshot is sent").
    """
    return {
        "code": room.room_code,
        "phase": room.phase.value,
        "city": room.city,
        "rounds": room.rounds_total,
        "players": [
            _player_dict(p) for p in room.players.values()
        ],
    }


def _next_seq(app, code: str) -> int:
    """The room's monotonic event number (#L94).

    Nothing reads it until resume in F4, whose acceptance is "0 duplicate seq, 0 gaps"
    (#L214) — cheap only if the counter exists from the first event (trap #2).

    It sits on app.state.seqs and not in the bus, even though the bus is where step 3 said it
    would go: the registry is still flat (see bus.py's KNOWN LIMIT), so moving a per-room
    counter into a process-wide object would be the wrong half of the move. Both travel
    together when registration becomes room-scoped.
    """
    seq = app.state.seqs.get(code, 0) + 1
    app.state.seqs[code] = seq
    return seq


def _joined(app, room: Room, me: Player) -> EvtRoomJoined:
    """room_joined — the one reply both create_room and join_room send (#L113).

    Shared so the snapshot and the seq stamp are written once. token is not looked at:
    DEV_AUTH is F6, and an absent token is simply what a guest is.
    """
    return EvtRoomJoined(
        seq=_next_seq(app, room.room_code),
        data=RoomJoinedPayload(
            you=YouPayload(player_id=me.player_id,
                           role="host" if me.is_host else "player",
                           display_name=me.display_name),
            room_state=_snapshot(room),
        ),
    )


def _player_joined(app, room: Room, me: Player) -> EvtPlayerJoined:
    """player_joined — what the room learns when someone is seated (#L123).

    The event step 3 exists to deliver. Stamped from the same room counter as room_joined,
    because #L94 counts events per room and F4's acceptance is "0 duplicate seq, 0 gaps"
    (#L214): an event that skips the counter is a gap, so minting happens here and never at
    the call site. PlayerPayload is shared with player_left and player_reconnected, so step
    5 builds this shape again and F4's a third time.
    """
    return EvtPlayerJoined(
        seq=_next_seq(app, room.room_code),
        data=PlayerPayload(player_id=me.player_id, display_name=me.display_name),
    )


def _refuse(code: str, message: str) -> EvtError:
    """seq 0 means "not a room event" — protocol.py's own note on EvtError.seq."""
    return EvtError(data=ErrorPayload(code=code, message=message))

def _wire(app, room, event):            # state.py event -> wire model, the #L24 mapping
    match event:
        case LobbyUpdated(players=ps, settings=s):
            return EvtLobbyUpdated(seq=_next_seq(app, room.room_code),
                                   data=LobbyUpdatedPayload(
                                       players=[_player_dict(p) for p in ps], settings=s))
        case Error(code=c, message=m):
            return EvtError(data=ErrorPayload(code=c, message=m))
        case _ as unknown:
            print(f"[ws] unmapped event: {type(unknown).__name__}")
            return None

# --- the two tasks of one connection -------------------------------------------------

async def write(ws: WebSocket, connection: dict) -> None:
    """The connection's second task: empty this connection's queue, forever.

    Its own task because one loop cannot read and wait at the same time — the idea this step
    is built around. encode() happens here and not in the bus, so a queue always holds wire
    models and never strings; step 4's room loop will then be able to emit without ever
    learning that sockets exist.
    """
    queue: asyncio.Queue = connection["queue"]
    while True:
        await ws.send_text(encode(await queue.get()))


async def read(ws: WebSocket, connection: dict) -> None:
    """The connection's first task: receive, route, hand whatever comes back to the queue.

    No branch calls ws.send_text any more — every one of them ends in a put, which is the
    visible half of splitting a connection in two.
    """
    room: Room | None = None
    me: Player | None = None
    q = connection["queue"]                       # this socket's own mailbox

    while True:
        raw = await ws.receive_text()
        print("<<", raw)                          # socket bugs are ordering bugs

        match decode_command(raw):

            # too broken to route. Answer and stay open — decode never raises.
            case EvtError() as evt:
                q.put_nowait(evt)

            case CmdCreateRoom(data=d):
                if room is not None:
                    q.put_nowait(_refuse("ALREADY_SEATED", "this socket already holds a seat"))
                elif (code := _new_code(ws.app.state.rooms)) is None:
                    q.put_nowait(_refuse("CODE_UNAVAILABLE", "no free code after retries"))
                else:
                    room = Room(room_code=code, clock=_SystemClock())
                    ws.app.state.rooms[code] = room          # the registry, not the DB
                    me = _seat(room, d.display_name, host=True)
                    # registered BEFORE the first put: a queue registered after the first
                    # send is not listening yet and misses its own room_joined.
                    ws.app.state.bus.register(me.player_id, q)
                    ws.app.state.room_queues[code] = asyncio.Queue()
                    ws.app.state.room_tasks[code] = asyncio.create_task(
                        room_loop(ws.app, room, ws.app.state.room_queues[code]))
                    connection["player_id"] = me.player_id
                    q.put_nowait(_joined(ws.app, room, me))
                    ws.app.state.bus.broadcast(_player_joined(ws.app, room, me))

            case CmdJoinRoom(data=d):
                # code looked up exactly as typed — no strip, no case-folding. Decided
                # and left open on 28 Nov, see devlog 2026-11-28-01.
                if room is not None:
                    q.put_nowait(_refuse("ALREADY_SEATED", "this socket already holds a seat"))
                elif (target := ws.app.state.rooms.get(d.code)) is None:
                    q.put_nowait(_refuse("NO_ROOM", f"no room {d.code}"))
                elif target.phase is not Phase.LOBBY:        # #L100: anyone, phase == LOBBY
                    # Step 5 turns this branch into close(code=4003) — accept, then hang up
                    # with a reason, which is the only way to say why. Until close codes
                    # exist it answers as the state guard that it is.
                    q.put_nowait(_refuse(
                        "INVALID_STATE", f"{target.phase.value}: needs LOBBY"))
                else:
                    room = target
                    me = _seat(room, d.display_name)
                    ws.app.state.bus.register(me.player_id, q)
                    connection["player_id"] = me.player_id
                    q.put_nowait(_joined(ws.app, room, me))
                    # fan-out: the other tab learns about this seat unasked, which is
                    # acceptance bullet 1. Unfiltered on purpose this step — the newcomer
                    # receives its own player_joined, and a second room would too. Both go
                    # with room-scoped registration; see the module docstring, devlog -03.
                    ws.app.state.bus.broadcast(_player_joined(ws.app, room, me))
            
            case CmdSetSettings(data=d):
                if room is None:
                    q.put_nowait(_refuse("NOT_SEATED", "Not in a room."))
                else:
                    ws.app.state.room_queues[room.room_code].put_nowait(SetSettings(player_id=me.player_id,
                    city=d.city, rounds=d.rounds))
                                                                                                                               
            # Everything else is a later step's new idea, and is told so rather than going
            # quietly: set_settings lands in step 4, leave_room and close_room in step 5,
            # the game commands in F3.
            case _ as later:
                q.put_nowait(_refuse(
                    "NOT_YET", f"{type(later).__name__} is wired in a later step"))


async def room_loop(app, room: Room, queue: asyncio.Queue) -> None:
    while True:
        cmd = await queue.get()
        try:
            events = await room.handle(cmd)
            for evt in events:
                wire_evt = _wire(app, room, evt)
                if wire_evt is None:
                    continue
                if isinstance(wire_evt, EvtError):
                    app.state.bus.send(cmd.player_id, wire_evt)
                else:
                    app.state.bus.broadcast(wire_evt)
        except Exception:
            traceback.print_exc()
            
                    

# --- the endpoint --------------------------------------------------------------------

@router.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await ws.accept()

    # The socket IS the session: this dict is the only place a connection knows who it is,
    # and none of it arrived from the client, so none of it can be forged. The queue is built
    # here, before either task starts, because a task that registered after its first send
    # would miss its own room_joined.
    connection = {"queue": asyncio.Queue(), "player_id": None}

    try:
        # The one gather the roadmap allows (#L48): the two halves of ONE connection, never
        # a gather across game logic.
        await asyncio.gather(read(ws, connection), write(ws, connection))

    except WebSocketDisconnect:
        # Step 5's job, deliberately not done here: unregister this queue, mark
        # connected=False, keep the player in the roster (#L73), broadcast player_left. Worth
        # knowing before then — gather does NOT cancel write(), so at this moment the write
        # task is still parked on queue.get() holding a dead socket. unregister alone is
        # therefore not enough, and step 5 wants the sibling cancel as well.
        print("[ws] socket gone, seat", connection["player_id"] or "-")
