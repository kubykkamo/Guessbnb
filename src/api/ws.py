"""The /ws endpoint. F2 step 5 — two tasks per connection, a room task, and clean goodbyes.

The endpoint's whole judgement is: which socket did this frame arrive on, and which sockets
does the answer belong to. No game logic here — legality is Room.handle()'s (#L24) — and no
clock arithmetic either. What does live here: the socket, the two tasks, the
routing, and the outbound snapshot.

The rule "no DB here" that this docstring used to state died of neglect, not of decision — `start_game`
has queried the draw through `app.state.conn` since F3 — so it is now written as what is true: three
touches, each in the half of the file that owns it, and none of them inside `Room.handle()`. Resolving a
token at seating and `token_refresh` (`api/auth.py`), and the draw at `start_game`
(`game/selection.py`). A third is coming in F5/4 — the write of a finished game, from `publish`, which is
where the frame that reports `persisted` is built. What stays absolute is the reason the sentence was ever
written: the state machine never sees a connection.
The routing is room-scoped since step 5 — the bus keys
queues by (room_code, player_id), so one lobby's events reach exactly one lobby — and every
fan-out here says which room it means.

Still absent, each owed to a step that is named rather than guessed at:
  * write() assumes it owns the socket's goodbye. If the socket dies while an event is queued,
    send_text raises and the exception travels out through asyncio.wait's task.result() —
    uvicorn logs a 500 and the client sees 1006 where a quiet return would do.
  * RoomSupervisor is built (F4) and lives in game/room.py, on app.state as #L166 asked. It reaps a
    room once nothing in it is connected, after the grace window a departed player has to `resume`.
    What it deliberately does NOT do is drop a ghost seat out of a room that still has somebody in
    it: #L214 wants the round to evaluate "with a ghost seat in the roster", so a ghost keeps its
    seat, keeps scoring 0 for the rounds it misses and appears in the results. MAX_PLAYERS counts
    *connected* players (#L351), which is what stops those ghosts locking the room against joins.
  * 4003 (joining a room that is already running) was the paradox of F2: the guard shipped a phase
    before any command could leave LOBBY, so no socket could ever reach it and it was provable only
    at Room level. F3 removed the unreachability by adding `start_game`, and both ways of proving it
    now exist — `force_phase` for the in-process socket, a real second joiner on `live`.
"""

import asyncio
import logging
import secrets
import uuid

from src.game.room import RoomActor, SystemClock
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from src.api.auth import resolve_user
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
    EvtRoundEnded, RoundEndedPayload, CmdNextRound, EvtGameFinished, GameFinishedPayload,
    CmdResume, EvtPlayerReconnected, CmdTokenRefresh, CmdRestartGame
)
from src.game.selection import NotEnoughListings, select_game_listings
from src.game.state import (GameFinished, GameStarted, GuessAck, GuessCount, NextRound, Phase,
                            Player, Room, RoundEnded, RoundStarted, SetSettings, LobbyUpdated,
                            Error, PeerLeft, PeerReconnected, PlayerLeft, PlayerReconnected,
                            RestartGame, StartGame, SubmitGuess, TokenRefresh)
from src.models.listing_public import ListingPublic
from src.repositories import game_result_repository

router = APIRouter()

# One logger for the whole endpoint, on the root uvicorn tree so it inherits the handler and the
# level the process was started with. `print` was the previous habit and it cost more than it look:
# six bare prints, three of them prefixed `[ws] ` and three not, and no way to raise the level for
# one connection or silence the chatty ones. Nothing else in src/ logs, so this is the pattern.
log = logging.getLogger("guessbnb.ws")

_CODE_RETRIES = 10    # picked. 32^6 codes makes exhaustion unreachable; the bound only
                      # stops the loop hanging if the registry is ever wrong.


# --- pure helpers: module level on purpose, so step 4's room task and step 6's tests can
# --- reach them without a socket
# -------------------------------------------------------------------------------------


def _new_code(rooms: dict) -> str | None:
    """A free room code, retried on collision. CODE_ALPHABET says nothing about
    collisions (Q-010), so the retry is ours. Takes the registry, so `in` is a key test.

    Nothing is printed here: this used to `print(code)` on every create_room, which put every
    room code in the server's stdout — a code is the whole of a room's unauthenticated address.
    """
    for _ in range(_CODE_RETRIES):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(ROOM_CODE_LENGTH))
        if code not in rooms:
            return code
    return None


def _seat(room: Room, display_name: str, *, host: bool = False, user_id: int | None = None) -> Player:
    """Put a player in the roster and hand back the seat.

    Room has no create command and no join command (#L98-109 lists neither): seating is
    registry work, not a phase transition, so it happens here and not in handle(). The
    direct write into room.players is planned debt — from step 4 on, only the room's own
    task touches state (#L48).

    `user_id` rides along for the same reason and gets the same exemption: it is known at
    the moment of seating (the token was resolved by the endpoint, which is the only thing
    holding a DB connection here), and a seat that had to be upgraded one turn after it was
    created would briefly be a guest who is not one — long enough for `record_game` to skip
    them if the game ended inside that beat. Arriving mid-game is the other case and that
    one DOES go through the queue, as `TokenRefresh`.
    """
    player = Player(player_id=str(uuid.uuid4()), display_name=display_name, is_host=host,
                    user_id=user_id)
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
    added by hand. That is what makes it safe to reuse as the answer to `resume`, which
    is what F4 now does with it — the sentence this docstring used to predict.
    """
    return {
        "code": room.room_code,
        "phase": room.phase.value,
        "city": room.city,
        "rounds": room.rounds_total,
        # Added by F4 because #L214 names all three: "resume returns the phase, round number and
        # round token the player is actually in". `phase` was already here. Neither of these two is
        # a secret — the token went out on `round_started` and has to come back on every guess
        # (#L7) — and together with `phase` they are what lets a returning player know which round
        # they are in well enough to guess in it, instead of guessing blind and eating STALE_ROUND.
        #
        # The round's LISTING and its deadline are deliberately not here. #L213 asks for
        # `_snapshot(room)`, which is a room and not a round, and a snapshot that starts carrying a
        # listing is a second redaction boundary to get right next to the one real one (#L127). So a
        # player who comes back mid-round sees the roster and the phase, and learns the rest from the
        # round's own next frame. Recorded as Q-012 rather than patched sideways into the snapshot.
        "round_no": room.round_no,
        "round_token": room.round_token,
        "players": [
            _player_dict(p) for p in room.players.values()
        ],
    }


def _find_seat(app, player_id: str) -> tuple[Room, Player] | None:
    """The room holding this seat id, if any room holds it.

    A scan, and deliberately. `resume` carries no room code: #L213 says the player reconnects "with
    the `player_id` the client kept", and ws.js wrote down the same promise before this command
    existed (`resume { player_id }`, ws.js's note above `rememberYou`). So either the frame grows a
    field the spec does not have, or a `player_id -> room_code` index is added and becomes a fifth
    thing to keep in sync — written on every seat, dropped on every reap, and wrong for the whole
    life of any bug found in either place. Rooms are few, resumes are rare, and a uuid4 cannot be in
    two rooms at once, so the scan is exact, needs no state and cannot drift.

    This is also the whole of F4's seat authentication, and it deserves to be said out loud rather
    than left as an absence: a player_id is a bearer credential nobody proved possession of. F6 made
    tokens real but did not change this — `resume` does not compare a token against the seat it is
    handed, because #L221 mandates the upgrade for `token_refresh` and nothing asks for it here. Anyone
    who guessed a live uuid4 could still sit in that seat and watch. Q-013 stays open.
    """
    for room in app.state.rooms.values():
        if (player := room.players.get(player_id)) is not None:
            return room, player
    return None


def _next_seq(app, code: str) -> int:
    """The room's monotonic event number (#L94).

    Still nothing reads it, and F4 did not change that: the acceptance that would have read it —
    "0 duplicate seq, 0 gaps" — went out with the replay buffer on 2026-11-29 (#L289), and
    `resume` answers with a snapshot instead of a replay, so it never looks at the `last_seq` the
    client sends. The counter stays because it is free and because #L211 wants it minted from the
    first event: it is how a future client finds out it missed something.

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

    Shared so the snapshot and the seq stamp are written once. No token is looked at HERE — seating
    resolved it two lines earlier and the answer went into the seat, not into this frame: an account is
    not something a client is told about anybody but itself, and #L113-125 gives `room_joined` a `you`
    and a roster, neither of which carries one.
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
        case PlayerReconnected(player_id=pid, display_name=dn):
            # The frame #L123 lists and protocol.py has carried since F2 with nothing sending it.
            # Broadcast, not private: the room is who needs to know. It reaches the returning player
            # too — they are registered by now — which is one duplicate line in a client that has no
            # handler for it and shows it in its event log. join_room avoids that with `exclude` at
            # its own call site; there is no call site to exclude from here, because the actor is
            # what noticed, and teaching `publish` to know who asked would be a parameter for one
            # frame nobody renders.
            return EvtPlayerReconnected(seq=_next_seq(app, room.room_code),
                                        data=PlayerPayload(player_id=pid, display_name=dn))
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

        case RoundEnded(actual_price=ap, results=rs, standings=st, deadline_ms=dms):
            # Mapped a step early: the card lists RoundEnded under step 6, but step 5's Check is
            # "round_ended arrives immediately, long before the timer, with both results" — without
            # this branch that sentence cannot be observed at all.
            #
            # `deadline_ms` goes out now, so the reveal can count down to the next round. `round` still
            # has nowhere to go: RoundEndedPayload has no such field, so the client cannot tell WHICH
            # round ended. Still the open item, still not fixed sideways into the wire.
            return EvtRoundEnded(
                seq=_next_seq(app, room.room_code),
                data=RoundEndedPayload(actual_price=ap, results=rs, standings=st, deadline_ms=dms))

        case GameFinished(standings=st, persisted=persisted):
            # The frame that ends the game, and the reason step 3 cancels on this event rather than
            # arming anything: GAME_OVER has no deadline, so a handle still live here would fire into
            # a finished room. `persisted` arrives as the event's default (False) and is OVERWRITTEN by
            # `publish` with what actually happened, one statement below — this mapping is not where the
            # answer is known, and a reader here should not trust the value it constructs. #L255.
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
            # Loud on purpose. `publish` skips a None from here, so a renamed or newly added event
            # does not crash anything — the frame quietly stops existing and the client never learns.
            # That is the failure mode this branch is for, and a print at default log level is how it
            # stayed invisible.
            log.error("unmapped event %s — the frame was dropped and no client will see it",
                      type(unknown).__name__)
            return None

def _rehydrate(app, room: Room) -> list:
    """The frame(s) that put a returning player back into the phase they are actually in.

    `room_joined` answers the question #L214 asks — phase, round number, round token — and it is not
    enough to PLAY: a snapshot of a room does not contain the flat whose price is being guessed, and
    30 s of a round is the whole game from the player's side. This builds that missing frame from the
    room's own fields and it goes to ONE queue, the returner's.

    It goes through `_wire` rather than building a frame here, which is the entire point: the
    `RoundStarted` arm of `_wire` is the single place a `Listing` becomes a `ListingPublic` (#L127),
    and a resume that assembled its own listing payload would put a second redaction boundary beside
    it — one to remember, one to get wrong. Reusing the arm means a resumed frame is redacted exactly
    as the original was, because it IS the original, rebuilt from the same fields.

    The frames take numbers from `_next_seq` like any other, for the reason the `GuessAck` arm gives:
    what is private about these is their delivery, not their numbering.

    Phase by phase:

      * `ROUND_OPEN` — `round_started`, the same one the room saw when the round dealt. The client's
        existing handler paints the photo, the map and the countdown from it, so nothing on the client
        needed learning a new frame.
      * `GAME_OVER` — `game_finished`. A finished room lingers until its grace runs out, and a player
        who comes back to one is otherwise left standing in a lobby with no game. The standings are
        rebuilt from `room._standings()`, the same call `_advance` passed to the original.
      * `REVEALING` — deliberately nothing. `RoundEnded`'s `results` are assembled inside `_evaluate`
        and never kept on the room, so resending one would mean a new Room field to remember for an
        eight-second window. The reveal closes by itself and the next `round_started` paints the
        screen, which makes the gap a short one rather than a stuck one. Recorded in OPEN.md.
      * `LOBBY` — nothing; the snapshot is the whole picture. `STARTING` and `FINISHING` cannot be
        observed from outside a single `handle()` call (#L219, Q-011).
    """
    match room.phase:
        case Phase.ROUND_OPEN:
            return [_wire(app, room, RoundStarted(
                room.round_no, room.rounds_total, room.round_token, room.listing, room.photos,
                room.deadline_ms))]
        case Phase.GAME_OVER:
            return [_wire(app, room, GameFinished(standings=room._standings()))]
        case _:
            return []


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
        # Debug level, not a print: socket bugs are ordering bugs, so seeing the raw frame is worth
        # having — and these frames carry what the players typed. `--log-level debug` turns it on.
        log.debug("<< %s", raw)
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

                    # F5/3: a token at the door makes the seat an ACCOUNT, not a guest with a name.
                    # The DB call is the endpoint's, like `start_game`'s draw — `Room.handle()` never
                    # touches a connection (#L24), so identity is resolved here and only the resulting
                    # integer is handed inward.
                    account = await resolve_user(ws.app.state.conn, d.token)
                    me = _seat(room, d.display_name, host=True,
                               user_id=account.id if account else None)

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
                    # accept, then hang up with a reason — a WebSocket has no status codes, so the
                    # close reason is the only channel that can say WHY. Written in F2 a phase before
                    # anything could leave LOBBY, which made it untestable over a socket rather than
                    # wrong; `start_game` is what made it reachable, and
                    # test_ws_lobby.py::test_joining_a_running_room_is_refused_with_4003 is the proof.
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
                    account = await resolve_user(ws.app.state.conn, d.token)
                    me = _seat(room, d.display_name, user_id=account.id if account else None)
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

            case CmdLeaveRoom():
                if room is None:
                    q.put_nowait(_refuse("NOT_SEATED", "Not in a room."))
                else:
                    ws.app.state.bus.unregister(room.room_code, me.player_id)
                    # `deliberate=True` is the whole of #L223's hostless rule: pressing leave is the
                    # player saying they stop being in it, so state.py strips the crown. The endpoint's
                    # finally below sends a second PeerLeft WITHOUT it (a dropped socket keeps the
                    # crown, because F4 gives that player grace seconds to `resume` back into the seat),
                    # and state.py makes that second one silent. Without this flag the only difference
                    # between a tab closing and a host leaving is invisible, and a host who left keeps
                    # next_round/close_room/restart_game forever — which is why the unit test at
                    # test_state.py:424 stays green while the wire was wrong. See
                    # test_a_host_who_leaves_cannot_start_the_game in test_disconnect.py, which is the
                    # end-to-end half of that pair.
                    _send_to_room(ws, room, PeerLeft(player_id=me.player_id, deliberate=True))
                    await ws.close(code=1000, reason="left room")
                    q.put_nowait(None)
                    return
            case CmdCloseRoom():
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
                    
                    # One call, not three pops. #L75 says the supervisor kills actors "after a TTL
                    # AND on close_room", so both routes run the same teardown and cannot drift apart
                    # — and F6's SIGTERM path gets the same one line for free.
                    #
                    # `room_closed` is broadcast first for the reader, not for the machine: reap
                    # unregisters these seats, but unregistering removes the ROUTE to a queue, not
                    # what is already sitting in it, and write() was handed the queue object itself
                    # when the socket opened. So the frame the line above queued still reaches every
                    # socket of this room. (Checked rather than assumed — the same property is what
                    # makes the successor test in the endpoint's finally work.)
                    ws.app.state.supervisor.reap(code)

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
                    
                                                                    
            # F4's rejoin (#L213). Everything the returning player needs is already on the frame:
            # the seat id they kept. Which room that seat is in is the server's to know, not
            # theirs to say — see _find_seat.
            case CmdResume(data=d):
                if room is not None:
                    q.put_nowait(_refuse("ALREADY_SEATED", "this socket already holds a seat"))
                elif (found := _find_seat(ws.app, d.player_id)) is None:
                    # The common way here is not an attacker, it is a stale sessionStorage entry a
                    # week old, pointing at a room the supervisor reaped. Say which half is missing:
                    # the code is remembered client-side, so "no such seat in any room" is the true
                    # sentence and "no such room" would be a lie about a room we never looked up.
                    q.put_nowait(_refuse("NOT_SEATED", f"no seat {d.player_id} in any room"))
                else:
                    room, me = found
                    connection["player_id"] = me.player_id
                    connection["room_code"] = room.room_code

                    # Registered BEFORE the command goes in, so the announcement the actor makes
                    # cannot overtake the queue meant to receive it — the ordering join_room uses for
                    # the same reason (a queue registered after its first send misses its own
                    # room_joined). The seat's old queue was unregistered by the socket that died,
                    # or is superseded right here; either way this id now points at THIS queue, which
                    # is also what the endpoint's finally checks before it tears the seat down.
                    ws.app.state.bus.register(room.room_code, me.player_id, q)
                    # connected=True happens in state.py, through the room's own queue, because
                    # that is F2 step 5's rule (#L191) and `PeerLeft` already obeys it.
                    _send_to_room(ws, room, PeerReconnected(player_id=me.player_id))

                    # The acceptance bullet, on the wire (#L214): phase, round number and round
                    # token, from `_snapshot(room)` — the frame the card names, on the one channel
                    # that carries a snapshot. Put on this socket's queue rather than broadcast,
                    # because a resume is a question one player asked; the REST of the room learns
                    # from the `player_reconnected` the actor emits behind this. `room_joined` and not
                    # a new `resumed` event because the client already knows how to read this one, and
                    # inventing a frame would have meant writing the client first.
                    q.put_nowait(_joined(ws.app, room, me))

                    # …and the round itself, so the player is back IN it rather than merely informed
                    # about it (`_rehydrate` builds it). Queued behind the snapshot deliberately:
                    # `room_joined` hands the client its identity and seat list, then `round_started`
                    # paints over them with the photo, the map and a countdown counting from the real
                    # `deadline_ms`. There is no `await` anywhere between the register above and here,
                    # so the room cannot change phase under the read that picks the frame.
                    for frame in _rehydrate(ws.app, room):
                        q.put_nowait(frame)

            # F5/5 (#L221, and the docx's *"Po ukončení hry má Host možnost spustit hru znovu"*). Nothing
            # here but the handover: GAME_OVER-only and host-only are `Room.handle()`'s guards, and the
            # frame the room answers with is the `lobby_updated` the transition already emits — which is
            # what makes this the cheapest command in the file, and the reason it stayed unwired for three
            # phases while its state half was fully tested.
            case CmdRestartGame():
                if room is None:
                    q.put_nowait(_refuse("NOT_SEATED", "Not in a room."))
                elif not _send_to_room(ws, room, RestartGame(player_id=me.player_id)):
                    await _room_gone(ws, q)
                    return

            # F5/3 (#L221): a guest who logs in mid-game keeps the seat they have, so the game
            # already half-played is saved and not only the remainder. The refusal is answered HERE
            # because this endpoint is the only thing holding a DB connection — same shape as
            # `start_game`'s NOT_ENOUGH_LISTINGS — while the upgrade itself goes THROUGH THE QUEUE.
            # `me.user_id = user.id` written here would be the third time this file has been caught
            # doing exactly that (#L191 for `PeerLeft`, F4 for `PeerReconnected`), and "it is only one
            # field" is how #L48 dies.
            #
            # Silence on success is deliberate: #L111-125 has no frame for an account, the roster does
            # not carry one, and inventing `seat_upgraded` so a client can be told something it cannot
            # render is the invention this project has kept refusing.
            case CmdTokenRefresh(data=d):
                if room is None:
                    q.put_nowait(_refuse("NOT_SEATED", "Not in a room."))
                elif (account := await resolve_user(ws.app.state.conn, d.token)) is None:
                    # Loud, unlike joining without a token: somebody asked to be logged in, so
                    # "nothing is behind that token" is the news, not a state to settle for.
                    q.put_nowait(_refuse("INVALID_TOKEN", "no account this build can honour"))
                elif not _send_to_room(ws, room, TokenRefresh(player_id=me.player_id,
                                                              user_id=account.id)):
                    await _room_gone(ws, q)
                    return

            # Everything left on the wire belongs to a later phase, and is told so rather than
            # going quietly. `resume` left this list in F4 and `token_refresh` in F5/3. The game's own
            # four commands are all wired as of F3 step 6 — if one of them ever lands here again, the
            # game silently stopped working, so this is worth a look.
            case _ as later:
                q.put_nowait(_refuse(
                    "NOT_YET", f"{type(later).__name__} is wired in a later step"))

async def _persist_results(app, room: Room, standings: list[dict]) -> bool:
    """Write a finished game, and answer whether it is in the database. #L221's `record_results`.

    The standings are the ones already on the frame, with `user_id` added — the repository takes plain
    rows so it can stay ignorant of `Room` (#L24), and reading the accounts out of the seats is this
    file's job. Passing the frame's own list rather than calling `room._standings()` again is what makes
    it impossible for the client to be shown one thing and the leaderboard to be written another.

    True means the write ran, INCLUDING the case where there was nothing to write: a room full of guests
    persists zero rows and has not failed at anything. That reading is the field's own (#L149: "False
    when the write of the result failed"), and it is the direction risk #L255 chose — `persisted` is the
    flag that declares a loss, so it must not cry wolf at a guest game or players stop trusting it.

    Every exception is swallowed on purpose and turned into False. The alternative is one bad row taking
    the room task down with it, and a dead actor is a room that hangs rather than a room that lost its
    paperwork. The traceback is still logged, because a silent False is a bug report nobody can read.
    """
    rows = []
    for row in standings:
        seat = room.players.get(row["player_id"])
        rows.append({**row, "user_id": seat.user_id if seat else None})   # no seat, no account
    try:
        written = await game_result_repository.record_game(
            app.state.conn, room_code=room.room_code, game_no=room.game_no, standings=rows,
            city=room.city, rounds=room.rounds_total)
    except Exception:
        # `log.exception` keeps the traceback AND names the game, which `traceback.print_exc()` plus a
        # separate print did not: the reader had the stack and the fact in two places, on stdout, with
        # nothing tying one to the other when several rooms finished at once.
        log.exception("game %s#%s NOT persisted", room.room_code, room.game_no)
        return False
    log.info("game %s#%s persisted: %d account row(s)", room.room_code, room.game_no, written)
    return True


async def publish(app, room: Room, cmd, events) -> None:

    for evt in events:
        wire_evt = _wire(app, room, evt)
        if wire_evt is None:
            continue

        if isinstance(wire_evt, EvtGameFinished):
            # The write happens HERE, between mapping the event and handing the frame to the bus, and the
            # order is the whole point: `game_finished` is the frame that reports whether the results were
            # saved, so it cannot leave this function before the answer exists. The cost is one round trip
            # of delay on the last frame of a game that is already over, in a loop whose next deadline was
            # just cancelled (`_sync_timer` runs before `emit`, so there is no timer to overrun).
            wire_evt = EvtGameFinished(
                seq=wire_evt.seq,
                data=GameFinishedPayload(standings=wire_evt.data.standings,
                                         persisted=await _persist_results(
                                             app, room, wire_evt.data.standings)))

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
        # The F2 sketch spelled this as gather(read(), write()), and #L48's ban is on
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
        log.debug("socket gone, seat %s", connection["player_id"] or "-")

    finally:
        write_task.cancel()
        read_task.cancel()
        pid = connection["player_id"]
        code = connection["room_code"]

        # Does this socket still speak for the seat? F4 is what turned that into a real question with
        # a real second answer. A player reloading opens their next socket BEFORE the server has
        # noticed this one died — a browser does not wait for a close handshake it can avoid — so the
        # successor's `resume` may already have registered its queue and marked the seat connected.
        # Tearing down regardless would unregister the NEW queue and send a `PeerLeft` for a player
        # sitting right there: the reload would eat itself, and the symptom would be a room that
        # thinks everyone left. Whoever holds the queue answers for the seat; a superseded socket
        # says nothing at all.
        #
        # `.get(code, {})` and not `bus.rooms[code]` on purpose: the bus is a defaultdict, so
        # indexing it here would recreate the empty room entry this file just deleted.
        owns_seat = (pid is not None and code is not None
                     and ws.app.state.bus.rooms.get(code, {}).get(pid) is connection["queue"])
        if owns_seat:
            ws.app.state.bus.unregister(code, pid)

        # The same guard covers the tidy `leave_room` exit, which unregisters and sends its own
        # PeerLeft a few lines above: by here the seat is not ours any more, so the endpoint used to
        # send a second PeerLeft for every deliberate leave. state.py swallowed it (a seat that is
        # already disconnected answers with nothing), which is why it never showed up as a bug — but
        # "harmless because the receiver ignores it" is not a design, it is a coincidence with a
        # comment on it.
        if owns_seat and code in ws.app.state.actors:
            ws.app.state.actors[code].submit(PeerLeft(player_id=pid))