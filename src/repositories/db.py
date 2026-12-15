

import asyncio
from pathlib import Path
from weakref import WeakKeyDictionary

import aiosqlite

from src.repositories.schema import SCHEMA

DB_PATH = "data/guessbnb.db"

_locks: "WeakKeyDictionary" = WeakKeyDictionary()


def write_lock(conn) -> asyncio.Lock:
    """Serialise whole writes on one connection.

    The process shares a single connection and a `commit()` commits everything open on it, so an
    unrelated `commit()` landing mid-way through `record_game` would persist its rows without their
    `global_score` bump.

    Per connection rather than module-level: an `asyncio.Lock` binds to the loop that first awaits
    it, and a test's `:memory:` connection must not contend with the app's file connection.

    Take it around every statement that ends in `commit()`. `add_global_score` does not —
    `record_game` already holds it, and `asyncio.Lock` is not reentrant.
    """
    return _locks.setdefault(conn, asyncio.Lock())


async def connect(path: str | Path = DB_PATH) -> aiosqlite.Connection:
    
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA foreign_keys=ON")
    await conn.executescript(SCHEMA)
    await conn.commit()
    return conn
