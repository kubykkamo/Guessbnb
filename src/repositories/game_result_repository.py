"""The one writer of `game_result`, and the only place `users.global_score` ever goes up.

One table, not the two #L218 names. The reasoning is on the roadmap's F5 card, in `D-025` and in
schema.py where the DDL sits — short version: `docs/ERD.drawio` has three entities and neither
`game_result` nor `game_result_player` is one of them, so the header row was never the assignment's,
and everything it was buying is in the unique index instead.

Nothing here imports a Room, a Player or a WebSocket (#L24's rule, kept by taking plain rows). The
caller in `api/ws.py` turns standings into rows; this file decides what a row costs.

The statements: **three plus one per account** — the gate, one multi-row INSERT, and #L221's bump for
each account — all under a single commit. A game of guests costs **zero**, which is what keeps F3's
two-statement budget (#L204) intact until a token exists: `add_global_score` is per account because
that is where the card puts it, and there are at most ten accounts in a room, once per game.
"""

import aiosqlite

from src.repositories import user_repository

_COLUMNS = "(?, ?, ?, ?, ?, ?, ?)"          # room_code, game_no, user_id, display_name, score, city, rounds


def _by_account(standings: list[dict]) -> dict[int, dict]:
    """Standings, folded onto the account behind each seat — and this folding is load-bearing.

    Two seats in one room can hold the SAME account. That is not a hypothetical the schema invented:
    one browser, two tabs, the same dev token on both joins gives two seats, and `_standings()` is a
    list of seats, so it says that account twice over. `uq_game_result` would then write one row and
    `INSERT OR IGNORE` would silently drop the other — while a naive per-seat bump counted both, and
    `global_score` would no longer be the sum of the rows anyone can read back (#L223's exactness).

    Folding first makes the two agree by construction: one row per account, whose `score` IS what the
    bump adds. The first seat's `display_name` wins, because a name is decoration and the invariant is
    not.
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
    """Persist one finished game. Returns how many account rows were written — 0 for an all-guest game.

    `standings` is what `Room._standings()` produced (`player_id`, `display_name`, `score`), with
    `user_id` added by the caller. A row without one is a guest and is skipped: #L223's "a host without
    `auth0_id` doesn't get persisted to the DB".

    The three kinds of statement, in order:

      1. **the gate.** If `(room_code, game_no)` is already in the table this game was written before,
         and #L223's "repeated write of the same game changes nothing" means DO NOTHING. This is the
         only thing that makes the SCORE idempotent — `INSERT OR IGNORE` alone would insert nothing on
         a retry and then happily bump `global_score` a second time. It is also the cheap path: a retry
         costs one statement and changes nothing.
      2. **one multi-row INSERT OR IGNORE**, so ten accounts is one round trip rather than ten. The
         `OR IGNORE` covers the same account in two seats arriving unfolded — `_by_account` folds it
         first, so this is a wall and not the mechanism.
      3. **#L221's bump**, once per account, `global_score = global_score + ?` in the database rather
         than read-modify-write in Python.

    Then one commit, which is the point of doing all of it here: a caller cannot observe a game whose
    rows exist without the score they stand for.

    Raises rather than swallowing: `TypeError` for a score that is not an int (the exactness bullet),
    and whatever the driver raises for a broken FK or a locked database. #L255's answer to a failed
    write is that `game_finished` says `persisted: false` — the caller decides to say that, and it can
    only do so if this one propagates.
    """
    rows = list(_by_account(standings).values())
    if not rows:
        return 0                                    # a guest-only game issues zero statements

    gate = await conn.execute(
        "SELECT 1 FROM game_result WHERE room_code = ? AND game_no = ? LIMIT 1", (room_code, game_no))
    if await gate.fetchone() is not None:
        return 0                                    # already written; changing nothing IS the feature

    args: list = []
    for row in rows:
        score = row["score"]
        if not isinstance(score, int):
            # `#L223: global_score is an exact sum of round points (integer, no drift)`. SQLite would
            # store a float in an INTEGER column without complaining, and the drift would arrive later,
            # as a leaderboard nobody can explain — so refuse here, where the name of the culprit is
            # still on the screen. `points()` returns int today; this is the tripwire for whoever
            # changes it.
            raise TypeError(f"score for {row.get('display_name')} is {type(score).__name__}, "
                            f"not int: {score!r}")
        args.extend((room_code, game_no, row["user_id"], row["display_name"], score, city, rounds))

    await conn.execute(
        "INSERT OR IGNORE INTO game_result"
        " (room_code, game_no, user_id, display_name, score, city, rounds)"
        " VALUES " + ", ".join([_COLUMNS] * len(rows)), args)

    for row in rows:
        await user_repository.add_global_score(conn, row["user_id"], row["score"])

    await conn.commit()                        # one commit, so a half-written game is not a state
    return len(rows)
