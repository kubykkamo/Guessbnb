"""CRUD for the users table. Every write ends with commit(), nothing more."""

import aiosqlite

from src.models import User, UserCreate


async def create_user(conn: aiosqlite.Connection, data: UserCreate) -> User:
    cursor = await conn.execute(
        "INSERT INTO users (auth0_id, username) VALUES (?, ?)",
        (data.auth0_id, data.username),
    )
    await conn.commit()
    return await get_user(conn, cursor.lastrowid)


async def create_account(conn, *, auth0_id: str, username: str, password_hash: str) -> User:
    """Registration writes all three identity columns at once; a row without a hash cannot log in."""
    cursor = await conn.execute(
        "INSERT INTO users (auth0_id, username, password_hash) VALUES (?, ?, ?)",
        (auth0_id, username, password_hash),
    )
    await conn.commit()
    return await get_user(conn, cursor.lastrowid)


async def get_user_by_username(conn: aiosqlite.Connection, username: str) -> User | None:
    """NOCCASE lookup, so login matches the unique index rather than arguing with it."""
    cursor = await conn.execute("SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,))
    row = await cursor.fetchone()
    return User(**dict(row)) if row else None


async def get_user(conn: aiosqlite.Connection, user_id: int) -> User | None:
    cursor = await conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))
    row = await cursor.fetchone()
    return User(**dict(row)) if row else None


async def list_users(conn: aiosqlite.Connection, limit: int = 100, offset: int = 0) -> list[User]:
    cursor = await conn.execute(
        "SELECT * FROM users ORDER BY global_score DESC LIMIT ? OFFSET ?", (limit, offset)
    )
    rows = await cursor.fetchall()
    return [User(**dict(row)) for row in rows]


async def update_user(conn: aiosqlite.Connection, user: User) -> User | None:
    await conn.execute(
        "UPDATE users SET auth0_id = ?, username = ?, global_score = ? WHERE id = ?",
        (user.auth0_id, user.username, user.global_score, user.id),
    )
    await conn.commit()
    return await get_user(conn, user.id)


async def delete_user(conn: aiosqlite.Connection, user_id: int) -> bool:
    cursor = await conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    await conn.commit()
    return cursor.rowcount > 0


async def get_user_by_auth0_id(conn: aiosqlite.Connection, auth0_id: str) -> User | None:
    """The read every identity path needs: the account behind an Auth0 subject claim.

    `get_user` looks up by PRIMARY KEY, which nothing outside the database knows. `users.auth0_id`
    holds the subject claim — `local:<username>` since F6 (`ERD.drawio`, "Unique").
    """
    cursor = await conn.execute("SELECT * FROM users WHERE auth0_id = ?", (auth0_id,))
    row = await cursor.fetchone()
    return User(**dict(row)) if row else None


async def add_global_score(conn: aiosqlite.Connection, user_id: int, points: int) -> int:
    """`UPDATE users SET global_score = global_score + ?` — #L221's sentence, word for word.

    Not `update_user(user)`, which is the read-modify-write this exists to avoid: two rooms finishing
    in the same second would each read the old total, each write old + their own game, and one game
    would vanish. The addition happens in the database, so it cannot be interleaved with anybody else's.

    **This function does not commit,** which is the one exception to this module's opening line and is
    #L221's other sentence — `record_results` "writes multiple queries in a single commit". A bump that
    committed on its own would let a game be half-written and already counted: rows in `game_result`
    without the score they stand for. The caller owns the commit (`game_result_repository.record_game`),
    and the gate in front of it is what makes re-running the whole thing safe.

    Returns `rowcount` rather than the new total: 0 means the account stopped existing between the
    insert and here, which `foreign_keys=ON` makes about as unlikely as it sounds, and is worth being
    able to see rather than having to infer from a leaderboard that looks short.
    """
    cursor = await conn.execute(
        "UPDATE users SET global_score = global_score + ? WHERE id = ?", (points, user_id))
    return cursor.rowcount
