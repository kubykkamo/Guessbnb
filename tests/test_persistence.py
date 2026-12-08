"""F5 — the game ends and the score survives it. `tests/test_persistence.py` is #L218's file.

#L223, the acceptance list this file exists to hold:

    `global_score` is an exact sum of round points (integer, no drift); repeated write of the same game
    changes nothing; `restart_game` returns the whole room to the lobby with the same players; host
    leaves mid-game and the game plays on hostless until the timer or `close_room` ends it; host's
    `close_room` closes the room and disconnects everyone; a host without `auth0_id` doesn't get
    persisted to the DB.

Three of those six are properties of `record_game` alone, so they are tested here without a socket, a
room or a clock — which is the whole point of the seam #L63 bought in F1. The rest need the wire and
arrive with the step that puts them on it; each section below says which step owns it, because a test
written before the code it tests is a test of a wish.

An in-memory DB only, as #L260 requires: `data/` is gitignored and no test may open the live file.
`db.connect(":memory:")` runs `schema.py` for free, so the real `game_result` — its CHECK, its unique
index, its FK — is what these run against rather than a convenient subset of it.
"""

import pytest

from src.game import state
from src.game.state import Phase
from src.models import UserCreate
from src.repositories import game_result_repository, user_repository
from src.repositories.db import connect
from tests.conftest import CountingConn, seed_city
from tests.test_game_flow import Wire                   # same reuse test_disconnect.py started


@pytest.fixture
async def db():
    conn = await connect(":memory:")
    yield conn
    await conn.close()


async def account(conn, name: str) -> int:
    """A real `users` row, because `game_result.user_id` has a foreign key on it and that FK is ON."""
    user = await user_repository.create_user(conn, UserCreate(auth0_id=f"auth0|{name}", username=name))
    return user.id


async def standing(user_id: int | None, name: str, score: int) -> dict:
    """One row of what `Room._standings()` hands the caller — `user_id` added by the caller, as the
    repository's docstring says. `None` is a guest."""
    return {"player_id": f"seat-{name}", "display_name": name, "score": score, "user_id": user_id}


async def score_of(conn, user_id: int) -> int:
    cursor = await conn.execute("SELECT global_score FROM users WHERE id = ?", (user_id,))
    return (await cursor.fetchone())["global_score"]


async def rows_of(conn, user_id: int | None = None) -> list[dict]:
    sql, args = "SELECT * FROM game_result", ()
    if user_id is not None:
        sql, args = "SELECT * FROM game_result WHERE user_id = ?", (user_id,)
    cursor = await conn.execute(sql + " ORDER BY room_code, game_no, user_id", args)
    return [dict(r) for r in await cursor.fetchall()]


# --- step 1: the write, without a socket ------------------------------------------------

async def test_the_global_score_is_the_exact_integer_sum_of_the_round_points(db):
    """#L223's first clause. `points()` returns ints and `score` is an INTEGER column, and the bullet
    still needs asserting, because the way this breaks is silent: SQLite stores a float in an INTEGER
    column without a word, and the drift shows up a month later as a leaderboard nobody can reconcile.
    """
    a = await account(db, "ada")
    b = await account(db, "bozena")

    written = await game_result_repository.record_game(
        db, room_code="PRG001", game_no=1, city="Prague", rounds=3,
        standings=[await standing(a, "ada", 100), await standing(b, "bozena", 79),
                   await standing(None, "guest", 50)])

    assert written == 2, "the guest must not be counted as written"
    assert await score_of(db, a) == 100 and await score_of(db, b) == 79
    assert type(await score_of(db, a)) is int

    rows = await rows_of(db)
    assert len(rows) == 2, "one row per ACCOUNT, and the guest has none"
    mine = next(r for r in rows if r["user_id"] == a)
    assert (mine["room_code"], mine["game_no"], mine["display_name"], mine["score"]) == \
           ("PRG001", 1, "ada", 100)
    assert (mine["city"], mine["rounds"]) == ("Prague", 3), \
        "the game-level facts are carried per row rather than normalised away — see D-025"
    assert mine["created_at"], "the row has to be datable for a history read"


async def test_writing_the_same_game_twice_changes_nothing(db):
    """#L223's second clause, and the reason a gate stands in front of the INSERT rather than an
    `INSERT OR IGNORE` alone: the ignore would skip the row and then bump the score a second time, so
    the retry would be invisible in the table and loud in the leaderboard.
    """
    ada = await account(db, "ada")
    args = dict(room_code="PRG002", game_no=1,
                standings=[await standing(ada, "ada", 123)])

    assert await game_result_repository.record_game(db, **args) == 1
    after_first = await score_of(db, ada)

    assert await game_result_repository.record_game(db, **args) == 0, "the second call writes nothing"
    assert await score_of(db, ada) == after_first, "and above all adds nothing"
    assert len(await rows_of(db, ada)) == 1


async def test_the_game_number_is_what_separates_two_games_in_one_room(db):
    """Why `game_no` is half of the key rather than a timestamp or a `MAX(game_no) + 1` read at write
    time: a retry of a game already written must land on the SAME key, and `MAX + 1` would hand it the
    next number and a second copy of the same scores. `Room.game_no` (step 2) is what keeps the number
    honest; here it is only the key.
    """
    ada = await account(db, "ada")

    await game_result_repository.record_game(
        db, room_code="PRG003", game_no=1, standings=[await standing(ada, "ada", 100)])
    await game_result_repository.record_game(
        db, room_code="PRG003", game_no=2, standings=[await standing(ada, "ada", 60)])

    assert [r["game_no"] for r in await rows_of(db, ada)] == [1, 2]
    assert await score_of(db, ada) == 160, "two games, both counted, neither twice"


async def test_two_seats_holding_one_account_write_one_row_and_bump_once(db):
    """Reachable, not theoretical: one browser, two tabs, the same token on both joins. `_standings()`
    is a list of SEATS, so it says that account twice over — and the unique index would then keep one
    row while a per-seat bump counted both, which breaks the only promise the table makes: that a row's
    score is the number that arrived in `global_score`.
    """
    ada = await account(db, "ada")

    written = await game_result_repository.record_game(
        db, room_code="PRG004", game_no=1,
        standings=[await standing(ada, "ada tab one", 100), await standing(ada, "ada tab two", 40)])

    assert written == 1
    rows = await rows_of(db, ada)
    assert len(rows) == 1 and rows[0]["score"] == 140, "folded onto the account, both seats counted"
    assert await score_of(db, ada) == rows[0]["score"], "the row and the bump are the same number"


async def test_a_room_of_guests_issues_no_statements_at_all(db):
    """#L223's last clause seen from underneath — nobody has an `auth0_id`, so nothing is written — and
    the reason F3's two-statement budget (#L204) survives this phase: a game played by guests costs the
    database nothing, so the count `test_game_flow.py` asserts does not move until a token does.

    Counted on the connection, because "issues zero" is a claim about statements and a test that only
    reads the tables afterwards cannot tell an empty write from no write.
    """
    counted = CountingConn(await connect(":memory:"))
    before = counted.n

    written = await game_result_repository.record_game(
        counted, room_code="PRG005", game_no=1,
        standings=[await standing(None, "guest one", 100), await standing(None, "guest two", 20)])

    assert written == 0
    assert counted.n == before, "a guest-only game must not even ask whether it was written"
    await counted.close()


async def test_a_host_without_an_auth0_id_is_not_persisted(db):
    """#L223's last clause, said the way the card says it. The host is a guest here, so the room has
    two scored players and persists exactly one of them.
    """
    guest_host = await standing(None, "host without an account", 250)
    member = await account(db, "ada")

    await game_result_repository.record_game(
        db, room_code="PRG006", game_no=1, standings=[guest_host, await standing(member, "ada", 90)])

    assert [r["display_name"] for r in await rows_of(db)] == ["ada"]
    assert await score_of(db, member) == 90


# --- step 3: the seat, and the account behind it -------------------------------------------
#
# `resolve_user` verifies nothing (D-026), so what is worth testing here is the SHAPE of the seam: that
# a token arrives at one function, that it produces a `users` row exactly once, that the toggle really
# switches it off, and that the answer reaches the seat rather than the frame. F6's `tests/test_auth.py`
# will hold the verification tests; there is nothing to verify yet, and a test for an absent check is a
# test of a wish.
#
# One test is deliberately NOT here: "logged in after round 1, and round 1's points are still credited"
# — the sentence #L221 is really about. It needs the write of the result to exist, which is step 4, and
# written today it would assert that nothing was written.

@pytest.fixture
async def app_db(client):
    """The app's connection replaced by an in-memory one, after lifespan opened the real one.

    The same move `test_game_flow.counted_app` makes, for the same reason (#L260): lifespan opens
    `data/guessbnb.db`, and these tests WRITE rows — an account per token — into whatever they are
    pointed at. `ws.py` reads `app.state.conn` per command rather than at boot, so swapping between
    lifespan and the first frame is enough. Not moved to conftest until a third file wants it, which is
    that file's own stated rule.
    """
    conn = await connect(":memory:")
    client.app.state.conn = conn
    yield conn
    await conn.close()


# --- the resolver, without a socket ----------------------------------------------------

async def test_a_dev_token_names_an_account_and_creates_it_once(db):
    from src.api.auth import resolve_user

    first = await resolve_user(db, "dev:ada")
    second = await resolve_user(db, "dev:ada")

    assert first is not None and first.id == second.id, "the second sighting must not mint a second account"
    assert first.auth0_id == "dev|ada" and first.username == "ada"
    cursor = await db.execute("SELECT count(*) AS n FROM users")
    assert (await cursor.fetchone())["n"] == 1

    other = await resolve_user(db, "dev:bozena")
    assert other.id != first.id, "and a different name is a different account"


async def test_no_token_and_a_token_this_build_does_not_read_are_both_no_account(db):
    """Four kinds of None, because the caller cannot tell them apart and shouldn't have to: no token
    (the ordinary guest), an empty one, a real-looking JWT from a provider that no longer exists here,
    and `dev:` with nothing after it.
    """
    from src.api.auth import resolve_user

    for token in (None, "", "eyJhbGciOiJIUzI1NiJ9.e30.abc", "dev:", "dev:    "):
        assert await resolve_user(db, token) is None, f"{token!r} should not be an account"

    cursor = await db.execute("SELECT count(*) AS n FROM users")
    assert (await cursor.fetchone())["n"] == 0, "refusing a token must not leave a row behind"


async def test_turning_dev_auth_off_closes_the_seam(db, monkeypatch):
    """#L230's sentence, tested: a toggle that cannot be switched off is not a toggle, it is a login
    bypass with a default. Read through `config.DEV_AUTH` rather than imported by name precisely so this
    test can be written at all.
    """
    from src import config
    from src.api.auth import resolve_user

    assert await resolve_user(db, "dev:ada") is not None, "open by default in dev"

    monkeypatch.setattr(config, "DEV_AUTH", False)
    assert await resolve_user(db, "dev:ada") is None, "and shut by the toggle"


# --- the seat, over a socket ------------------------------------------------------------

async def test_joining_with_a_token_seats_an_account(client, app_db):
    """The token is resolved by the endpoint and only the resulting integer travels inward —
    `Room.handle()` never sees a connection (#L24) — but the effect has to be visible on the seat,
    because the seat is what `record_game` reads when the game ends.
    """
    from src.api.auth import resolve_user

    with client.websocket_connect("/ws") as socket:
        wire = Wire(socket)
        wire.send("create_room", display_name="ada", token="dev:ada")
        code = wire.until("room_joined")["data"]["room_state"]["code"]

    seat = next(iter(client.app.state.rooms[code].players.values()))
    assert seat.user_id is not None, "a seat that arrived with a token is not a guest"
    assert seat.user_id == (await resolve_user(app_db, "dev:ada")).id

    # ...and NOT on the wire: an account is not something the room is told about anybody.
    assert "user_id" not in wire.seen[0]["data"]["you"], "#L113-125 has no field for an account"


async def test_a_seat_without_a_token_stays_a_guest(client, app_db):
    """#L223's last clause, one level above the write: no `auth0_id`, so no row — enforced by the seat
    holding None, which is what `record_game` skips.
    """
    with client.websocket_connect("/ws") as socket:
        wire = Wire(socket)
        wire.send("create_room", display_name="somebody at a cafe")
        code = wire.until("room_joined")["data"]["room_state"]["code"]

        assert next(iter(client.app.state.rooms[code].players.values())).user_id is None
    cursor = await app_db.execute("SELECT count(*) AS n FROM users")
    assert (await cursor.fetchone())["n"] == 0


async def test_token_refresh_upgrades_a_seat_mid_game(client, app_db):
    """#L221's sentence, and the reason `Player.user_id` is writable at all: a guest who logs in keeps
    the seat, so the whole game is saved and not only the part after they logged in.

    The upgrade goes through the room's queue rather than being assigned here, so the assertion reads
    the seat and not a frame — there is no frame, deliberately, and the second half of this test is what
    proves that: the command the client sends NEXT gets an answer with nothing about the upgrade in
    front of it. `wsclient.recv_nothing` cannot do this job because `TestClient` reads block forever.
    """
    with client.websocket_connect("/ws") as socket:
        wire = Wire(socket)
        wire.send("create_room", display_name="ada")
        code = wire.until("room_joined")["data"]["room_state"]["code"]
        pid = next(iter(client.app.state.rooms[code].players))
        assert client.app.state.rooms[code].players[pid].user_id is None

        wire.send("token_refresh", token="dev:ada")
        wire.send("set_settings", city="Prague", rounds=3)
        assert wire.until("lobby_updated")["data"]["settings"] == {"city": "Prague", "rounds": 3}
        assert [f["t"] for f in wire.seen] == ["room_joined", "lobby_updated"], \
            "token_refresh answers with nothing; see TokenRefresh's docstring for why"
        assert client.app.state.rooms[code].players[pid].user_id is not None, "upgraded, quietly"

    cursor = await app_db.execute("SELECT auth0_id FROM users")
    assert [r["auth0_id"] for r in await cursor.fetchall()] == ["dev|ada"]


async def test_the_upgrade_travels_through_the_rooms_own_queue(client, app_db, monkeypatch):
    """The one assertion that separates this from `me.user_id = account.id` written in the endpoint.

    Both leave the same seat behind, so no test that reads the seat can tell them apart — and the second
    one is the third repeat of a mistake this project has now recorded twice (#L191 for `PeerLeft`, F4
    for `PeerReconnected`), which is why the rule is worth a test of its own rather than a comment. It
    spies on `handle()` rather than on the bus, because the claim is about who WRITES the state: one task,
    the room's.
    """
    from src.game.state import Room

    seen: list[str] = []
    original = Room.handle

    async def spy(self, cmd):
        seen.append(type(cmd).__name__)
        return await original(self, cmd)

    monkeypatch.setattr(Room, "handle", spy)

    with client.websocket_connect("/ws") as socket:
        wire = Wire(socket)
        wire.send("create_room", display_name="ada")
        wire.until("room_joined")
        wire.send("token_refresh", token="dev:ada")
        wire.send("set_settings", city="Prague", rounds=3)      # the frame that proves the turn ran
        wire.until("lobby_updated")

    assert "TokenRefresh" in seen, f"nothing went through handle(); saw {seen}"


async def test_token_refresh_refuses_a_token_it_cannot_honour(client, app_db):
    """Loud, where joining with an unreadable token is quiet: here somebody ASKED to be logged in, so
    "nothing is behind that token" is news rather than a state to settle for. The seat stays a guest —
    a refusal must not half-apply.
    """
    with client.websocket_connect("/ws") as socket:
        wire = Wire(socket)
        wire.send("create_room", display_name="ada")
        code = wire.until("room_joined")["data"]["room_state"]["code"]
        pid = next(iter(client.app.state.rooms[code].players))

        wire.send("token_refresh", token="not-a-token")
        refused = wire.until("error")

        assert refused["data"]["code"] == "INVALID_TOKEN"
        assert client.app.state.rooms[code].players[pid].user_id is None


# --- step 4: the game ends and the score survives it ---------------------------------------
#
# The first tests here that reach `global_score` through a socket rather than through `record_game`
# directly, which is the difference between testing the writer and testing the phase.

@pytest.fixture
async def game_db(client):
    """`app_db` plus a city big enough to deal a game into. Same reason as `app_db`: these write rows."""
    conn = await connect(":memory:")
    await seed_city(conn, "Prague", 6)
    client.app.state.conn = conn
    yield conn
    await conn.close()


async def _fast_reveals(monkeypatch, seconds: float = 0.05):
    """Eight seconds of reveal per round is a nice game and a slow suite. The reveals are not what is
    under test in this section; the write that happens when the last one closes is. One test below asks
    for a longer window on purpose and says why."""
    monkeypatch.setattr(state, "REVEAL_SECONDS", seconds)


async def test_a_finished_game_is_written_and_the_leaderboard_reads_it(client, game_db, monkeypatch):
    """#L221's whole purpose in one run, and #L297's read beside it: the write happens, the bump lands,
    and the ordering that IS the ranking puts that account at the top.

    `persisted` is asserted True because the write ran. That the value is in the frame at all is the
    reason the write sits in `publish` before the frame is handed to the bus rather than after it.
    """
    await _fast_reveals(monkeypatch)

    with client.websocket_connect("/ws") as socket:
        wire = Wire(socket)
        wire.send("create_room", display_name="ada", token="dev:ada")
        code = wire.until("room_joined")["data"]["room_state"]["code"]
        wire.send("set_settings", city="Prague", rounds=3)
        wire.send("start_game")
        for _round in range(3):
            opened = wire.until("round_started", "error")["data"]
            assert "round" in opened, f"start_game was refused: {opened}"
            wire.send("submit_guess", round=opened["round"], price=1234)
            wire.until("round_ended")
        finished = wire.until("game_finished", within=200)["data"]

    assert finished["persisted"] is True
    won = finished["standings"][0]["score"]
    assert won > 0, "a game where nothing scored cannot prove the sum"

    cursor = await game_db.execute(
        "SELECT room_code, game_no, city, rounds, score FROM game_result")
    rows = [dict(r) for r in await cursor.fetchall()]
    assert len(rows) == 1
    assert rows[0]["room_code"] == code and rows[0]["game_no"] == 1
    assert (rows[0]["city"], rows[0]["rounds"]) == ("Prague", 3)
    assert rows[0]["score"] == won, "the row says what the players were shown, not a second opinion"

    board = await user_repository.list_users(game_db)
    assert [u.username for u in board] == ["ada"] and board[0].global_score == won


async def test_a_guest_upgraded_mid_game_is_credited_for_the_whole_game(client, game_db, monkeypatch):
    """#L221, the sentence the seat upgrade exists for: *"their seat is upgraded so the whole game is
    saved, not just the remainder"*.

    The mechanism is boring on purpose — the account goes on the SEAT and the write happens at the end —
    and that is precisely what makes it correct: nothing has to remember which rounds a player was a
    guest for, because no per-round write exists to be late. Log in during round 1 and round 1's points
    are still yours, because the only moment anything is written is `game_finished`.
    """
    await _fast_reveals(monkeypatch)

    with client.websocket_connect("/ws") as socket:
        wire = Wire(socket)
        wire.send("create_room", display_name="ada")
        code = wire.until("room_joined")["data"]["room_state"]["code"]
        pid = next(iter(client.app.state.rooms[code].players))
        wire.send("set_settings", city="Prague", rounds=3)
        wire.send("start_game")

        opened = wire.until("round_started", "error")["data"]
        wire.send("submit_guess", round=opened["round"], price=1234)
        ended = wire.until("round_ended")["data"]
        first_round_points = next(r["points"] for r in ended["results"] if r["player_id"] == pid)
        assert first_round_points > 0, "scored round 1 as a guest"

        wire.send("token_refresh", token="dev:ada")        # AFTER the points were earned
        for _rest in range(2):
            # Every remaining round guessed, like round 1 was. A solo room closes a round when its one
            # seat submits, so a round nobody guesses does not fail — it idles for ROUND_SECONDS and
            # closes on the timer, which is the difference between a 0.2 s test and a 30 s one.
            opened = wire.until("round_started")["data"]
            wire.send("submit_guess", round=opened["round"], price=1234)
            wire.until("round_ended")
        finished = wire.until("game_finished", within=200)["data"]

    total = finished["standings"][0]["score"]
    assert total > first_round_points, "the rounds played after the login counted too"

    cursor = await game_db.execute("SELECT score, game_no FROM game_result")
    row = dict((await cursor.fetchone()))
    assert row["score"] == total, "round 1 was not dropped at the login"
    cursor = await game_db.execute("SELECT global_score FROM users")
    assert (await cursor.fetchone())["global_score"] == total


async def test_a_failed_write_is_declared_and_the_room_survives_it(client, game_db, monkeypatch):
    """Risk #L255, the one F5 cannot fix: if the write fails, the points are on the players' screens and
    not in the leaderboard, and the ONLY defence is that the frame says so.

    So the test is not "the exception propagates" — it must not, because an exception here kills the
    room's actor task and a dead actor is a room that hangs, not a room that lost paperwork. The test is
    that the game still finishes and says `persisted: false` while doing it.
    """
    await _fast_reveals(monkeypatch, 0.3)

    class Locked:
        """A connection that raises the way aiosqlite does when the file is busy (`scraper.py` mid-game,
        risk 7) — the real failure this path was written for, not a contrived one.
        """
        async def execute(self, *args, **kwargs):
            raise OSError("database is locked")

        def __getattr__(self, name):
            raise AssertionError(f"the write path reached conn.{name}, not just conn.execute")

    with client.websocket_connect("/ws") as socket:
        wire = Wire(socket)
        wire.send("create_room", display_name="ada", token="dev:ada")
        code = wire.until("room_joined")["data"]["room_state"]["code"]
        wire.send("set_settings", city="Prague", rounds=3)
        wire.send("start_game")
        for _round in range(3):
            opened = wire.until("round_started", "error")["data"]
            assert "round" in opened, f"start_game was refused: {opened}"
            wire.send("submit_guess", round=opened["round"], price=1234)
            wire.until("round_ended")

        # The DB goes away AFTER the last guess and BEFORE the write. The reveal window is the gap that
        # makes that order reachable from a test at all, which is why this one test asks for a reveal
        # longer than the section's 0.05 s: the swap has to land inside it.
        client.app.state.conn = Locked()
        finished = wire.until("game_finished", within=200)["data"]

        assert finished["persisted"] is False, "#L255: the loss has to be loud"
        assert len(finished["standings"]) == 1, "and the game itself is unaffected"
        assert client.app.state.rooms[code].phase is Phase.GAME_OVER, "the actor is still alive"
    client.app.state.conn = game_db


async def test_a_score_that_is_not_an_int_is_refused(db):
    """The tripwire under the exactness bullet. `points()` returns `int` today, so this test exists for
    the day somebody makes scoring average points per round and every assertion above quietly keeps
    passing on floats.
    """
    ada = await account(db, "ada")

    with pytest.raises(TypeError, match="not int"):
        await game_result_repository.record_game(
            db, room_code="PRG007", game_no=1,
            standings=[await standing(ada, "ada", 99.5)])

    assert await rows_of(db, ada) == []
    assert await score_of(db, ada) == 0, "refused means nothing happened, not half of it happened"
