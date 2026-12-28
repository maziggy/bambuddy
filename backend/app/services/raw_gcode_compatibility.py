"""Check a raw G-code source against one explicitly configured printer profile."""

import hashlib
import json
import logging
from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from backend.app.schemas.print_queue import QueueLabel
from backend.app.utils.library_files import RawGcodeError

_ProfileText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
_Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]

logger = logging.getLogger(__name__)

_INVALID_PROFILE_LOG_LIMIT = 64
_reported_invalid_profiles: set[tuple[int, str]] = set()


class RawGcodePrinterProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: _ProfileText
    printer_model: _ProfileText
    nozzle_mm: float = Field(gt=0, le=5, allow_inf_nan=False)


class StoredRawGcodePrinterProfile(RawGcodePrinterProfile):
    binding_id: UUID

    @property
    def sha256(self) -> str:
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(canonical.encode()).hexdigest()


def _report_invalid_profile(raw_profile: object, *, printer_id: int | None, log: logging.Logger | None) -> None:
    """Report a drifted stored profile once, not on every poll or command."""
    fingerprint = (printer_id or 0, repr(raw_profile)[:512])
    if fingerprint in _reported_invalid_profiles:
        return
    if len(_reported_invalid_profiles) >= _INVALID_PROFILE_LOG_LIMIT:
        _reported_invalid_profiles.clear()
    _reported_invalid_profiles.add(fingerprint)
    (log or logger).error(
        "Stored raw G-code profile does not match the current schema and is ignored; "
        "save the profile again to re-enable raw dispatch: printer_id=%s",
        printer_id,
    )


def parse_stored_profile(
    raw_profile: object, *, printer_id: int | None = None, log: logging.Logger | None = None
) -> StoredRawGcodePrinterProfile | None:
    """Parse a stored profile; schema drift means "no usable profile", not a 500.

    ``PrinterPreview.raw_gcode_profile`` outlives schema changes, so every reader
    must treat an unparsable row as "this preview cannot dispatch" and report
    that with its own stable error - a leaking ``ValidationError`` would surface
    as an unhandled 500 on dispatch, reconciliation and staging.
    """
    if not raw_profile:
        return None
    try:
        return StoredRawGcodePrinterProfile.model_validate(raw_profile)
    except ValidationError:
        _report_invalid_profile(raw_profile, printer_id=printer_id, log=log)
        return None


class RawGcodeQueueCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    printer_id: int = Field(gt=0)
    label: QueueLabel | None = None
    library_file_id: int | None = Field(default=None, gt=0)
    archive_id: int | None = Field(default=None, gt=0)
    source_sha256: _Sha256
    profile_sha256: _Sha256
    material: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    plate_ready: bool = Field(strict=True)
    confirm_missing_metadata: bool = Field(default=False, strict=True)
    scheduled_time: datetime | None = None

    @model_validator(mode="after")
    def one_file(self):
        if (self.library_file_id is None) == (self.archive_id is None):
            raise ValueError("Select exactly one library file or archive.")
        return self


def missing_compatibility_fields(metadata: dict, profile: RawGcodePrinterProfile, material: str) -> list[str]:
    """Reject explicit conflicts and return only gaps a scoped user can attest."""
    if metadata["conflicting_fields"]:
        raise RawGcodeError("The G-code contains conflicting or invalid profile declarations.")
    if set(metadata["observed_tools"]) - {"T0", "extruder"}:
        raise RawGcodeError("The G-code selects a tool outside the supported single-tool profile.")
    expected = {
        "printer_model": profile.printer_model,
        "printer_profile": profile.name,
        "nozzle_diameters_mm": [profile.nozzle_mm],
        "filament_types": [material.strip().upper()],
    }
    declared = metadata["declared"]
    missing = []
    for field, required in expected.items():
        if field not in declared:
            missing.append(field)
            continue
        actual = declared[field]
        if field == "filament_types":
            actual = [value.strip().upper() for value in actual]
        if actual != required:
            raise RawGcodeError(f"Declared G-code metadata conflicts with the selected profile: {field}.")
    return missing
