"""`draw_listings` and the policy on top of it — one statement, listings drawn not photos,
and a city that cannot host the game refusing by name. F3 steps 1 and 4.

An in-memory DB only. `data/` is gitignored (#L260), so no test may open the live file, and
`db.connect(":memory:")` runs `schema.py` for free — which is also why the fixtures here use the
real tables instead of a convenient subset.

The shape under test is the one #L204 demands: the random limit has to be applied to LISTINGS,
before the join fans each one out into its photos. That is easy to write wrong and invisible when
it is wrong, because a wrong version still returns rows — it just returns two rounds wearing one
listing's pictures. Hence the listing with six photos, one photo and none: three listings, seven
photo rows, and every interesting branch in one fixture.
"""

import itertools

import pytest

from src.config import PRICE_BAND
from src.game.selection import NotEnoughListings, select_game_listings
from src.models import Listing, Photo
from src.repositories.db import connect
from src.repositories.listing_repository import draw_listings

_names = itertools.count()


class Counting:
    """Counts SQL statements. Step 8's budget check needs the same thing; when that step comes,
    move this to conftest.py rather than writing it twice."""

    def __init__(self, conn):
        self.conn, self.n = conn, 0

    async def execute(self, *args, **kwargs):
        self.n += 1
        return await self.conn.execute(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.conn, name)


@pytest.fixture
async def db():
    conn = await connect(":memory:")
    yield conn
    await conn.close()


async def add_photo(conn, listing_id: int, url: str, order: int) -> None:
    await conn.execute(
        "INSERT INTO photos (listing_id, image_url, display_order) VALUES (?, ?, ?)",
        (listing_id, url, order))
    await conn.commit()


async def add_listing(conn, *, city="Prague", price=5000.0, photos=()) -> int:
    """A listing plus its gallery, `display_order` = the position it was listed at."""
    n = next(_names)
    cursor = await conn.execute(
        "INSERT INTO listings (external_id, city, country, name, property_type, room_type,"
        " accommodates, reviews_count, price)"
        " VALUES (?, ?, 'Czechia', ?, 'Entire home', 'Entire home/apt', 2, 0, ?)",
        (f"l{n}", city, f"listing {n}", price))
    listing_id = cursor.lastrowid
    for i, url in enumerate(photos, start=1):
        await add_photo(conn, listing_id, url, i)
    await conn.commit()
    return listing_id


async def three_shaped_listings(conn) -> None:
    """6 photos / 1 photo / none — 3 listings, 7 photo rows."""
    await add_listing(conn, photos=[f"https://r2.test/a/{i}.jpg" for i in range(6)])
    await add_listing(conn, photos=["https://r2.test/b/0.jpg"])
    await add_listing(conn)


# --- the two properties the query exists to get right ------------------------------

async def test_the_whole_draw_is_one_sql_statement(db):
    """The budget for a whole game is two queries (#L204), and this is one of them. Any 'and now
    fetch the photos' added later is the acceptance bullet dying, so it is counted here."""
    await three_shaped_listings(db)
    counted = Counting(db)

    await draw_listings(counted, "Prague", 3, PRICE_BAND)

    assert counted.n == 1, f"the draw cost {counted.n} statements; the game may spend two"


async def test_the_limit_counts_listings_not_photos(db):
    """The trap #L204 names. `JOIN photos ... LIMIT 3` returns three PHOTO rows, which here would
    be listing A twice and listing B once — a five-round game that shows three flats."""
    await three_shaped_listings(db)

    drawn = await draw_listings(db, "Prague", 3, PRICE_BAND)

    assert len(drawn) == 3, f"got {len(drawn)} listings: the limit counted photos"
    assert len({listing.id for listing, _ in drawn}) == 3
    assert sorted(len(photos) for _, photos in drawn) == [0, 1, 6], "a gallery was clipped or merged"


# --- the halves that only look obvious ---------------------------------------------

async def test_a_listing_without_photos_still_plays(db):
    """`LEFT JOIN`, kept honest. The live DB happens to have zero photoless listings, so without
    this the branch is dead code pretending to be a safety net."""
    await add_listing(db)                                    # no photos at all
    await add_listing(db, photos=["https://r2.test/x/0.jpg"])

    drawn = await draw_listings(db, "Prague", 2, PRICE_BAND)

    assert sorted(len(photos) for _, photos in drawn) == [0, 1]
    bare = next(listing for listing, photos in drawn if not photos)
    assert isinstance(bare, Listing) and bare.price > 0, "the photoless row came back broken"


async def test_photos_arrive_in_display_order_not_rowid_order(db):
    """The gallery's order is a column, not insertion luck — it has to survive a reconnect."""
    listing_id = await add_listing(db)
    for order in (3, 1, 2):                                  # inserted deliberately out of order
        await add_photo(db, listing_id, f"https://r2.test/o/{order}.jpg", order)

    (_, photos), = await draw_listings(db, "Prague", 1, PRICE_BAND)

    assert [p.display_order for p in photos] == [1, 2, 3]
    assert [p.image_url for p in photos] == [f"https://r2.test/o/{i}.jpg" for i in (1, 2, 3)]


async def test_no_photo_from_one_listing_leaks_into_another(db):
    """Rows come back one per photo and are folded into pairs afterwards. A fold that keyed on
    anything but the listing id would show apartment A wearing apartment B's bathroom."""
    a = await add_listing(db, photos=["https://r2.test/a/1.jpg", "https://r2.test/a/2.jpg"])
    b = await add_listing(db, photos=["https://r2.test/b/1.jpg"])

    drawn = await draw_listings(db, "Prague", 2, PRICE_BAND)
    by_id = {listing.id: photos for listing, photos in drawn}

    assert [p.image_url for p in by_id[a]] == ["https://r2.test/a/1.jpg", "https://r2.test/a/2.jpg"]
    assert [p.image_url for p in by_id[b]] == ["https://r2.test/b/1.jpg"]
    assert all(p.listing_id == lid for lid, photos in by_id.items() for p in photos)


# --- the filters, and what they promise -------------------------------------------

async def test_price_band_is_inclusive_on_both_edges(db):
    """`BETWEEN` is inclusive, and `PRICE_BAND`'s edges are the difference between a playable
    flat and a silently missing one. Out-of-band listings must never be returned either."""
    lo, hi = PRICE_BAND
    inside = [await add_listing(db, price=lo), await add_listing(db, price=hi)]
    await add_listing(db, price=lo - 1)
    await add_listing(db, price=hi + 1)

    drawn = await draw_listings(db, "Prague", 10, PRICE_BAND)

    assert sorted(listing.id for listing, _ in drawn) == sorted(inside)


async def test_other_cities_are_never_drawn(db):
    """A Prague game must not turn up a Berlin flat, and the city filter must not quietly become
    a `LIKE` or a case-insensitive match someday."""
    for city in ("Berlin", "London", "New York"):
        await add_listing(db, city=city)
    prague = await add_listing(db)

    drawn = await draw_listings(db, "Prague", 10, PRICE_BAND)

    assert [listing.id for listing, _ in drawn] == [prague]


async def test_no_listing_repeats_within_one_draw(db):
    """#L204. With the whole game drawn at `start_game`, a repeat is a player seeing the same flat
    in round 2 and knowing the price."""
    for _ in range(20):
        await add_listing(db, photos=["https://r2.test/p/0.jpg"])

    drawn = await draw_listings(db, "Prague", 10, PRICE_BAND)

    assert len({listing.id for listing, _ in drawn}) == 10


async def test_the_draw_actually_randomises(db):
    """A `RANDOM()` that ends up outside the CTE, or a limit applied before the shuffle, shows up
    as the same five listings forever — which is invisible in a test that draws once."""
    for _ in range(20):
        await add_listing(db)

    seen = set()
    for _ in range(10):
        seen |= {listing.id for listing, _ in await draw_listings(db, "Prague", 5, PRICE_BAND)}

    assert len(seen) > 5, f"ten draws produced only {len(seen)} listings: the draw is stuck"


async def test_asking_for_more_than_the_city_has_returns_what_exists(db):
    """The contract `selection.py` is built on: this function reports the truth, and the caller
    decides whether a small city may host the game. Raising here would move that decision into
    the repository, and returning a padded list would give round 3 somebody else's flat.

    Reachable in tests long before production — conftest's own `seed_listings` holds two Prague
    listings, so a five-round game against it lands here.
    """
    await add_listing(db)
    await add_listing(db)

    drawn = await draw_listings(db, "Prague", 5, PRICE_BAND)

    assert len(drawn) == 2


async def test_the_repository_returns_models_and_keeps_the_price(db):
    """`price` survives here on purpose: the repository is allowed to know the answer, and
    `ListingPublic` is what strips it on the way out (step 0). If someone "helpfully" drops the
    price at this layer, the game cannot be scored — so it is asserted, not assumed."""
    listing_id = await add_listing(db, price=7420.0, photos=["https://r2.test/m/1.jpg"])

    (listing, photos), = await draw_listings(db, "Prague", 1, PRICE_BAND)

    assert isinstance(listing, Listing) and listing.id == listing_id and listing.price == 7420.0
    assert len(photos) == 1 and isinstance(photos[0], Photo)
    assert photos[0].id > 0 and photos[0].listing_id == listing_id


# --- the policy on top of the query: selection.py (step 4) ---------------------------

async def test_a_city_too_small_refuses_by_name(db):
    """`draw_listings` reports the truth, `select_game_listings` decides (#L156). The NAME is the
    thing under test: `ws.py` answers `error[NOT_ENOUGH_LISTINGS]` and keeps the socket open, and
    it can only do that if the refusal is a class of its own. A bare `ValueError` — what this was
    until step 4 — forces the caller into `except Exception`, which is the thing that would swallow
    a genuine bug along with it."""
    await add_listing(db)
    await add_listing(db)

    with pytest.raises(NotEnoughListings) as refused:
        await select_game_listings(db, city="Prague", rounds=3)

    # ws.py forwards str(exc) straight to the client, so the sentence is a user-facing string
    assert "Prague" in str(refused.value)
    assert "needed 3, got 2" in str(refused.value)


async def test_the_band_is_selections_choice_not_the_callers(db):
    """`PRICE_BAND` is supplied here, from config, and no caller can widen it — "n random listings
    for one game" is a rule about the game, which is why the card puts this file between the socket
    and the repository. Out-of-band listings must not count towards `rounds`, or a city with two
    playable flats and eight castles would look big enough to host five rounds."""
    for _ in range(2):
        await add_listing(db, price=PRICE_BAND[0] - 1)          # too cheap to be a night away
    for _ in range(3):
        await add_listing(db)

    drawn = await select_game_listings(db, city="Prague", rounds=3)
    assert all(PRICE_BAND[0] <= listing.price <= PRICE_BAND[1] for listing, _ in drawn)

    with pytest.raises(NotEnoughListings):
        await select_game_listings(db, city="Prague", rounds=4)     # three playable, not four


async def test_exactly_rounds_pairs_come_back_ready_to_deal(db):
    """What `StartGame.listings` receives, in one line: `rounds` pairs of (Listing, gallery). Not a
    padded list — a short city must refuse rather than repeat, because round 3 of a padded draw is
    somebody else's flat with a price the room already saw — and not a list of listings whose
    galleries were dropped inside the policy layer."""
    for _ in range(5):
        await add_listing(db, photos=["https://r2.test/s/1.jpg", "https://r2.test/s/2.jpg"])

    drawn = await select_game_listings(db, city="Prague", rounds=3)

    assert len(drawn) == 3, f"got {len(drawn)}: the policy changed the size of the game"
    assert len({listing.id for listing, _ in drawn}) == 3, "a listing repeats within one game"
    assert all(isinstance(listing, Listing) for listing, _ in drawn)
    assert all(len(photos) == 2 and all(isinstance(p, Photo) for p in photos)
               for _, photos in drawn), "the gallery did not survive the policy layer"
