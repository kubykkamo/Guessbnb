"""Listing selection policy for a game."""

import aiosqlite

from src.game.state import Drawn
from src.repositories.listing_repository import draw_listings
from src.config import PRICE_BAND

class NotEnoughListings(Exception):
    """The city cannot supply enough listings inside PRICE_BAND."""

async def select_game_listings(
    conn: aiosqlite.Connection,
    city: str,
    rounds: int,
) -> list[Drawn]:
    """Draw the whole game in one query, as `(listing, photos)` pairs for `start_game`.

    The pairs pass through untouched: reducing them to URLs here would drop `display_order`, the only
    thing marking which picture is the cover, and would do `ws.py`'s job in the wrong layer.

    The draw is uniform inside `PRICE_BAND` — no weighted wildcard round.

    `rounds` is not range-checked; `protocol.py` bounds it with `ROUNDS_RANGE` on the way in.
    """
    drawn = await draw_listings(conn, city=city, count=rounds, price_band=PRICE_BAND)
    if len(drawn) < rounds:
        raise NotEnoughListings(
            f"Not enough listings in '{city}' within {PRICE_BAND}: "
            f"needed {rounds}, got {len(drawn)}"
        )
    return drawn