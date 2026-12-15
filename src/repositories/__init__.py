"""Persistence: `connect()` in db.py and the read/write functions in the individual modules.

Two modules, not three. `photo_repository.py` was the third and it is gone: five functions, none with
a caller, left behind when the ETL script that used them stopped being part of this repository. The
photos a round shows are read by `listing_repository.draw_listings`, which JOINs them onto its own
draw rather than going through a second query — one statement for the whole game (#L204), which a
per-listing photo read would have broken the moment it was wired up. `Photo` stays in `models/`,
because that folder mirrors `ERD.drawio` and the entity is real; only the dead accessors went.

`game_result_repository` is not re-exported here. It is imported by path at `api/ws.py`, and adding
it to this list would make one module reachable two ways for no reason — the same reason `schema` is
not here either.
"""

from src.repositories import listing_repository, user_repository
from src.repositories.db import connect

__all__ = [
    "connect",
    "listing_repository",
    "user_repository",
]
