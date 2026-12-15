"""Reads over the listings table — the two the game makes.

A function lives here because something in `src/` calls it. Writing the table is `scripts/seed.py`'s
job, and the schema is `repositories/schema.py`.
"""

import aiosqlite

from src.models import Listing, Photo


async def list_cities(conn: aiosqlite.Connection) -> list[str]:
    """Cities that have listings. Backs `GET /api/cities`, so a city the host can pick is by
    construction a city the draw can supply.
    """
    cursor = await conn.execute("SELECT DISTINCT city FROM listings ORDER BY city")
    rows = await cursor.fetchall()
    return [row["city"] for row in rows]


async def draw_listings(
    conn: aiosqlite.Connection,
    city: str,
    count: int,
    price_band: tuple[int, int],
) -> list[tuple[Listing, list[Photo]]]:
    """Draw `count` distinct random listings in `city` within `price_band` with their photos."""
    min_price, max_price = price_band
    cursor = await conn.execute(
        """
        WITH picked AS (
            SELECT l.*, ROW_NUMBER() OVER (ORDER BY RANDOM()) AS draw_no
            FROM listings l
            WHERE l.city = ?
              AND l.price BETWEEN ? AND ?
            ORDER BY draw_no
            LIMIT ?
        )
        SELECT picked.*,
               p.id AS photo_id,
               p.image_url AS photo_url,
               p.display_order AS photo_order
        FROM picked
        LEFT JOIN photos p ON p.listing_id = picked.id
        ORDER BY picked.draw_no, p.display_order
        """,
        (city, min_price, max_price, count),
    )
    rows = await cursor.fetchall()

    drawn: dict[int, tuple[Listing, list[Photo]]] = {}
    for row in rows:
        listing_id = row["id"]
        if listing_id not in drawn:
            drawn[listing_id] = (Listing(**dict(row)), [])
        if row["photo_id"] is not None:
            drawn[listing_id][1].append(
                Photo(
                    id=row["photo_id"],
                    listing_id=listing_id,
                    image_url=row["photo_url"],
                    display_order=row["photo_order"],
                )
            )
    return list(drawn.values())
