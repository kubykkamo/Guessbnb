from pydantic import BaseModel, Field, field_validator


class ListingPublic(BaseModel):
    """What a client may know about a listing.

    No `price` and no `external_id`: the price is the answer to the round, and the source id is the
    live listing's own address — `airbnb.com/rooms/<external_id>` is the same lookup.
    """

    id: int
    city: str = Field(..., min_length=1, max_length=64)
    country: str = Field(..., min_length=1, max_length=64)
    neighbourhood: str | None = Field(None, max_length=64)
    latitude: float | None = Field(None, ge=-90, le=90)
    longitude: float | None = Field(None, ge=-180, le=180)
    name: str = Field(..., min_length=1, max_length=200)
    property_type: str = Field(..., min_length=1, max_length=64)
    room_type: str = Field(..., min_length=1, max_length=64)
    accommodates: int = Field(..., ge=1)
    bedrooms: int | None = Field(None, ge=0)
    beds: int | None = Field(None, ge=0)
    bathrooms: float | None = Field(None, ge=0)
    rating: float | None = Field(None, ge=0, le=5)
    reviews_count: int = Field(0, ge=0)

    @field_validator("latitude", "longitude")
    @classmethod
    def round_coordinates(cls, value: float | None) -> float | None:
        if value is not None:
            return round(value, 3)
        return value

