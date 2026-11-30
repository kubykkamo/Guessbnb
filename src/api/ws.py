"""The /ws endpoint. F2 step 5 — two tasks per connection, a room task, and clean goodbyes.

The endpoint's whole judgement is: which socket did this frame arrive on, and which sockets
does the answer belong to. No game logic here — legality is Room.handle()'s (#L24) — and no
DB and no clock arithmetic either. What does live here: the socket, the two tasks, the
routing, and the outbound snapshot. The routing is room-scoped since step 5 — the bus keys
queues by (room_code, player_id), so one lobby's events reach exactly one lobby — and every
fan-out here says which room it means.

Still absent, each owed to a step that is named rather than guessed at:
  * write() assumes it owns the socket's goodbye. If the socket dies while an event is queued,
    send_text raises and the exception travels out through asyncio.wait's task.result() —
    uvicorn logs a 500 and the client sees 1006 where a quiet return would do.
  * RoomSupervisor, promised on app.state by #L166 and never built: nothing reaps a ghost seat
    or a room task whose last player left. Idle cleanup is F4. MAX_PLAYERS counts *connected*
    players, so ghosts can no longer lock a room against joins — they still hold a seat, and
    in a game, a score.
  * 4003 is wired and correct but unreachable in F2 — no F2 command leaves LOBBY. Proven at
    Room level until F3, per the 4003 paradox in f2_steps.md step 6.
"""

import asyncio
import secrets
import time
import uuid
import traceback


from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from src.game.bus import InProcessBus
from src.config import CODE_ALPHABET, ROOM_CODE_LENGTH, MAX_PLAYERS
from src.game.protocol import (
    CmdCreateRoom, CmdJoinRoom, CmdSetSettings,
    EvtError, EvtPlayerJoined, EvtRoomJoined, 
    ErrorPayload, PlayerPayload, EvtLobbyUpdated, 
    LobbyUpdatedPayload, RoomJoinedPayload, YouPayload, CmdLeaveRoom, CmdCloseRoom,
    decode_command, encode, EvtPlayerLeft, EvtRoomClosed, RoomClosedPayload
)
from src.game.state import (Phase, Player, Room, SetSettings, 
LobbyUpdated, Error, PeerLeft, PlayerLeft)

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
        case PlayerLeft(player_id=pid, display_name=dn):
            return EvtPlayerLeft(seq=_next_seq(app, room.room_code),
                                 data=PlayerPayload(player_id=pid,display_name=dn))
        
        case _ as unknown:
            print(f"[ws] unmapped event: {type(unknown).__name__}")
            return None

def _send_to_room(ws, room: Room, cmd) -> bool:
    """Hand a command to the room's own task. False if the room is gone.

    Returns rather than raises, because close_room deletes the queue and a guest can be holding
    a `room` reference to a room that no longer exists. Letting that raise KeyError would kill
    read() mid-request and take the socket down with it.
    """
    target = ws.app.state.room_queues.get(room.room_code)
    if target is None:
        return False
    target.put_nowait(cmd)
    return True


async def _room_gone(ws, q: asyncio.Queue) -> None:
    """Answer, then end this connection cleanly — the room was closed under it.

    The order matters: the refusal and the None sentinel go in first, so write() delivers the
    error and returns before close(). Exiting read() with a KeyError instead would leave the
    endpoint without a close frame and the client would see 1006, "the connection died".
    """
    q.put_nowait(_refuse("ROOM_CLOSED", "this room no longer exists"))
    q.put_nowait(None)
    await asyncio.sleep(0)     # let write() run: it drains the queue (refusal, then None, then
                               # returns). Without the yield close() wins the race and the client
                               # sees a bare 1000 with no idea why.
    await ws.close(code=1000, reason="room closed")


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
        event = await queue.get()
        if event is None:
            return
        await ws.send_text(encode(event))
        if isinstance(event, EvtRoomClosed):
            await ws.close(code=1000, reason=event.data.reason)
            return


async def read(ws: WebSocket, connection: dict) -> None:
    """The connection's first task: receive, route, hand whatever comes back to the queue.

    No branch calls ws.send_text any more — every one of them ends in a put, which is the
    visible half of splitting a connection in two.
    """
    room: Room | None = None
    me: Player | None = None
    q = connection["queue"]              # this socket's own mailbox, shared with write()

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
                    ws.app.state.bus.register(code, me.player_id, q)
                    ws.app.state.room_queues[code] = asyncio.Queue()
                    ws.app.state.room_tasks[code] = asyncio.create_task(
                        room_loop(ws.app, room, ws.app.state.room_queues[code]))
                    connection["player_id"] = me.player_id
                    connection["room_code"] = room.room_code
                    q.put_nowait(_joined(ws.app, room, me))
                    # nobody to tell yet — the creator is the only seat, and excluded below
                    # because room_joined already listed them. This is a no-op today and correct
                    # the moment a second room exists.
                    ws.app.state.bus.broadcast(code, _player_joined(ws.app, room, me),
                                               exclude=me.player_id)

            case CmdJoinRoom(data=d):
                # code looked up exactly as typed — no strip, no case-folding. Decided
                # and left open on 28 Nov, see devlog 2026-11-28-01.
                if room is not None:
                    q.put_nowait(_refuse("ALREADY_SEATED", "this socket already holds a seat"))
                elif (target := ws.app.state.rooms.get(d.code)) is None:
                    q.put_nowait(_refuse("NO_ROOM", f"no room {d.code}"))
                elif target.phase is not Phase.LOBBY:        # #L100: anyone, phase == LOBBY
                    # accept, then hang up with a reason — the only way to tell a client WHY,
                    # since a WebSocket has no status codes. Wired and correct, but unreachable
                    # in F2: no F2 command leaves LOBBY, so nothing can be proven here until F3
                    # makes the phase reachable. The 4003 paradox, f2_steps.md step 6.
                    await ws.close(code=4003, reason="room already running")
                    q.put_nowait(None)
                    return
                elif sum(p.connected for p in target.players.values()) >= MAX_PLAYERS:
                    # connected, not seated: config.py calls MAX_PLAYERS "Connected players
                    # (3 / 10)", and nothing reaps ghosts until F4's TTL — counting seats here
                    # would let a room that churned become permanently unjoinable.
                    await ws.close(code=4004, reason="room full")
                    q.put_nowait(None)
                    return

                else:
                    room = target
                    me = _seat(room, d.display_name)
                    ws.app.state.bus.register(room.room_code, me.player_id, q)
                    connection["player_id"] = me.player_id
                    connection["room_code"] = room.room_code
                    q.put_nowait(_joined(ws.app, room, me))
                    # fan-out: the other tab learns about this seat unasked, which is
                    # acceptance bullet 1. The newcomer is excluded — room_joined already
                    # announced them, and a client that receives its own arrival renders a
                    # phantom. Both halves of devlog 2026-11-29-03's deferred pair, done here.
                    ws.app.state.bus.broadcast(room.room_code, _player_joined(ws.app, room, me),
                                               exclude=me.player_id)
            
            case CmdSetSettings(data=d):
                if room is None:
                    q.put_nowait(_refuse("NOT_SEATED", "Not in a room."))
                elif not _send_to_room(ws, room, SetSettings(player_id=me.player_id,
                                                             city=d.city, rounds=d.rounds)):
                    await _room_gone(ws, q)
                    return

            case CmdLeaveRoom(data=d):
                if room is None:
                    q.put_nowait(_refuse("NOT_SEATED", "Not in a room."))
                else:
                    ws.app.state.bus.unregister(room.room_code, me.player_id)
                    # ignored if the room is already closed — there is nobody left to tell
                    _send_to_room(ws, room, PeerLeft(player_id=me.player_id))
                    await ws.close(code=1000, reason="left room")
                    q.put_nowait(None)
                    return
            case CmdCloseRoom(data=d):
                if room is None:
                    q.put_nowait(_refuse("NOT_SEATED", "Not in a room."))
                elif not me.is_host:
                    q.put_nowait(_refuse("NOT_HOST", "only host can close a room"))
                else:
                    code = room.room_code
                    # every socket of THIS room, and each one's write() hangs itself up on it.
                    # Deliberately not exclude=me: the host asked for the room to end too.
                    ws.app.state.bus.broadcast(code, EvtRoomClosed(
                        seq=_next_seq(ws.app, code),
                        data=RoomClosedPayload(reason="closed_by_host")))
                    task = ws.app.state.room_tasks.pop(code, None)
                    if task is not None:
                        task.cancel()
                    ws.app.state.rooms.pop(code, None)
                    ws.app.state.room_queues.pop(code, None)
                    ws.app.state.seqs.pop(code, None)
                    

                                                                                                                               
            # Everything left on the wire belongs to a later phase, and is told so rather than
            # going quietly: start_game, submit_guess, next_round and their timer are F3, resume
            # is F4's reduced rejoin, token_refresh is F5's seat upgrade.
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
                    # a refusal is private: F2's acceptance turns on the peer seeing nothing
                    app.state.bus.send(room.room_code, cmd.player_id, wire_evt)
                else:
                    app.state.bus.broadcast(room.room_code, wire_evt)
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
    connection = {"queue": asyncio.Queue(), "player_id": None, "room_code":None}
    write_task = asyncio.create_task( write(ws, connection))
    read_task = asyncio.create_task(read(ws, connection))
    try:
        # f2_steps.md #L131 spells this as gather(read(), write()), and #L48's ban is on
        # gathering ACROSS GAME LOGIC — these are still the two halves of one connection. But
        # gather waits for both, and both never finish: it does not cancel a sibling, so a dead
        # read left write() parked on queue.get() holding a dead socket. wait(FIRST_COMPLETED)
        # returns as soon as either half ends, and task.result() re-raises its exception here
        # instead of swallowing it, so the finally below can do the one thing that actually
        # works: cancel both.
        done, _ = await asyncio.wait({read_task, write_task},
                                     return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()

    except WebSocketDisconnect:
        # The tidy half happens in the finally below, which runs for a clean leave_room just as
        # happily as for a vanished tab. What this arm adds is only the distinction: the player
        # left without saying so, so the roster keeps them with connected=False (#L73) and the
        # round stops waiting on them — while a leave_room drops them out of the bus entirely.
        print("[ws] socket gone, seat", connection["player_id"] or "-")

    finally:
        write_task.cancel()
        read_task.cancel()
        pid = connection["player_id"]
        code = connection["room_code"]
        if pid is not None and code is not None:
            ws.app.state.bus.unregister(code, pid)

        if pid is not None and code in ws.app.state.room_queues:
            ws.app.state.room_queues[code].put_nowait(PeerLeft(player_id=pid))
        