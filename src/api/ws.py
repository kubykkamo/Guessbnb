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
import uuid

from src.game.room import RoomActor, SystemClock
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from src.game.bus import InProcessBus
from src.config import CODE_ALPHABET, ROOM_CODE_LENGTH, MAX_PLAYERS
from src.game.protocol import (
    CmdCreateRoom, CmdJoinRoom, CmdSetSettings, CmdStartGame,
    EvtError, EvtPlayerJoined, EvtRoomJoined, 
    ErrorPayload, PlayerPayload, EvtLobbyUpdated, 
    LobbyUpdatedPayload, RoomJoinedPayload, YouPayload, CmdLeaveRoom, CmdCloseRoom,
    decode_command, encode, EvtPlayerLeft, EvtRoomClosed, RoomClosedPayload,
    EvtGameStarted, GameStartedPayload, EvtRoundStarted, RoundStartedPayload,
    CmdSubmitGuess, EvtGuessAck, GuessAckPayload, EvtGuessCount, GuessCountPayload,
    EvtRoundEnded, RoundEndedPayload, CmdNextRound, EvtGameFinished, GameFinishedPayload
)
from src.game.selection import NotEnoughListings, select_game_listings
from src.game.state import (GameFinished, GameStarted, GuessAck, GuessCount, NextRound, Phase,
                            Player, Room, RoundEnded, RoundStarted, SetSettings, LobbyUpdated,
                            Error, PeerLeft, PlayerLeft, StartGame, SubmitGuess)
from src.models.listing_public import ListingPublic

router = APIRouter()

_CODE_RETRIES = 10    # picked. 32^6 codes makes exhaustion unreachable; the bound only
                      # stops the loop hanging if the registry is ever wrong.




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
        case GameStarted(rounds_total=rt, city=city):
            return EvtGameStarted(seq=_next_seq(app, room.room_code),
                                  data=GameStartedPayload(rounds_total=rt, city=city))

        case GuessAck(round_no=rn):
            # A receipt (#L119): publish() hands this frame to the guesser alone. It still takes a
            # number from the room's counter, because seq is the ROOM's monotonic event number
            # (#L94) and "minted from the first event" (#L211) — what is private about a receipt is
            # its delivery, not its numbering. A peer watching only its own frames therefore sees a
            # gap; nothing reads gaps until a replay buffer exists, and that was cut (#L289).
            return EvtGuessAck(seq=_next_seq(app, room.room_code),
                               data=GuessAckPayload(round_no=rn))

        case GuessCount(n=n, of=of):
            # The only guess-shaped thing the rest of the room ever gets: two counts, never a value
            # (#L127). Both numbers come from state.py — `of` is CONNECTED players, which is the
            # difference between "waiting for 1" and "waiting for a ghost" (trap 6). Recomputing it
            # here from len(room.players) is the same mistake as counting seats for 4004.
            return EvtGuessCount(seq=_next_seq(app, room.room_code),
                                 data=GuessCountPayload(n=n, of=of))

        case RoundEnded(actual_price=ap, results=rs, standings=st):
            # Mapped a step early: the card lists RoundEnded under step 6, but step 5's Check is
            # "round_ended arrives immediately, long before the timer, with both results" — without
            # this branch that sentence cannot be observed at all. `round` and `deadline_ms` ride on
            # the state event since step 3 and have nowhere to go here: RoundEndedPayload has no
            # such field, so the client still cannot tell WHICH round ended. Left as an open
            # question rather than fixed sideways into the wire.
            return EvtRoundEnded(seq=_next_seq(app, room.room_code),
                                 data=RoundEndedPayload(actual_price=ap, results=rs, standings=st))

        case GameFinished(standings=st, persisted=persisted):
            # The frame that ends the game, and the reason step 3 cancels on this event rather than
            # arming anything: GAME_OVER has no deadline, so a handle still live here would fire into
            # a finished room. `persisted` is False until F6's write exists — the payload says so
            # rather than letting a client assume the standings were saved (#L255).
            return EvtGameFinished(seq=_next_seq(app, room.room_code),
                                   data=GameFinishedPayload(standings=st, persisted=persisted))

        case RoundStarted():
            # The one place the secret is dropped, so it is the one place worth over-explaining.
            # ListingPublic has no price FIELD, which is why `exclude` is belt-and-braces rather
            # than the mechanism — and EvtRoundStarted around it is not decoration: protocol.py
            # types `listing` as a bare dict (trap 4), so this construction plus step 8's test is
            # the entire wall between a renamed field and a leaked answer.
            public = ListingPublic(**event.listing.model_dump(exclude={"price"}))
            return EvtRoundStarted(
                seq=_next_seq(app, room.room_code),
                data=RoundStartedPayload(
                    round_no=event.round_no,        # the number …
                    round=event.round,              # … and the token. Equal only in round 1 (#L7)
                    rounds_total=event.rounds_total,
                    listing=public.model_dump(),
                    photos=[{"image_url": p.image_url, "display_order": p.display_order}
                            for p in event.photos],  # display_order is what says which is the cover
                    deadline_ms=event.deadline_ms))
        case _ as unknown:
            print(f"[ws] unmapped event: {type(unknown).__name__}")
            return None

def _send_to_room(ws, room: Room, cmd) -> bool:
    """Hand a command to the room's own task. False if the room is gone.

    Returns rather than raises, because close_room deletes the queue and a guest can be holding
    a `room` reference to a room that no longer exists. Letting that raise KeyError would kill
    read() mid-request and take the socket down with it.
    """
    target = ws.app.state.actors.get(room.room_code)
    if target is None:
        return False
    target.submit(cmd)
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
                    room = Room(room_code=code, clock=SystemClock())
                    ws.app.state.rooms[code] = room

                    me = _seat(room, d.display_name, host=True)

                    ws.app.state.bus.register(code, me.player_id, q)

                    actor = RoomActor(
                        room,
                        lambda cmd, events: publish(ws.app, room, cmd, events)
                    )
                    ws.app.state.actors[code] = actor
                    actor.start()

                    connection["player_id"] = me.player_id
                    connection["room_code"] = room.room_code

                    q.put_nowait(_joined(ws.app, room, me))

                    ws.app.state.bus.broadcast(
                        code,
                        _player_joined(ws.app, room, me),
                        exclude=me.player_id
                    )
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

            case CmdSubmitGuess(data=d):
                if room is None:
                    q.put_nowait(_refuse("NOT_SEATED", "Not in a room."))
                elif not _send_to_room(ws, room, SubmitGuess(player_id=me.player_id,
                                                             round=d.round, price=d.price)):
                    await _room_gone(ws, q)
                    return
                # `d.round` is the TOKEN from round_started, not the round number — equal only in
                # round 1, which is what makes every bug here look fine exactly once (trap 7). The
                # token check and STALE_ROUND are state.py's; the guess value goes no further than
                # the room, and guess_count is what the rest of the room is allowed to see (#L127).

            case CmdNextRound():
                if room is None:
                    q.put_nowait(_refuse("NOT_SEATED", "Not in a room."))
                elif not _send_to_room(ws, room, NextRound(player_id=me.player_id)):
                    await _room_gone(ws, q)
                    return
                # No payload, no host check, no phase check — all three are state.py's, and the
                # phase one matters most here: next_round is only legal in REVEALING, so a host who
                # presses it during a round is refused rather than skipping their own game. Against
                # the timer it is only ever a SHORTENING: the reveal deadline already exists (step 3),
                # this hands over and the new RoundStarted re-arms the one handle.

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
                    
                    actor = ws.app.state.actors.pop(code, None)
                    if actor is not None:
                        actor.stop()

                    ws.app.state.rooms.pop(code, None)
                    
                    ws.app.state.seqs.pop(code, None)
                    
            case CmdStartGame():
                if room is None:
                    q.put_nowait(_refuse("NOT_SEATED", "Not in a room."))
                else:
                    try:
                        # conn, not db: main.py's lifespan names it conn (and every repository
                        # takes it positionally). The host guard is state.py's job, not ours —
                        # which means a guest pressing start really does spend one query here.
                        # That is the card's ordering (#L199: do not re-check), so it is noted,
                        # not fixed: the budget in #L204 counts a game, not an intrusion.
                        drawn = await select_game_listings(
                            ws.app.state.conn,
                            city=room.city,
                            rounds=room.rounds_total,
                        )
                    except NotEnoughListings as exc:
                        q.put_nowait(_refuse("NOT_ENOUGH_LISTINGS", str(exc)))
                    else:
                        _send_to_room(
                            ws,
                            room,
                            StartGame(player_id=me.player_id, listings=drawn),
                        )
                    
                                                                    
            # Everything left on the wire belongs to a later phase, and is told so rather than
            # going quietly: resume is F4's reduced rejoin, token_refresh is F5's seat upgrade.
            # The game's own four commands are all wired as of F3 step 6 — if one of them ever
            # lands here again, the game silently stopped working, so this is worth a look.
            case _ as later:
                q.put_nowait(_refuse(
                    "NOT_YET", f"{type(later).__name__} is wired in a later step"))

async def publish(app, room: Room, cmd, events) -> None:

    for evt in events:
        wire_evt = _wire(app, room, evt)
        if wire_evt is None:
            continue
        if isinstance(wire_evt, (EvtError, EvtGuessAck)):
            # Two frames have exactly one recipient, and they are private for different reasons.
            # A refusal: F2's acceptance turns on the peer seeing nothing. A receipt: guess_ack is
            # "your guess landed" (#L119), which means nothing to anybody else — the room learns
            # the same fact from guess_count, and learns it without the value (#L127).
            # Everything else in the codec is a room event and is broadcast.
            app.state.bus.send(room.room_code, cmd.player_id, wire_evt)
        else:
            app.state.bus.broadcast(room.room_code, wire_evt)



                    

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

        if pid is not None and code in ws.app.state.actors:
            ws.app.state.actors[code].submit(PeerLeft(player_id=pid))