"""State machine of one room - the only place that touches game state. See F1 in docs/backend_roadmap.md."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from src.config import REVEAL_SECONDS, ROUND_SECONDS
from src.game.scoring import error_pct, points
from src.models import Listing, Photo

# F1 carried its own three-field `Listing(id, city, price)`, which was all a scoring test needed.
# It could not feed `round_started`, whose payload is a whole listing plus its photos (#L118), and
# widening it into a copy of src/models/listing.py would mean two types drifting apart by hand. So
# the room holds the real model — price included, deliberately: the answer to the round lives in
# the state and nowhere else, and `_wire` in ws.py is what turns it into a `ListingPublic` on the
# way out (F1's rule that state knows nothing about sockets still holds; a pydantic model is not a
# socket). See the devlog entry for 2026-12-01 and F3's `Change:` line on the roadmap (#L199).

class Phase(Enum):
    LOBBY = "LOBBY"
    STARTING = "STARTING"
    ROUND_OPEN = "ROUND_OPEN"
    REVEALING = "REVEALING"
    FINISHING = "FINISHING"
    GAME_OVER = "GAME_OVER"


class Clock(Protocol):
    def now(self) -> int:
        """Epoch milliseconds."""

# One flat as the game is handed it: the model with its price, and the photos that must travel
# with it. A pair rather than two parallel lists so a round cannot be dealt a listing whose gallery
# belongs to another listing, and so `_open_round` emits both halves of what it was given.
Drawn = tuple[Listing, list[Photo]]


@dataclass
class Player:
    player_id: str
    display_name: str
    is_host: bool = False
    connected: bool = True
    score: int = 0
    # The account behind the seat, or None for a guest. Two writers and nothing else: `_seat()` fills it
    # in when a token arrived at the door, and `TokenRefresh` upgrades a guest who logs in mid-game
    # (#L221) — which is F5/3's whole purpose, since a game already half-played is saved only if the
    # seat knows whose it is by the time the game ends. A seat holding None is a guest, and
    # `game_result` writes no row for it: #L223's "a host without auth0_id doesn't get persisted to the
    # DB" is enforced by the row never being written, not by a guard standing somewhere else.
    user_id: int | None = None
# --- COMMANDS (in-process; wire models arrive in F2/protocol.py) ---

@dataclass(frozen=True)
class SetSettings:
    player_id: str
    city: str
    rounds: int

@dataclass(frozen=True)
class StartGame:
    player_id: str
    listings: list[Drawn]        # drawn up-front by the caller (#L156) - never by handle()

@dataclass(frozen=True)
class SubmitGuess:
    player_id: str
    round: int                   # must equal room.round_token
    price: int

@dataclass(frozen=True)
class NextRound:
    player_id: str

@dataclass(frozen=True)
class RestartGame:
    """#L221's transition and the docx's "Po ukončení hry má Host možnost spustit hru znovu". F1 never
    built it; the command exists on the wire from F5 so the host has a way to ask."""
    player_id: str

@dataclass(frozen=True)
class TokenRefresh:
    """#L221's seat upgrade, and the reason `Player.user_id` is writable at all.

    A guest who logs in mid-game keeps the seat they have and starts counting as their account, so the
    game already half-played is saved rather than only the remainder. It is a command rather than
    `me.user_id = user.id` written from `ws.py` for the third time in this project — #L48 gives the room's
    task sole custody of the state, F2 step 5 paid the debt for `PeerLeft` (#L191), F4 for
    `PeerReconnected`, and an endpoint that writes one field "because it is only one field" is how that
    rule dies.

    No event comes back: #L111-125 has no frame for it and the roster does not carry accounts, so the
    upgrade is invisible to the room by design. The caller who needs proof is a test reading the seat.
    """
    player_id: str
    user_id: int

@dataclass(frozen=True)
class DeadlineReached:           # minted by the actor loop, never by a client
    token: int

@dataclass(frozen=True)
class PeerLeft:
    player_id: str
    deliberate: bool = False
    """`leave_room` says True, the endpoint's finally says False, and the difference is the crown.

    A deliberate leave by the host leaves the room HOSTLESS (#L223: "host leaves mid-game and the game
    plays on hostless"), because they asked to stop being in it. A vanished socket does NOT strip it:
    F4 gives that player up to `ROOM_GRACE_SECONDS` to `resume` back into the same seat, and a train
    going through a tunnel would otherwise hand the room's rights to a stranger.
    """

@dataclass(frozen=True)
class PeerReconnected:
    """F4's other half of `PeerLeft`: the seat came back on a new socket.

    A command and not `player.connected = True` written from the endpoint, for the reason #L191
    records — only the room's own task touches state, and F2 step 5 paid for that rule once already.
    """
    player_id: str

# --- EVENTS ---

@dataclass(frozen=True)
class PlayerLeft:
    player_id: str
    display_name: str

@dataclass(frozen=True)
class PlayerReconnected:
    """Announces the return. The wire frame is `player_reconnected`, which #L123 already lists and
    protocol.py has carried unused since F2 (its note names F4 as the third user of PlayerPayload)."""
    player_id: str
    display_name: str

@dataclass
class LobbyUpdated:
    players: list[Player]
    settings: dict

@dataclass
class GameStarted:
    rounds_total: int
    city: str

@dataclass
class RoundStarted:
    round_no: int
    rounds_total: int
    round: int                   # the token, travels back on every guess
    listing: Listing
    photos: list
    deadline_ms: int

@dataclass
class GuessAck:
    round_no: int

@dataclass
class GuessCount:
    n: int
    of: int

@dataclass
class RoundEnded:
    actual_price: float
    results: list[dict]
    standings: list[dict]
    round: int                   # the token AGAIN - see the comment in _evaluate
    deadline_ms: int             # the reveal deadline, so REVEALING closes itself (#L90)

@dataclass
class GameFinished:
    standings: list[dict]
    persisted: bool = False

@dataclass
class Error:
    code: str
    message: str


@dataclass
class Room:
    room_code: str
    clock: Clock
    players: dict[str, Player] = field(default_factory=dict)
    phase: Phase = Phase.LOBBY
    city: str | None = None
    rounds_total: int = 5        # default per Sequential.drawio, range ROUNDS_RANGE
    # Which game THIS room is playing: 1 for the first, +1 for every `start_game` after a
    # `restart_game`. It is half of `game_result`'s idempotency key (room_code, game_no, user_id), and
    # that is why it lives on the room rather than being read back with MAX(game_no)+1 at write time:
    # derived that way, a retry of a game that had already been written would land on the NEXT number
    # and insert a second copy of the same scores. The room knows which game it is on; the database
    # finds out from the row.
    game_no: int = 0
    round_no: int = 0
    round_token: int = 0
    deadline_ms: int | None = None
    listing: Listing | None = None
    photos: list[Photo] = field(default_factory=list)   # of the current round, dealt with the listing
    guesses: dict[str, int] = field(default_factory=dict)
    draw: list[Drawn] = field(default_factory=list)

    async def handle(self, cmd) -> list:
        """Command -> events. Never touches the DB, the socket or a real clock."""
        match cmd:
            case SetSettings(player_id=pid, city=city, rounds=rounds):
                if err := self._require_phase(phase=Phase.LOBBY): return [err]
                if err := self._require_host(pid): return [err]
                return self._set_settings(city, rounds)

            case StartGame(player_id=pid, listings=listings):
                if err := self._require_phase(phase=Phase.LOBBY): return [err]
                if err := self._require_player(pid): return [err]
                if err := self._require_host(pid): return [err]
                return self._start_game(listings)

            case SubmitGuess(player_id=pid, round=token, price=price):
                if err := self._require_player(pid):
                    return [err]
                if err := self._require_phase(Phase.ROUND_OPEN):
                    return [err]
                return self._submit_guess(pid, token, price)

            case NextRound(player_id=pid):
                if err := self._require_phase(phase=Phase.REVEALING): return [err]
                if err := self._require_host(pid): return [err]
                return self._advance()

            case DeadlineReached(token=token):
                if token != self.round_token:
                    return []          # stale timer - discard, do not error a client
                return self._deadline()
            case PeerLeft(player_id=pid, deliberate=by_choice):
                if pid not in self.players or not self.players[pid].connected:
                    return []      # unknown seat, or already left — leave_room and the endpoint's
                                   # finally both send PeerLeft, so the second one must be silent
                p = self.players[pid]
                p.connected = False
                if by_choice and p.is_host:
                    p.is_host = False      # hostless now (#L223); a crash does not do this
                return [PlayerLeft(p.player_id, p.display_name)]

            case RestartGame(player_id=pid):
                if err := self._require_phase(phase=Phase.GAME_OVER): return [err]
                if err := self._require_host(pid): return [err]
                return self._restart_game()
            case PeerReconnected(player_id=pid):
                if pid not in self.players or self.players[pid].connected:
                    return []      # the seat never left, or never existed. Silent for PeerLeft's
                                   # reason, which cuts both ways here: a reload that races its own
                                   # reconnect can resume twice, and the second one must not
                                   # announce a player who is already sitting there.
                p = self.players[pid]
                p.connected = True
                # Two frames, and the second is not decoration. Nothing else moves — what they
                # missed is not replayed (#L289 cut the buffer) — but `_waiting()` counts them again
                # from this instant, so a round that was about to close without them now waits for
                # their guess. That is the game being correct, not a side effect: they are back.
                #
                # `player_reconnected` says WHO is back; the roster every client is holding still
                # says this seat is NOT, because the last thing any of them saw about it was
                # `player_left`. `lobby_updated` is the frame that carries a roster, so it is the
                # frame that corrects it — for the returning player too, whose own `room_joined`
                # snapshot was built a beat earlier in the same read() turn, before this command came
                # off the queue. Without it a client that renders `connected` draws the player into
                # their own lobby as a ghost.
                return [PlayerReconnected(p.player_id, p.display_name),
                        LobbyUpdated(self._roster(), {"city": self.city, "rounds": self.rounds_total})]

            case TokenRefresh(player_id=pid, user_id=user_id):
                if pid not in self.players:
                    return []      # the seat went away between the endpoint's lookup and this coming
                                   # off the queue — `PeerLeft`'s reason, and it cuts both ways again
                self.players[pid].user_id = user_id
                return []          # silent by design; the docstring on the command says why
            case _:
                return [Error("UNKNOWN_COMMAND", type(cmd).__name__)]

    # --- guards ---

    def _require_player(self, player_id: str) -> Error | None:
        if player_id not in self.players:
            return Error("NOT_SEATED", f"{player_id} is not in this room")
        return None

    def _require_phase(self, phase: Phase) -> Error | None:
        if self.phase is not phase:
            return Error("INVALID_STATE", f"{self.phase.value}: needs {phase.value}")
        return None
    
    def _require_host(self, player_id: str) -> Error | None:
        if player_id not in self.players:
            return Error("NOT_SEATED", "player not found")

        if not self.players[player_id].is_host:
            return Error("NOT_HOST", "only the host may do that")
        return None

    # --- transitions ---

    def _set_settings(self, city: str, rounds: int) -> list:
        self.city, self.rounds_total = city, rounds
        return [LobbyUpdated(self._roster(), {"city": city, "rounds": rounds})]

    def _start_game(self, listings: list[Listing]) -> list:
        self.phase = Phase.STARTING        # #L82, crossed within this one call
        self.draw = list(listings)
        self.game_no += 1                  # part of the persistence key; see the field
        self.round_no = 0
        return [GameStarted(self.rounds_total, self.city), *self._open_round()]

    def _open_round(self) -> list:
        self.round_no += 1
        self.round_token += 1              # a counter, so tests can send an old one
        self.listing, self.photos = self.draw[self.round_no - 1]   # one pair, both halves
        self.guesses = {}
        self.phase = Phase.ROUND_OPEN
        self.deadline_ms = self.clock.now() + ROUND_SECONDS * 1000
        return [RoundStarted(self.round_no, self.rounds_total, self.round_token,
                             self.listing, self.photos, self.deadline_ms)]

    def _submit_guess(self, player_id: str, token: int, price: int) -> list:
        if token != self.round_token:
            return [Error("STALE_ROUND", f"guess carries round {token}")
                    ]     # state untouched - see the STALE_ROUND acceptance
        self.guesses[player_id] = price
        waiting = self._waiting()
        events: list = [GuessAck(self.round_no), GuessCount(len(self.guesses), len(waiting) + len(self.guesses))]
        if not waiting:
            events += self._evaluate()     # everyone in - do not idle until the timer
        return events

    def _deadline(self) -> list:
        if self.phase is Phase.ROUND_OPEN:
            return self._evaluate()
        if self.phase is Phase.REVEALING:
            return self._advance()
        return []

    def _evaluate(self) -> list:
        if self.phase is not Phase.ROUND_OPEN:
            return []                      # <- round evaluated exactly once
        results = []
        for p in self.players.values():
            guess = self.guesses.get(p.player_id)
            got = points(guess, self.listing.price) if guess is not None else 0
            p.score += got
            results.append({"player_id": p.player_id, "display_name": p.display_name,
                            "guess": guess, "points": got,
                            "error_pct": error_pct(guess, self.listing.price) if guess is not None else None})
        self.phase = Phase.REVEALING
        self.deadline_ms = self.clock.now() + REVEAL_SECONDS * 1000
        # round_token is deliberately NOT bumped here, so this deadline carries the SAME token as
        # the round that just closed. The actor has to cancel-and-replace, not merely replace: a
        # surviving round timer would pass handle()'s token guard (#L171), _deadline() would find
        # REVEALING and advance() past a reveal nobody asked to skip.
        return [RoundEnded(self.listing.price, results, self._standings(),
                           self.round_token, self.deadline_ms)]

    def _advance(self) -> list:
        if self.round_no >= self.rounds_total:
            self.phase = Phase.FINISHING
            self.phase = Phase.GAME_OVER
            self.deadline_ms = None
            return [GameFinished(self._standings())]
        return self._open_round()

    def _restart_game(self) -> list:
        """GAME_OVER → LOBBY: same players, same settings, scores back to zero (#L221, and the docx's
        *"místnost i hráči budou přesunuti zpět do Lobby"*).

        What is deliberately NOT reset is `round_token`. `_open_round` hands out token+1 and the check in
        `_submit_guess` is the only thing between a stale guess and a scored one (#L171): wind the
        counter back and a guess held over from the LAST game would be valid in the FIRST round of this
        one, because both are round 1 carrying token 1. Monotonic for the life of the room is the whole
        point of the field (#L7), and this transition is the first thing that could have tempted anyone
        to rewind it. `round_no` does reset — it counts rounds of the game being played, which is what
        the clients print — and the draw goes with it, since the next `start_game` deals a new one.

        One `lobby_updated`, not a new event type: the roster is what changed (every score is 0), and the
        frame that carries a roster already exists.
        """
        self.phase = Phase.LOBBY
        self.round_no = 0
        self.deadline_ms = None
        self.draw, self.guesses = [], {}
        self.listing, self.photos = None, []
        for p in self.players.values():
            p.score = 0
        return [LobbyUpdated(self._roster(), {"city": self.city, "rounds": self.rounds_total})]

    # --- read-only helpers ---

    def _waiting(self) -> list[Player]:
        """Connected players who have not guessed yet - a disconnect must not freeze the round."""
        return [p for p in self.players.values() if p.connected and p.player_id not in self.guesses]

    def _roster(self) -> list[Player]:
        return list(self.players.values())

    def _standings(self) -> list[dict]:
        """Sorted by score; equal scores keep seat order (the roadmap does not pick a tiebreak)."""
        return [{"player_id": p.player_id, "display_name": p.display_name, "score": p.score}
                for p in sorted(self.players.values(), key=lambda p: -p.score)]
