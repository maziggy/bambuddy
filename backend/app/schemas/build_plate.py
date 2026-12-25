"""Schemas for build plate tracking (#1306)."""

from typing import Annotated

from pydantic import AfterValidator, BaseModel, BeforeValidator, Field

from backend.app.services.build_plate_config import PATTERN_MAX_LENGTH
from backend.app.utils.bed_types import BED_TYPES


def _check_base_type(v: str) -> str:
    if v not in BED_TYPES:
        raise ValueError(f"must be one of: {', '.join(BED_TYPES)}")
    return v


BaseType = Annotated[str, AfterValidator(_check_base_type)]
# Spaces are collapsed before the length is checked.
PatternName = Annotated[
    str,
    BeforeValidator(lambda v: " ".join(v.split()) if isinstance(v, str) else v),
    Field(max_length=PATTERN_MAX_LENGTH),
]


class PlatePatternIn(BaseModel):
    base_type: BaseType
    name: Annotated[PatternName, Field(min_length=1)]
    # The name this pattern had, when it is being renamed.
    renamed_from: PatternName | None = None


class BuildPlateList(BaseModel):
    """The plates the user owns: the ticked base types and the patterns under them."""

    types: list[BaseType]
    patterns: list[PlatePatternIn] = []


class BuildPlateConfigUpdate(BuildPlateList):
    # The list this one was edited from. Omit to replace whatever is stored.
    based_on: BuildPlateList | None = None


class PlateTypeInfo(BaseModel):
    key: str
    label: str
    owned: bool
    installed_on: list[int] = []  # printer ids with a plate of this type fitted
    waiting_jobs: int = 0  # pending jobs whose file needs this type


class PlatePatternInfo(BaseModel):
    base_type: str
    name: str
    label: str  # "Smooth PEI Plate · Carbon Fiber"
    installed_on: list[int] = []
    waiting_jobs: int = 0  # pending jobs that asked for this pattern


class BuildPlateConfigResponse(BaseModel):
    types: list[PlateTypeInfo]
    patterns: list[PlatePatternInfo]
    pattern_suggestions: list[str]


class InstalledPlateUpdate(BaseModel):
    """Body for recording the plate on a printer; a null ``plate_type`` stops tracking it."""

    plate_type: BaseType | None = None
    pattern: PatternName | None = None
