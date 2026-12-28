from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from backend.app.schemas.not_null import IgnoresNullForRequiredColumns
from backend.app.services.location_service import normalize_location_name

MAX_SPOOLS_LIMIT = 1000


class LocationCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    identifier: str | None = Field(default=None, max_length=100)
    max_spools: int | None = Field(default=None, ge=1, le=MAX_SPOOLS_LIMIT)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        return normalize_location_name(v)


class LocationUpdate(IgnoresNullForRequiredColumns):
    __orm_table__ = "locations"
    name: str | None = Field(default=None, min_length=1, max_length=255)
    identifier: str | None = Field(default=None, max_length=100)
    # An explicit null clears the limit; leaving the key out keeps it.
    max_spools: int | None = Field(default=None, ge=1, le=MAX_SPOOLS_LIMIT)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return normalize_location_name(v)


class LocationResponse(BaseModel):
    id: int
    name: str
    identifier: str | None = None
    max_spools: int | None = None
    spool_count: int = 0
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True
