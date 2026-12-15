"""PHOTOS table — a URL and an order. The bytes live in object storage, never here.

`display_order` is what makes one of the three pictures the cover, which is why the draw returns
`(Listing, [Photo])` pairs rather than a flat list of URLs: dropping to URLs loses the cover.
"""

from pydantic import BaseModel, Field


class PhotoCreate(BaseModel):
    listing_id: int = Field(..., gt=0, description="Owning listing (listings.id)")
    image_url: str = Field(..., min_length=1, max_length=2048, description="Absolute URL — R2 for the development data, /static/demo/ for seeded rows")
    display_order: int = Field(..., ge=1, description="Display position (1 is the cover)")


class Photo(PhotoCreate):
    id: int
