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

from src.models import UserCreate
from src.repositories import game_result_repository, user_repository
from src.repositories.db import connect
from tests.conftest import CountingConn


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
