from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.app.schemas.not_null import IgnoresNullForRequiredColumns


class ArchiveBase(BaseModel):
    print_name: str | None = None
    is_favorite: bool | None = None
    tags: str | None = None
    notes: str | None = None
    cost: float | None = None
    failure_reason: str | None = None
    quantity: int | None = None  # Number of items printed
    # User-defined link (Printables, Thingiverse, etc.)
    external_url: str | None = None


class ArchiveUpdate(IgnoresNullForRequiredColumns, ArchiveBase):
    __orm_table__ = "print_archives"

    # The file's own G-code clears the build plate (#630). Turning it on needs
    # printers:clear_plate.
    clears_plate: bool | None = None
    cost: float | None = Field(default=None, ge=0, le=1_000_000, allow_inf_nan=False)
    filament_used_grams: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    printer_id: int | None = None
    project_id: int | None = None
    status: str | None = Field(default=None, pattern="^(completed|failed|aborted|cancelled)$")


class OutcomeConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: int = Field(gt=0, strict=True)
    good_quantity: int = Field(ge=0, le=1000000, strict=True)
    reject_quantity: int = Field(ge=0, le=1000000, strict=True)
    failure_reason: str | None = Field(default=None, max_length=100)


class ArchiveDuplicate(BaseModel):
    """Reference to a duplicate archive."""

    id: int
    print_name: str | None
    created_at: datetime | None
    match_type: str  # "exact" (hash match) or "similar" (name match)


class ArchiveResponse(BaseModel):
    id: int
    printer_id: int | None = Field(
        ...,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )
    project_id: int | None = None
    project_name: str | None = None  # Included for convenience
    filename: str
    file_path: str
    file_size: int
    content_hash: str | None
    thumbnail_path: str | None
    layer_timelapse_path: str | None = None
    timelapse_path: str | None = Field(
        ...,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )
    source_3mf_path: str | None = None  # Original project 3MF from slicer
    f3d_path: str | None = None  # Fusion 360 design file

    # Duplicate detection
    duplicates: list[ArchiveDuplicate] | None = None
    duplicate_count: int = 0  # Quick count for list views
    duplicate_sequence: int = 0  # 0 = original, 1+ = nth duplicate
    original_archive_id: int | None = None  # ID of the first/original archive

    # Object count (computed from extra_data.printable_objects)
    object_count: int | None = None

    print_name: str | None
    plate_id: int | None = Field(
        None,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )
    print_time_seconds: int | None  # Estimated time from slicer
    actual_time_seconds: int | None = Field(
        None,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )
    # Percentage: 100 = perfect, >100 = faster than estimated
    time_accuracy: float | None = Field(
        None,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )
    time_estimate_seconds: int | None = None
    filament_used_grams: float | None
    filament_type: str | None
    filament_color: str | None
    layer_height: float | None
    total_layers: int | None = None
    nozzle_diameter: float | None
    bed_temperature: int | None
    bed_type: str | None = None  # e.g. "Cool Plate", "Textured PEI Plate" (from 3MF curr_bed_type)
    nozzle_temperature: int | None

    sliced_for_model: str | None = None  # Printer model this file was sliced for
    # The file's own G-code clears the build plate, so the printer does not wait
    # for a confirmation after it (#630).
    clears_plate: bool = False

    status: str = Field(
        ...,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )
    started_at: datetime | None = Field(
        ...,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )
    completed_at: datetime | None = Field(
        ...,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )

    extra_data: dict | None

    makerworld_url: str | None
    designer: str | None
    # User-defined link (Printables, Thingiverse, etc.)
    external_url: str | None = None

    is_favorite: bool
    tags: str | None
    notes: str | None
    cost: float | None
    photos: list | None = Field(
        ...,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )
    failure_reason: str | None = Field(
        ...,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )
    quantity: int = 1  # Number of items printed

    confirm_requested: bool = False
    user_verdict: str | None = Field(
        None,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )
    good_quantity: int | None = None
    reject_quantity: int | None = None
    user_verdict_source: str | None = Field(
        None,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )
    user_verdict_at: datetime | None = Field(
        None,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )
    outcome_run_id: int | None = None
    latest_run_id: int | None = Field(None, description="Latest print run visible to the caller")
    run_id: int | None = Field(None, description="Selected print run when run_id is requested")
    timelapse_count: int = 0
    outcome_expected_parts: int | None = None
    outcome_batch_id: int | None = None

    # Energy tracking
    energy_kwh: float | None = Field(
        None,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )
    energy_cost: float | None = Field(
        None,
        description="Select a run with ?run_id= or use the archive run history.",
        json_schema_extra={"deprecated": True},
    )

    created_at: datetime | None

    # User tracking (Issue #206)
    created_by_id: int | None = None
    created_by_username: str | None = None

    # Per-archive run aggregates (#1378). Computed from PrintLogEntry — one
    # row per actual print event — so reprints contribute to these counters
    # without overwriting the source archive's first-run data.
    run_count: int = 0
    last_run_at: datetime | None = None
    total_filament_actual_grams: float | None = None
    successful_run_count: int = 0
    failed_run_count: int = 0

    @model_validator(mode="after")
    def compute_object_count(self) -> "ArchiveResponse":
        """Compute object_count from extra_data.printable_objects if not set."""
        if self.object_count is None and self.extra_data:
            printable_objects = self.extra_data.get("printable_objects")
            if printable_objects and isinstance(printable_objects, dict):
                self.object_count = len(printable_objects)
        return self

    class Config:
        from_attributes = True


class ArchiveSlim(BaseModel):
    """Lightweight archive response for stats/dashboard widgets."""

    printer_id: int | None
    print_name: str | None
    print_time_seconds: int | None
    actual_time_seconds: int | None = None
    filament_used_grams: float | None
    filament_type: str | None
    filament_color: str | None
    status: str
    started_at: datetime | None
    completed_at: datetime | None
    cost: float | None
    energy_kwh: float | None = None
    energy_cost: float | None = None
    quantity: int = 1
    created_at: datetime | None

    class Config:
        from_attributes = True


class ArchiveStats(BaseModel):
    confirmed_good_quantity: int = 0
    confirmed_reject_quantity: int = 0
    unconfirmed_prints: int = 0
    yield_percent: float | None = None

    total_prints: int
    successful_prints: int
    failed_prints: int
    # User/system-stopped prints (PrintLogEntry.status in stopped/cancelled/
    # skipped). Defaulted so older clients that don't send this field still
    # validate against historical fixtures.
    cancelled_prints: int = 0
    total_print_time_hours: float
    total_filament_grams: float
    total_cost: float
    prints_by_filament_type: dict
    prints_by_printer: dict
    # Time accuracy stats
    # Average across all prints with data
    average_time_accuracy: float | None = None
    time_accuracy_by_printer: dict | None = None  # Per-printer accuracy
    # Energy stats
    total_energy_kwh: float = 0.0
    total_energy_cost: float = 0.0
    energy_source: str | None = None
    # Set when the date-range query in "total consumption" mode is running on
    # incomplete snapshot history — e.g. right after a fresh upgrade before the
    # hourly snapshot loop has built up a baseline. Frontend shows a tooltip.
    energy_data_warming_up: bool = False


class ArchiveEnergyHistoryPoint(BaseModel):
    """Aggregated energy consumption bucket from smart-plug history."""

    bucket_start: datetime
    energy_kwh: float
    energy_cost: float
    source: str = "smart_plug_snapshots"
    sample_count: int = 0


class ProjectPageImage(BaseModel):
    """Image embedded in 3MF project page."""

    name: str
    path: str  # Path within 3MF
    url: str  # API URL to fetch image


class ProjectPageResponse(BaseModel):
    """Project page data extracted from 3MF file."""

    # Model info
    title: str | None = None
    description: str | None = None  # HTML content
    designer: str | None = None
    designer_user_id: str | None = None
    license: str | None = None
    copyright: str | None = None
    creation_date: str | None = None
    modification_date: str | None = None
    origin: str | None = None  # "original" or "remix"

    # Profile info
    profile_title: str | None = None
    profile_description: str | None = None
    profile_cover: str | None = None
    profile_user_id: str | None = None
    profile_user_name: str | None = None

    # MakerWorld info
    design_model_id: str | None = None
    design_profile_id: str | None = None
    design_region: str | None = None

    # Images
    model_pictures: list[ProjectPageImage] = []
    profile_pictures: list[ProjectPageImage] = []
    thumbnails: list[ProjectPageImage] = []


class ProjectPageUpdate(BaseModel):
    """Update project page data in 3MF file."""

    title: str | None = None
    description: str | None = None
    designer: str | None = None
    license: str | None = None
    copyright: str | None = None
    profile_title: str | None = None
    profile_description: str | None = None
