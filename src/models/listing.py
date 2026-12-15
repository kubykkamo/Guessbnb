"""LISTINGS table — one row per place the game can show.

Field descriptions are English because they are not comments: pydantic publishes them as the OpenAPI
schema, so a marker opening `/docs` reads them. The rest of the project is English for the same reason.

The write path is `scripts/seed.py` for a fresh clone and an out-of-repository ETL for the development
database; nothing in `src/` inserts a listing, which is why this module has no `create_listing` beside it
(see `repositories/listing_repository.py` for that story).
"""

from pydantic import BaseModel, Field


class ListingCreate(BaseModel):
    external_id: str = Field(..., min_length=1, max_length=64, description="Upstream id, unique")
    city: str = Field(..., min_length=1, max_length=64, description="What the host picks; the draw filters on it")
    country: str = Field(..., min_length=1, max_length=64, description="Shown beside the city (Czechia, United States)")
    neighbourhood: str | None = Field(None, max_length=64, description="Sent to clients — the hint that is not a price")
    latitude: float | None = Field(None, ge=-90, le=90, description="Map pin; nullable, and rounded to ~110 m on the wire")
    longitude: float | None = Field(None, ge=-180, le=180, description="Map pin; nullable")
    name: str = Field(..., min_length=1, max_length=200, description="Listing title (e.g. Cozy Apartment)")
    property_type: str = Field(..., min_length=1, max_length=64, description="Entire home, Private room, …")
    room_type: str = Field(..., min_length=1, max_length=64, description="Entire home/apt / Private room / Shared room / Hotel room")
    accommodates: int = Field(..., ge=1, description="Sleeping capacity")
    bedrooms: int | None = Field(None, ge=0, description="Bedroom count")
    beds: int | None = Field(None, ge=0, description="Bed count")
    bathrooms: float | None = Field(None, ge=0, description="Bathrooms (1.5 = a half bath shares a room)")
    rating: float | None = Field(None, ge=0, le=5, description="Average rating (e.g. 4.85)")
    reviews_count: int = Field(0, ge=0, description="Review count behind that rating")
    price: float = Field(..., gt=0, description="THE ANSWER. CZK per night — never leaves the server (see listing_public.py)")


class Listing(ListingCreate):
    id: int
