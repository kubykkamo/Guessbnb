"""The one writer of `game_result`, and the only place `users.global_score` goes up.

One table, not two; the argument is on the DDL in `schema.py`. Nothing here imports a Room, a Player
or a WebSocket — the caller in `api/ws.py` turns standings into plain rows.

Cost: one gate query, one multi-row INSERT, and one bump per account, under a single commit. An
all-guest game costs zero statements.
"""

import aiosqlite

from src.repositories import user_repository
from src.repositories.db import write_lock

_COLUMNS = "(?, ?, ?, ?, ?, ?, ?)"          # room_code, game_no, user_id, display_name, score, city, rounds


def _by_account(standings: list[dict]) -> dict[int, dict]:
    """Standings folded onto the account behind each seat. This folding is load-bearing.

    Two seats in one room can hold the same account — two tabs, one token. `_standings()` is a list of
    seats, so it names that account twice: the unique index would write one row while a per-seat bump
    counted both, and `global_score` would stop being the sum of the rows anyone can read back. Folding
    first makes them agree by construction, one row per account, its score exactly the bump. The first
    seat's `display_name` wins.
    """
    rows: dict[int, dict] = {}
    for row in standings:
        user_id = row.get("user_id")
        if user_id is None:
            continue                                  # a guest, and #L223 says do not persist them
        if user_id in rows:
            rows[user_id]["score"] += row["score"]
        else:
            rows[user_id] = {"user_id": user_id, "display_name": row["display_name"],
                             "score": row["score"]}
    return rows


async def record_game(conn: aiosqlite.Connection, *, room_code: str, game_no: int,
                      standings: list[dict], city: str | None = None,
                      rounds: int | None = None) -> int:
    """Persist one finished game. Returns the number of account rows written, 0 for an all-guest game.

    A standing without a `user_id` is a guest and is skipped. Three kinds of statement, in order:

      1. The gate. If `(room_code, game_no)` is already present, do nothing. This is the only thing
         that makes the SCORE idempotent: `INSERT OR IGNORE` alone would insert nothing on a retry and
         then bump `global_score` a second time.
      2. One multi-row INSERT OR IGNORE, so ten accounts is one round trip. The `OR IGNORE` is a wall,
         not the mechanism — `_by_account` has already folded.
      3. One bump per account, `global_score = global_score + ?` in the database rather than
         read-modify-write in Python.

    One commit at the end, so no caller can observe rows without the score they stand for.

    Errors propagate: `TypeError` for a non-integer score, driver errors for a broken FK or a locked
    database. The caller reports `persisted: false` and can only do that if this raises.
    """
    rows = list(_by_account(standings).values())
    if not rows:
        return 0                                    # a guest-only game issues zero statements

    # From the gate to the commit, one writer at a time on this connection: the gate is only a
    # promise while nothing can commit underneath it, and `add_global_score` must not be separable
    # from the rows it stands for.
    async with write_lock(conn):
        gate = await conn.execute(
            "SELECT 1 FROM game_result WHERE room_code = ? AND game_no = ? LIMIT 1",
            (room_code, game_no))
        if await gate.fetchone() is not None:
            return 0                            # already written; changing nothing IS the feature

        args: list = []
        for row in rows:
            score = row["score"]
            if not isinstance(score, int):
                # `#L223: global_score is an exact sum of round points (integer, no drift)`. SQLite would
                # store a float in an INTEGER column without complaining, and the drift would arrive
                # later, as a leaderboard nobody can explain — so refuse here, where the name of the
                # culprit is still on the screen. `points()` returns int today; this is the tripwire for
                # whoever changes it.
                raise TypeError(f"score for {row.get('display_name')} is {type(score).__name__}, "
                                f"not int: {score!r}")
            args.extend((room_code, game_no, row["user_id"], row["display_name"], score, city, rounds))

        await conn.execute(
            "INSERT OR IGNORE INTO game_result"
            " (room_code, game_no, user_id, display_name, score, city, rounds)"
            " VALUES " + ", ".join([_COLUMNS] * len(rows)), args)

        for row in rows:
            await user_repository.add_global_score(conn, row["user_id"], row["score"])

        await conn.commit()                     # one commit, so a half-written game is not a state
        return len(rows)
