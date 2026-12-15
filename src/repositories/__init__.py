"""Persistence: `connect()` in db.py plus one module per table.

Photos have no module of their own: `listing_repository.draw_listings` JOINs them onto its draw, so
the whole game costs one statement.

`game_result_repository` and `schema` are imported by path, not re-exported, so neither is reachable
two ways.
"""

from src.repositories import listing_repository, user_repository
from src.repositories.db import connect

__all__ = [
    "connect",
    "listing_repository",
    "user_repository",
]
