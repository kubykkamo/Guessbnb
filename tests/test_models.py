import pytest
from src.models import Listing, ListingPublic

# 1. Přímá instance (souřadnice se oříznou na 3 desetinná místa)
def test_listing_public():
    pub = ListingPublic(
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

    assert pub.latitude == 50.087
    assert pub.longitude == 14.421
    assert not hasattr(pub, "price")

    # 2. Převod z plného DB modelu Listing (takhle to pak budeš volat před odesláním na socket)
    full_listing = Listing(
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
        price=3450,
    )

    sanitized = ListingPublic.model_validate(full_listing.model_dump())

    assert not hasattr(sanitized, "price")
    assert "price" not in sanitized.model_dump()