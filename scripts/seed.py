#!/usr/bin/env python
"""Put listings in the database so a fresh clone can actually play.

A cloned repository has no `data/` directory — it is gitignored — and the app's own bootstrap creates
an EMPTY database: `db.connect()` makes the folder, runs the schema and returns a connection to a file
with no rows in it. Everything then starts fine, which is the problem. `/api/cities` answers `[]`, the
lobby's dropdown falls back to its one hardcoded option, and `start_game` refuses with
`NOT_ENOUGH_LISTINGS`. The test suite notices in only one way, by skipping: a clean clone gives
`131 passed, 8 skipped` where a seeded one gives `141 passed`.

    python scripts/seed.py                     # into data/guessbnb.db, 12 listings per city
    python scripts/seed.py --per-city 40       # a bigger pool, if you want 10-round games everywhere
    python scripts/seed.py --db elsewhere.db   # any file; the parent folder is created
    python scripts/seed.py --wipe-demo         # remove just these rows again

**What this is not.** It is not the dataset. The 2,000 real listings and 12,777 photos in the
development database came from an ETL script that scraped Airbnb and uploaded the pictures to an R2
bucket; that script lives outside this repository, and its output is not committed here. So these rows
are **synthetic**: real cities, real neighbourhoods, plausible prices, invented ids — enough to drive a
real game end to end, and no use as data. `photos.image_url` points at four hand-drawn SVGs under
`/static/demo/` rather than at the R2 bucket on purpose, for two reasons: the bucket is not part of the
repository, and a demo should not depend on somebody's third-party storage being reachable from the
school network. Three pictures a round is enough to exercise the gallery — the arrows, the counter, the
swipe, and the preload of the next image.

**Every price is inside `PRICE_BAND`.** That is the one property the seed genuinely has to have: the
draw filters on it (`listing_repository.draw_listings`), so a row outside the band is invisible to the
game and a city can look populated while still answering `NOT_ENOUGH_LISTINGS`. Hence importing the
band rather than retyping numbers — the same reason `play_demo.py` imports the round bounds.

Default 12 per city because `ROUNDS_RANGE` goes to 10 and the draw is without replacement: a city with
6 listings cannot host a 10-round game, and "London is too small for that" mid-demo is a bad way to
find out. Six of the twelve are hand-written per city and the rest are those rows again at different
prices and ids, which is enough variety for a scoreboard and honest about being filler.
"""

import argparse
import asyncio
import sqlite3
import sys
from pathlib import Path

# `python scripts/seed.py` puts scripts/ on sys.path, not the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import PRICE_BAND  # noqa: E402
from src.repositories.db import DB_PATH, connect  # noqa: E402

# Three pictures per listing, cycled, each leading on a different one so consecutive rounds of the
# same city do not all open on the same drawing. Served by the /static mount (see api/main.py).
PHOTOS = ("/static/demo/room-living.svg", "/static/demo/room-kitchen.svg",
          "/static/demo/room-bedroom.svg", "/static/demo/room-exterior.svg")

# neighbourhood, name, price CZK/night, latitude, longitude, accommodates, bedrooms, beds,
# bathrooms, rating, reviews, property_type, room_type
CITIES: dict[str, tuple[str, list[tuple]]] = {
    "Prague": ("Czechia", [
        ("Holešovice", "Bright flat near the Stromovka park", 1750, 50.1068, 14.4483, 3, 1, 2, 1.0, 4.7, 128,
         "Entire rental unit", "Entire home/apt"),
        ("Vinohrady", "Art-nouveau apartment with a balcony", 2400, 50.0703, 14.4567, 4, 2, 2, 1.0, 4.85, 214,
         "Entire rental unit", "Entire home/apt"),
        ("Karlín", "New loft by the Danube Towers", 3100, 50.0931, 14.4512, 2, 1, 1, 1.0, 4.6, 76,
         "Entire rental unit", "Entire home/apt"),
        ("Malá Strana", "Quiet room under the castle walls", 4350, 50.0875, 14.3956, 2, 1, 1, 1.0, 4.9, 341,
         "Private room in rental unit", "Private room"),
        ("Nové Město", "Studio five minutes from Old Town", 2890, 50.0874, 14.4213, 2, 0, 1, 1.0, 4.4, 89,
         "Entire rental unit", "Entire home/apt"),
        ("Žižkov", "Top-floor flat with a view of the tower", 1490, 50.0805, 14.4530, 5, 2, 3, 1.5, 4.3, 51,
         "Entire rental unit", "Entire home/apt"),
    ]),
    "Berlin": ("Germany", [
        ("Mitte", "Altbau with stucco and tall windows", 3450, 52.5219, 13.4017, 3, 1, 2, 1.5, 4.65, 190,
         "Entire rental unit", "Entire home/apt"),
        ("Kreuzberg", "Canal-side flat behind a courtyard", 2750, 52.4996, 13.4175, 2, 1, 1, 1.0, 4.55, 143,
         "Entire rental unit", "Entire home/apt"),
        ("Prenzlauer Berg", "Family apartment near Mauerpark", 4200, 52.5419, 13.4045, 5, 3, 3, 1.5, 4.8, 262,
         "Entire rental unit", "Entire home/apt"),
        ("Neukölln", "Ground-floor studio, own entrance", 1620, 52.4775, 13.4323, 2, 0, 1, 1.0, 4.2, 64,
         "Private room in rental unit", "Private room"),
        ("Friedrichshain", "Loft above a record shop", 3050, 52.5125, 13.4483, 3, 1, 2, 1.0, 4.5, 97,
         "Entire loft", "Entire home/apt"),
        ("Charlottenburg", "Renovated place near the Kurfürstendamm", 5100, 52.5048, 13.3090, 4, 2, 2, 2.0, 4.75, 158,
         "Entire rental unit", "Entire home/apt"),
    ]),
    "London": ("United Kingdom", [
        ("Shoreditch", "Warehouse conversion with a brick wall", 7400, 51.5265, -0.0786, 2, 1, 1, 1.0, 4.6, 211,
         "Entire loft", "Entire home/apt"),
        ("Camden", "Victorian terrace a street off the canal", 6100, 51.5416, -0.1426, 4, 2, 2, 1.5, 4.55, 174,
         "Entire home", "Entire home/apt"),
        ("Greenwich", "Riverside flat below the park", 4900, 51.4826, 0.0056, 3, 1, 2, 1.0, 4.7, 132,
         "Entire rental unit", "Entire home/apt"),
        ("Islington", "Garden room behind a Georgian terrace", 5500, 51.5387, -0.1038, 2, 1, 1, 1.0, 4.45, 88,
         "Private room in rental unit", "Private room"),
        ("Peckham", "Top-floor studio above the market", 3300, 51.4685, -0.0670, 1, 0, 1, 1.0, 4.3, 45,
         "Entire rental unit", "Entire home/apt"),
        ("Brixton", "Two-bed with a shared walled garden", 4200, 51.4613, -0.1141, 4, 2, 2, 1.0, 4.35, 69,
         "Entire rental unit", "Entire home/apt"),
    ]),
    "New York": ("United States", [
        ("Williamsburg", "Loft over Bedford Avenue", 9800, 40.7143, -73.9614, 2, 1, 1, 1.0, 4.6, 240,
         "Entire loft", "Entire home/apt"),
        ("Astoria", "Two-bedroom a short walk from the N", 7600, 40.7697, -73.9240, 4, 2, 2, 1.5, 4.5, 151,
         "Entire rental unit", "Entire home/apt"),
        ("Upper West Side", "Pre-war walk-up facing the park", 12400, 40.7870, -73.9754, 3, 2, 2, 1.0, 4.4, 118,
         "Entire rental unit", "Entire home/apt"),
        ("Bushwick", "Studio in a former brewery", 5400, 40.6980, -73.9219, 2, 0, 1, 1.0, 4.25, 73,
         "Entire rental unit", "Entire home/apt"),
        ("Harlem", "Brownstone floor with its own stoop", 8300, 40.8116, -73.9465, 5, 3, 3, 2.0, 4.7, 165,
         "Entire home", "Entire home/apt"),
        ("Long Island City", "High-rise with the river out front", 11200, 40.7465, -73.9440, 2, 1, 1, 1.5, 4.65, 197,
         "Entire condominium", "Entire home/apt"),
    ]),
}

# What the filler rows step by. Deliberately not random: two runs of this script must produce the same
# database, or "it worked on my machine" stops being checkable.
PRICE_STEP = 240


def _rows(city: str, per_city: int):
    """The city's hand-written rows, then repeats of them at other prices until `per_city` is reached."""
    country, hand_written = CITIES[city]
    slug = city.lower().replace(" ", "-")
    for index in range(per_city):
        (neighbourhood, name, price, lat, lon, accommodates, bedrooms, beds, bathrooms,
         rating, reviews, property_type, room_type) = hand_written[index % len(hand_written)]
        lap = index // len(hand_written)
        yield {
            "external_id": f"demo-{slug}-{index + 1:03d}",
            "city": city,
            "country": country,
            # A filler row says so in its own name, so nobody mistakes one for a real listing while
            # reading a results table. The neighbourhood is still where it says it is.
            "name": name if lap == 0 else f"{name} (copy {lap + 1})",
            "neighbourhood": neighbourhood,
            # Each lap nudges the pin by ~100 m so two copies are not the same point on the map —
            # which matters because the client shows the coordinates when Leaflet is unavailable.
            "latitude": round(lat + 0.0009 * lap, 6),
            "longitude": round(lon + 0.0009 * lap, 6),
            "property_type": property_type,
            "room_type": room_type,
            "accommodates": accommodates,
            "bedrooms": bedrooms,
            "beds": beds,
            "bathrooms": bathrooms,
            "rating": rating,
            "reviews_count": reviews,
            "price": _in_band(price + PRICE_STEP * lap),
        }


def _in_band(price: float) -> float:
    """Clamp into `PRICE_BAND`. A row outside it is not an error, it is a row the game will never see."""
    lo, hi = PRICE_BAND
    return float(min(max(price, lo), hi))


async def seed(db_path: str, per_city: int) -> int:
    conn = await connect(db_path)          # creates the parent folder and the schema, like the app does
    try:
        inserted = 0
        for city in CITIES:
            for row in _rows(city, per_city):
                cursor = await conn.execute(
                    "INSERT INTO listings (external_id, city, country, neighbourhood, latitude,"
                    " longitude, name, property_type, room_type, accommodates, bedrooms, beds,"
                    " bathrooms, rating, reviews_count, price)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (row["external_id"], row["city"], row["country"], row["neighbourhood"],
                     row["latitude"], row["longitude"], row["name"], row["property_type"],
                     row["room_type"], row["accommodates"], row["bedrooms"], row["beds"],
                     row["bathrooms"], row["rating"], row["reviews_count"], row["price"]))
                for order in range(1, 4):    # three pictures a round; the gallery wraps
                    await conn.execute(
                        "INSERT INTO photos (listing_id, image_url, display_order) VALUES (?, ?, ?)",
                        (cursor.lastrowid, PHOTOS[(inserted + order) % len(PHOTOS)], order))
                inserted += 1
        await conn.commit()
        return inserted
    finally:
        await conn.close()


def wipe_demo(db_path: str) -> int:
    """Delete only what this script wrote. The real dataset shares the table, so the `demo-` prefix on
    `external_id` is the whole safety of this — it is also why the ids are not plain integers."""
    conn = sqlite3.connect(db_path)
    try:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM listings WHERE external_id LIKE 'demo-%'")]
        conn.executemany("DELETE FROM photos WHERE listing_id = ?", [(i,) for i in ids])
        conn.execute("DELETE FROM listings WHERE external_id LIKE 'demo-%'")
        conn.commit()
        return len(ids)
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=DB_PATH, help=f"SQLite file (default: {DB_PATH})")
    parser.add_argument("--per-city", type=int, default=12,
                        help="listings per city (default 12, enough for a 10-round game)")
    parser.add_argument("--force", action="store_true",
                        help="seed even if the database already holds listings")
    parser.add_argument("--wipe-demo", action="store_true",
                        help="remove previously seeded demo rows and exit")
    args = parser.parse_args()

    if args.wipe_demo:
        if not Path(args.db).is_file():
            print(f"nothing to remove: {args.db} does not exist")
            return 0
        print(f"removed {wipe_demo(args.db)} demo listing(s) from {args.db}")
        return 0

    if Path(args.db).is_file():
        existing = sqlite3.connect(args.db).execute("SELECT count(*) FROM listings").fetchone()[0]
        if existing and not args.force:
            print(f"{args.db} already holds {existing} listing(s) — leaving them alone.")
            print("Re-run with --force to add demo rows alongside them, or --wipe-demo to remove "
                  "demo rows this script added earlier.")
            return 0
    elif Path(args.db) != Path(DB_PATH):
        print(f"creating {args.db}")

    inserted = asyncio.run(seed(args.db, args.per_city))
    print(f"seeded {inserted} listing(s) into {args.db}: "
          + ", ".join(f"{city} {args.per_city}" for city in CITIES))
    print("next:  uvicorn src.api.main:app --port 8000     then open http://127.0.0.1:8000/")
    print("       (no --reload — it wipes in-memory rooms mid-round; README has the details)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
