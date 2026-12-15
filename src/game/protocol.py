"""Wire envelope - {"t", "seq", "data"} per docs/backend_roadmap.md #L94.

Boilerplate copy of the two tables in the roadmap: commands #L98-109 (client -> server)
and events #L113-125 (server -> client). Nothing here decides anything; validation is
all it does. The mapping between these and the in-process dataclasses in state.py lives
in api/ws.py, so game logic never sees a socket (#L24).

Names are prefixed Cmd / Evt on purpose: state.py already has SetSettings, StartGame,
SubmitGuess and NextRound as commands, and two types of one name in one file is P-017.

Any Field bound that the roadmap does not state is marked "picked" and commented -
those are numbers I chose, not spec.
"""

from typing import Annotated, Literal, Union

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from src.config import MAX_PLAYERS, ROOM_CODE_LENGTH, ROUNDS_RANGE, USERNAME_MAX


# --------------------------------------------------------------------------
# payloads of the commands (client -> server), #L98-109
# --------------------------------------------------------------------------

class CreateRoomPayload(BaseModel):
    display_name: str = Field(..., min_length=1, max_length=USERNAME_MAX, description="Shown in the lobby; the limit is config.USERNAME_MAX, the roadmap gives none")
    token: str | None = Field(None, max_length=2048, description="Our own HS256 JWT from /api/login; absent means guest")


class JoinRoomPayload(BaseModel):
    code: str = Field(..., min_length=ROOM_CODE_LENGTH, max_length=ROOM_CODE_LENGTH, description="Room code from CODE_ALPHABET")
    display_name: str = Field(..., min_length=1, max_length=USERNAME_MAX, description="Shown in the lobby; same limit as create_room")
    token: str | None = Field(None, max_length=2048, description="Auth0 token; absent means guest")


class ResumePayload(BaseModel):
    """F4 as reduced on 2026-11-29 (#L213): a resume is **the seat id the client kept**, and the
    only required field is therefore the seat id.

    The other two were written for the design that got cut and cannot be dropped, only demoted —
    as long as either was required, the frame the card's own demo needs could not be sent at all:

      * `token` was required, and there were no tokens to send. It stays optional, which is what
        keeps guest play working; `resume` still does not check one (api/ws.py `_find_seat`).
      * `last_seq` was the replay buffer's cursor and nothing reads it — #L211: "only its consumer
        is gone". Kept with a default so a client that does not know about it still parses, and so
        adding a buffer later changes no frame.
    """
    player_id: str = Field(..., min_length=1, max_length=36, description="Seat handed out by room_joined; picked limit")
    token: str | None = Field(None, max_length=2048, description="Auth0 token of that seat. Unused until F6 — a guest has none")
    last_seq: int = Field(0, ge=0, description="Last room event number the client saw. Nothing reads it; the replay buffer it was for was cut (#L289)")


class SetSettingsPayload(BaseModel):
    city: str = Field(..., min_length=1, max_length=40, description="City to draw listings from; picked limit")
    rounds: int = Field(..., ge=ROUNDS_RANGE[0], le=ROUNDS_RANGE[1], description="Rounds in the game, ROUNDS_RANGE")


class StartGamePayload(BaseModel):
    """start_game is {} - the command carries nothing, #L104."""


class SubmitGuessPayload(BaseModel):
    round: int = Field(..., ge=1, description="Round token; must equal room.round_token")
    price: int = Field(..., ge=1, description="Guess in CZK. Deliberately no upper bound: a wildcard round (#L157) may draw above PRICE_BAND")


class NextRoundPayload(BaseModel):
    """next_round is {} - #L106."""


class RestartGamePayload(BaseModel):
    """restart_game is {} - and it is NOT in the roadmap's command table (#L98-109).

    The behaviour is mandated twice over though: #L221 ("`restart_game` also lands here ... `Guessbnb.docx`
    requires it") and the docx's *"Po ukončení hry má Host možnost spustit hru znovu"*. A transition with no
    way to ask for it is not a feature, so the frame exists with the same empty payload as `next_round`,
    which is its closest neighbour in every other respect. Noted here rather than slipped in, because the
    wire table is the contract and this line is a line the table does not have.
    """


class LeaveRoomPayload(BaseModel):
    """leave_room is {} - #L107."""


class CloseRoomPayload(BaseModel):
    """close_room is {} - #L108."""


class TokenRefreshPayload(BaseModel):
    token: str = Field(..., min_length=1, max_length=2048, description="Token of a guest who logged in mid-game")


# --------------------------------------------------------------------------
# payloads of the events (server -> client), #L113-125
# --------------------------------------------------------------------------

class YouPayload(BaseModel):
    player_id: str = Field(..., min_length=1, max_length=36, description="Your seat id")
    role: Literal["host", "player"] = Field(..., description="host or player; picked vocabulary, the roadmap only names the field")
    display_name: str = Field(..., min_length=1, max_length=USERNAME_MAX, description="What you showed as")


class RoomJoinedPayload(BaseModel):
    you: YouPayload = Field(..., description="Who the server thinks you are")
    room_state: dict = Field(..., description="Snapshot of the room - built field by field, never vars(room), see Q-005")


class LobbyUpdatedPayload(BaseModel):
    players: list[dict] = Field(..., description="Roster as seated, incl. connected flag and score")
    settings: dict = Field(..., description='{"city": ..., "rounds": ...}')


class GameStartedPayload(BaseModel):
    rounds_total: int = Field(..., ge=ROUNDS_RANGE[0], le=ROUNDS_RANGE[1], description="How many rounds will be played")
    city: str = Field(..., min_length=1, max_length=40, description="City the draw came from")


class RoundStartedPayload(BaseModel):
    round_no: int = Field(..., ge=1, le=ROUNDS_RANGE[1], description="1-based round number")
    rounds_total: int = Field(..., ge=ROUNDS_RANGE[0], le=ROUNDS_RANGE[1], description="Rounds in this game")
    listing: dict = Field(..., description="ListingPublic - a plain dict until F3 adds models/listing_public.py; it must never carry price")
    photos: list[dict] = Field(default_factory=list, description="Photos of the listing, without price or local paths")
    deadline_ms: int = Field(..., ge=0, description="Epoch ms when the round closes, #L94")
    round: int = Field(..., ge=1, description="Round token; the guess must carry it back")


class GuessAckPayload(BaseModel):
    round_no: int = Field(..., ge=1, le=ROUNDS_RANGE[1], description="Round the guess landed in")


class GuessCountPayload(BaseModel):
    n: int = Field(..., ge=0, le=MAX_PLAYERS, description="Guesses in, values never sent (#L127)")
    of: int = Field(..., ge=1, le=MAX_PLAYERS, description="Whose turn the round still waits for - meaning unsettled, Q-011b")


class RoundEndedPayload(BaseModel):
    actual_price: float = Field(..., ge=0, description="The real price of the listing")
    results: list[dict] = Field(..., description="Per player: guess, points, error_pct")
    standings: list[dict] = Field(..., description="Total score, ordered")
    deadline_ms: int = Field(..., ge=0, description="Epoch ms when the reveal closes, #L90")


class GameFinishedPayload(BaseModel):
    standings: list[dict] = Field(..., description="Final totals, ordered")
    persisted: bool = Field(False, description="False when the write of the result failed (#L255)")


class PlayerPayload(BaseModel):
    """player_joined / player_left / player_reconnected all carry the same thing, #L123."""
    player_id: str = Field(..., min_length=1, max_length=36, description="Who")
    display_name: str = Field(..., min_length=1, max_length=USERNAME_MAX, description="As they showed themselves")


class RoomClosedPayload(BaseModel):
    reason: str = Field(..., min_length=1, max_length=40, description="server_shutdown / closed_by_host - vocabulary undefined in the roadmap, picked")


class ErrorPayload(BaseModel):
    code: str = Field(..., min_length=1, max_length=32, description="INVALID_STATE / STALE_ROUND / NOT_HOST / NOT_SEATED ...")
    message: str = Field(..., min_length=1, max_length=200, description="For the log, not for the user")


# --------------------------------------------------------------------------
# the envelope: every message is {"t", "seq", "data"}
# seq is the monotonic room event number (#L94) - minted from the first event even
# though nothing reads it until resume in F4 (#L214).
# --------------------------------------------------------------------------

class CmdCreateRoom(BaseModel):
    t: Literal["create_room"] = "create_room"
    seq: int = Field(..., ge=0, description="Client counter, checked only for room events")
    data: CreateRoomPayload


class CmdJoinRoom(BaseModel):
    t: Literal["join_room"] = "join_room"
    seq: int = Field(..., ge=0, description="Client counter")
    data: JoinRoomPayload


class CmdResume(BaseModel):
    t: Literal["resume"] = "resume"
    seq: int = Field(..., ge=0, description="Client counter")
    data: ResumePayload


class CmdSetSettings(BaseModel):
    t: Literal["set_settings"] = "set_settings"
    seq: int = Field(..., ge=0, description="Client counter")
    data: SetSettingsPayload


class CmdStartGame(BaseModel):
    t: Literal["start_game"] = "start_game"
    seq: int = Field(..., ge=0, description="Client counter")
    data: StartGamePayload = StartGamePayload()


class CmdSubmitGuess(BaseModel):
    t: Literal["submit_guess"] = "submit_guess"
    seq: int = Field(..., ge=0, description="Client counter")
    data: SubmitGuessPayload


class CmdNextRound(BaseModel):
    t: Literal["next_round"] = "next_round"
    seq: int = Field(..., ge=0, description="Client counter")
    data: NextRoundPayload = NextRoundPayload()


class CmdLeaveRoom(BaseModel):
    t: Literal["leave_room"] = "leave_room"
    seq: int = Field(..., ge=0, description="Client counter")
    data: LeaveRoomPayload = LeaveRoomPayload()


class CmdCloseRoom(BaseModel):
    t: Literal["close_room"] = "close_room"
    seq: int = Field(..., ge=0, description="Client counter")
    data: CloseRoomPayload = CloseRoomPayload()


class CmdTokenRefresh(BaseModel):
    t: Literal["token_refresh"] = "token_refresh"
    seq: int = Field(..., ge=0, description="Client counter")
    data: TokenRefreshPayload


class CmdRestartGame(BaseModel):
    """`restart_game` is {} — host, `GAME_OVER` (#L221). F5/5 put this class in the union; the payload
    it carries has been written since F5/2 and nothing could reach it, which is how a transition with no
    door onto the wire stays invisible: every unit test of `_restart_game` was green."""
    t: Literal["restart_game"] = "restart_game"
    seq: int = Field(..., ge=0, description="Client counter")
    data: RestartGamePayload = RestartGamePayload()


class EvtRoomJoined(BaseModel):
    t: Literal["room_joined"] = "room_joined"
    seq: int = Field(..., ge=0, description="Room event number")
    data: RoomJoinedPayload


class EvtLobbyUpdated(BaseModel):
    t: Literal["lobby_updated"] = "lobby_updated"
    seq: int = Field(..., ge=0, description="Room event number")
    data: LobbyUpdatedPayload


class EvtGameStarted(BaseModel):
    t: Literal["game_started"] = "game_started"
    seq: int = Field(..., ge=0, description="Room event number")
    data: GameStartedPayload


class EvtRoundStarted(BaseModel):
    t: Literal["round_started"] = "round_started"
    seq: int = Field(..., ge=0, description="Room event number")
    data: RoundStartedPayload


class EvtGuessAck(BaseModel):
    t: Literal["guess_ack"] = "guess_ack"
    seq: int = Field(..., ge=0, description="Room event number")
    data: GuessAckPayload


class EvtGuessCount(BaseModel):
    t: Literal["guess_count"] = "guess_count"
    seq: int = Field(..., ge=0, description="Room event number")
    data: GuessCountPayload


class EvtRoundEnded(BaseModel):
    t: Literal["round_ended"] = "round_ended"
    seq: int = Field(..., ge=0, description="Room event number")
    data: RoundEndedPayload


class EvtGameFinished(BaseModel):
    t: Literal["game_finished"] = "game_finished"
    seq: int = Field(..., ge=0, description="Room event number")
    data: GameFinishedPayload


class EvtPlayerJoined(BaseModel):
    t: Literal["player_joined"] = "player_joined"
    seq: int = Field(..., ge=0, description="Room event number")
    data: PlayerPayload


class EvtPlayerLeft(BaseModel):
    t: Literal["player_left"] = "player_left"
    seq: int = Field(..., ge=0, description="Room event number")
    data: PlayerPayload


class EvtPlayerReconnected(BaseModel):
    t: Literal["player_reconnected"] = "player_reconnected"
    seq: int = Field(..., ge=0, description="Room event number")
    data: PlayerPayload


class EvtRoomClosed(BaseModel):
    t: Literal["room_closed"] = "room_closed"
    seq: int = Field(..., ge=0, description="Room event number")
    data: RoomClosedPayload


class EvtError(BaseModel):
    t: Literal["error"] = "error"
    seq: int = Field(0, ge=0, description="0 when the frame was too broken to know the room number")
    data: ErrorPayload


# --- the two discriminated unions, #L94 ------------------------------------

Command = Annotated[
    Union[
        CmdCreateRoom, CmdJoinRoom, CmdResume, CmdSetSettings, CmdStartGame,
        CmdSubmitGuess, CmdNextRound, CmdLeaveRoom, CmdCloseRoom, CmdTokenRefresh,
        CmdRestartGame,
    ],
    Field(discriminator="t"),
]

Event = Annotated[
    Union[
        EvtRoomJoined, EvtLobbyUpdated, EvtGameStarted, EvtRoundStarted, EvtGuessAck,
        EvtGuessCount, EvtRoundEnded, EvtGameFinished, EvtPlayerJoined, EvtPlayerLeft,
        EvtPlayerReconnected, EvtRoomClosed, EvtError,
    ],
    Field(discriminator="t"),
]

_COMMANDS = TypeAdapter(Command)


def decode_command(raw: str) -> Command | EvtError:
    """Frame -> command, or an error event if the frame is not one of ours.

    Never raises: a socket that cannot parse what it received has to answer, not die.
    """
    try:
        return _COMMANDS.validate_json(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = "/".join(str(part) for part in first["loc"]) or "frame"
        return EvtError(data=ErrorPayload(code="BAD_MESSAGE", message=f"{first['type']} at {where}"))


def encode(message: Command | Event) -> str:
    """Command or event -> frame. Times are epoch ms integers, #L94."""
    return message.model_dump_json()
