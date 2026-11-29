"""The /ws endpoint. F2 step 2 — create_room and join_room, one client only.

The endpoint's whole judgement is: which socket did this frame arrive on, and which
socket does the answer belong to. No game logic here — legality is Room.handle()'s
(#L24) — and no DB and no clock arithmetic either. What does live here: the socket, the
read loop, the routing, and the outbound snapshot.

Two deliberate absences, both owed to a later step rather than missed:
  * no fan-out. Every reply goes back to the socket that asked, so two tabs on one code
    do NOT see each other. That is step 2 passing, not failing — step 3 adds bus.py.
  * no RoomSupervisor, which #L166 promised on app.state back in F0. For a lobby a plain
    dict plus explicit close_room is enough; idle cleanup is F4 (trap #4).
"""

import secrets
import time
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from src.config import CODE_ALPHABET, ROOM_CODE_LENGTH
from src.game.protocol import (
    CmdCreateRoom, CmdJoinRoom,
    EvtError, EvtRoomJoined, ErrorPayload, RoomJoinedPayload, YouPayload,
    decode_command, encode,
)
from src.game.state import Phase, Player, Room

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
            {"player_id": p.player_id, "display_name": p.display_name,
             "is_host": p.is_host, "connected": p.connected, "score": p.score}
            for p in room.players.values()
        ],
    }


def _next_seq(app, code: str) -> int:
    """The room's monotonic event number (#L94).

    Nothing reads it until resume in F4, whose acceptance is "0 duplicate seq, 0 gaps"
    (#L214) — cheap only if the counter exists from the first event (trap #2). Kept beside
    the room instead of on the Room dataclass, because state.py is F1's finished file and
    F2 does not claim it; moves into bus.py with the fan-out in step 3.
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


def _refuse(code: str, message: str) -> EvtError:
    """seq 0 means "not a room event" — protocol.py's own note on EvtError.seq."""
    return EvtError(data=ErrorPayload(code=code, message=message))


# --- the endpoint --------------------------------------------------------------------

@router.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await ws.accept()

    # The socket IS the session. These two locals are the only place a connection knows
    # who it is — nothing sent back by the client, so nothing to forge. `me` is the whole
    # Player, not just the id: the reply needs role and display_name from the same object.
    room: Room | None = None
    me: Player | None = None

    try:
        while True:
            raw = await ws.receive_text()
            print("<<", raw)                             # socket bugs are ordering bugs

            match decode_command(raw):

                # too broken to route. Answer and stay open — decode never raises.
                case EvtError() as evt:
                    await ws.send_text(encode(evt))

                case CmdCreateRoom(data=d):
                    if room is not None:
                        await ws.send_text(encode(
                            _refuse("ALREADY_SEATED", "this socket already holds a seat")))
                    elif (code := _new_code(ws.app.state.rooms)) is None:
                        await ws.send_text(encode(
                            _refuse("CODE_UNAVAILABLE", "no free code after retries")))
                    else:
                        room = Room(room_code=code, clock=_SystemClock())
                        ws.app.state.rooms[code] = room          # the registry, not the DB
                        me = _seat(room, d.display_name, host=True)
                        await ws.send_text(encode(_joined(ws.app, room, me)))

                case CmdJoinRoom(data=d):
                    # code looked up exactly as typed — no strip, no case-folding. Decided
                    # and left open on 28 Nov, see devlog 2026-11-28-01.
                    if room is not None:
                        await ws.send_text(encode(
                            _refuse("ALREADY_SEATED", "this socket already holds a seat")))
                    elif (target := ws.app.state.rooms.get(d.code)) is None:
                        await ws.send_text(encode(
                            _refuse("NO_ROOM", f"no room {d.code}")))
                    elif target.phase is not Phase.LOBBY:        # #L100: anyone, phase == LOBBY
                        # Step 5 turns this branch into close(code=4003) — accept, then
                        # hang up with a reason, which is the only way to say why. Until
                        # close codes exist it answers as the state guard that it is.
                        await ws.send_text(encode(_refuse(
                            "INVALID_STATE", f"{target.phase.value}: needs LOBBY")))
                    else:
                        room = target
                        me = _seat(room, d.display_name)
                        await ws.send_text(encode(_joined(ws.app, room, me)))

                # Everything else is a later step's new idea, and is told so rather than
                # going quietly: set_settings lands in step 4, leave_room and close_room
                # in step 5, the game commands in F3.
                case _ as later:
                    await ws.send_text(encode(_refuse(
                        "NOT_YET", f"{type(later).__name__} is wired in a later step")))

    except WebSocketDisconnect:
        # Step 5's job, deliberately not done here: mark connected=False, keep the player
        # in the roster (#L73), broadcast player_left. Today the seat simply stays
        # "connected" forever, which is precisely why step 5 exists.
        print("[ws] socket gone, seat", me.player_id if me else "-")
