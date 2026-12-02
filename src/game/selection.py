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
    """Draw the whole game in one query and hand it to `start_game` as `(listing, photos)` pairs.

    The pairs pass through untouched on purpose. Stripping them to `list[str]` of URLs here would
    throw away `display_order` — the only thing telling a client which picture is the cover — and
    would do `ws.py`'s job in the wrong layer: turning state into wire shapes is what `_wire` is
    for, which is also why `_player_dict` lives there (#L24). `Room.handle()` takes exactly this
    shape, and one pair becomes one `round_started`, listing and gallery together (#L118).

    The draw is uniform inside `PRICE_BAND`: no weighted wildcard round. Decided 2026-12-01 — the
    docx never mentions castles — and written down here so the absence reads as a decision rather
    than an oversight. Adding it later is one function in this file.

    `rounds` is not range-checked: `protocol.py` already bounds it with `ROUNDS_RANGE` on the way
    in, and a second copy of that bound here would only be a second place to be wrong.
    """
    drawn = await draw_listings(conn, city=city, count=rounds, price_band=PRICE_BAND)
    if len(drawn) < rounds:
        raise NotEnoughListings(
            f"Not enough listings in '{city}' within {PRICE_BAND}: "
            f"needed {rounds}, got {len(drawn)}"
        )
    return drawn