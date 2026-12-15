"""`ListingPublic` — the redaction boundary, checked at the model rather than on the wire.

Two things, because they are two different mistakes:

1. **Coordinates are rounded to 3 decimals** (~110 m). A precise pin would let a player zoom to the
   front door and read the price off the street, so the rounding is part of the price-leak wall, not
   a display preference — and it belongs in the model, where every path out of the database has to
   pass, rather than in whatever client happens to be drawing the map. `maxZoom: 15` in screens.js is
   the same decision made geometrically.
2. **`price` cannot survive a conversion**, whether the public model was built by hand or validated
   out of a full `Listing`. `test_no_price_leak.py` is the end-to-end version of this claim, walking
   the actual `round_started` frame against a key whitelist; this is the unit version, and it is the
   one that says which of the two directions broke.
"""

from src.models import Listing, ListingPublic

# One listing, both shapes. Written out rather than built by a helper because the field list IS the
# test: a field added to `Listing` and forgotten in `ListingPublic` is precisely the bug here, and a
# dict-spreading fixture would hide exactly that diff.
FIELDS = dict(
    id=42,
    external_id="12345678",
    city="Prague",
    country="Czechia",
    neighbourhood="Praha 1",
    latitude=50.0874654,
    longitude=14.4212537,
    name="Cozy Apartment near Old Town Square",
    property_type="Entire rental unit",
    room_type="Entire home/apt",
    accommodates=4,
    bedrooms=1,
    beds=2,
    bathrooms=1.0,
    rating=4.85,
    reviews_count=128,
)


def test_listing_public():
    """Built directly: the rounding happens on the way IN, not on the way out."""
    pub = ListingPublic(**FIELDS)

    assert pub.latitude == 50.087, "latitude reached the client with more precision than ~110 m"
    assert pub.longitude == 14.421
    assert not hasattr(pub, "price")


def test_listing_public_from_a_full_listing():
    """Converted from the DB row: the field the table has and the client must not is dropped, silently
    and by construction. `model_validate` ignores unknown keys, which is the whole mechanism — so it is
    asserted rather than assumed, in both directions the value could leak back out."""
    full_listing = Listing(**FIELDS, price=3450)

    sanitized = ListingPublic.model_validate(full_listing.model_dump())

    assert not hasattr(sanitized, "price")
    assert "price" not in sanitized.model_dump()
