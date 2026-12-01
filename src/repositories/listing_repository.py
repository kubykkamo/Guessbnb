"""CRUD for the listings table."""

import aiosqlite

from src.models import Listing, ListingCreate, Photo


async def create_listing(conn: aiosqlite.Connection, data: ListingCreate) -> Listing:
    cursor = await conn.execute(
        "INSERT INTO listings (external_id, city, country, neighbourhood, latitude,"
        " longitude, name, property_type, room_type, accommodates, bedrooms, beds,"
        " bathrooms, rating, reviews_count, price)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            data.external_id,
            data.city,
            data.country,
            data.neighbourhood,
            data.latitude,
            data.longitude,
            data.name,
            data.property_type,
            data.room_type,
            data.accommodates,
            data.bedrooms,
            data.beds,
            data.bathrooms,
            data.rating,
            data.reviews_count,
            data.price,
        ),
    )
    await conn.commit()
    return await get_listing(conn, cursor.lastrowid)


async def get_listing(conn: aiosqlite.Connection, listing_id: int) -> Listing | None:
    cursor = await conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,))
    row = await cursor.fetchone()
    return Listing(**dict(row)) if row else None


async def list_listings(conn: aiosqlite.Connection, limit: int = 100, offset: int = 0) -> list[Listing]:
    cursor = await conn.execute(
        "SELECT * FROM listings ORDER BY id LIMIT ? OFFSET ?", (limit, offset)
    )
    rows = await cursor.fetchall()
    return [Listing(**dict(row)) for row in rows]


async def list_cities(conn: aiosqlite.Connection) -> list[str]:
    """Cities in which we have imported listings."""
    cursor = await conn.execute("SELECT DISTINCT city FROM listings ORDER BY city")
    rows = await cursor.fetchall()
    return [row["city"] for row in rows]


async def update_listing(conn: aiosqlite.Connection, listing: Listing) -> Listing | None:
    await conn.execute(
        "UPDATE listings SET external_id = ?, city = ?, country = ?, neighbourhood = ?,"
        " latitude = ?, longitude = ?, name = ?, property_type = ?, room_type = ?,"
        " accommodates = ?, bedrooms = ?, beds = ?, bathrooms = ?, rating = ?,"
        " reviews_count = ?, price = ? WHERE id = ?",
        (
            listing.external_id,
            listing.city,
            listing.country,
            listing.neighbourhood,
            listing.latitude,
            listing.longitude,
            listing.name,
            listing.property_type,
            listing.room_type,
            listing.accommodates,
            listing.bedrooms,
            listing.beds,
            listing.bathrooms,
            listing.rating,
            listing.reviews_count,
            listing.price,
            listing.id,
        ),
    )
    await conn.commit()
    return await get_listing(conn, listing.id)


async def delete_listing(conn: aiosqlite.Connection, listing_id: int) -> bool:
    cursor = await conn.execute("DELETE FROM listings WHERE id = ?", (listing_id,))
    await conn.commit()
    return cursor.rowcount > 0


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