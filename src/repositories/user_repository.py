"""CRUD for the users table. Every write ends with commit(), nothing more — and every `commit()` is
taken under `db.write_lock(conn)`, because one connection is shared for the whole process and a commit
here would otherwise persist whatever another repository had half-written on the same connection."""

import aiosqlite

from src.models import User, UserCreate
from src.repositories.db import write_lock


async def create_user(conn: aiosqlite.Connection, data: UserCreate) -> User:
    async with write_lock(conn):
        cursor = await conn.execute(
            "INSERT INTO users (auth0_id, username) VALUES (?, ?)",
            (data.auth0_id, data.username),
        )
        await conn.commit()
        return await get_user(conn, cursor.lastrowid)


async def create_account(conn, *, auth0_id: str, username: str, password_hash: str) -> User:
    """Registration writes all three identity columns at once; a row without a hash cannot log in."""
    async with write_lock(conn):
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


async def delete_user(conn: aiosqlite.Connection, user_id: int) -> bool:
    async with write_lock(conn):
        cursor = await conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        await conn.commit()
        return cursor.rowcount > 0


async def add_global_score(conn: aiosqlite.Connection, user_id: int, points: int) -> int:
    """Add to an account's total. The addition happens in the database, never as a read-modify-write:
    two rooms finishing in the same second would each read the old total and one game would vanish.

    This does not commit. `game_result_repository.record_game` owns the commit, so a game is never
    counted without its rows.

    Returns `rowcount`, where 0 means the account stopped existing. There is deliberately no whole-row
    update in this module: an `UPDATE` that lists some columns and not `password_hash` quietly logs an
    account out.
    """
    cursor = await conn.execute(
        "UPDATE users SET global_score = global_score + ? WHERE id = ?", (points, user_id))
    return cursor.rowcount
