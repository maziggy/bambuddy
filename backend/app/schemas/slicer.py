"""Pydantic schemas for slice requests."""

import re
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from backend.app.utils.archive_budget import MAX_FILAMENT_SLOTS

NozzleTemperature = Annotated[int, Field(strict=True, ge=165, le=360)]
FilamentFlowRatio = Annotated[float, Field(strict=True, gt=0, le=2, allow_inf_nan=False)]
_MAX_FILAMENT_OVERRIDE_SLOTS = 16

_HEX_COLOUR = re.compile(r"#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?")


# The slicers' curr_bed_type keys. Default Plate is a per-plate inheritance
# marker rather than a global override.
BED_TYPES = frozenset(
    {
        "Cool Plate",
        "Engineering Plate",
        "High Temp Plate",
        "Textured PEI Plate",
        "Supertack Plate",
        "Textured Cool Plate",
    }
)
ORCA_ONLY_BED_TYPES = frozenset({"Textured Cool Plate"})
_BED_TYPE_ALIASES = {
    "Cool Plate (SuperTack)": "Supertack Plate",
    "Smooth PEI Plate": "High Temp Plate",
}


def canonical_bed_type(value: str | None) -> str | None:
    """Map names sent by older clients to the slicer's identifiers."""
    if not value:
        return None
    return _BED_TYPE_ALIASES.get(value, value)


def checked_bed_type(value: str | None) -> str | None:
    value = canonical_bed_type(value)
    if value is not None and value not in BED_TYPES:
        raise ValueError(f"Unknown bed_type {value!r}. Choose one of: {', '.join(sorted(BED_TYPES))}")
    return value


class PresetRef(BaseModel):
    """A source-aware reference to a printer / process / filament preset.

    The SliceModal pulls dropdown options from four tiers (orca_cloud /
    cloud / local / standard). At submit time the client sends one of these
    per slot so the backend knows where to fetch the preset content from at
    slice time. ``cloud`` is Bambu Cloud (kept as the bare name for backward
    compatibility with existing requests); ``orca_cloud`` is Orca Cloud.
    """

    source: Literal["orca_cloud", "cloud", "local", "standard"]
    id: str = Field(
        ...,
        description=(
            "Orca Cloud profile id, Bambu Cloud setting_id, local DB row id (stringified), or standard preset name."
        ),
    )


MixShare = Annotated[int, Field(strict=True, ge=0, le=10_000)]


class MixedRecipeEdit(BaseModel):
    """Edit a project's existing virtual slot. Shares are in hundredths of a percent."""

    slot_id: int = Field(strict=True, ge=1, le=MAX_FILAMENT_SLOTS)
    ratios: list[MixShare] | None = Field(default=None, min_length=2, max_length=MAX_FILAMENT_SLOTS)
    gradient_range: tuple[MixShare, MixShare] | None = None

    @model_validator(mode="after")
    def validate_mix(self) -> "MixedRecipeEdit":
        if (self.ratios is None) == (self.gradient_range is None):
            raise ValueError("Provide either mixing shares or gradient endpoints")
        if self.ratios is not None and (0 in self.ratios or sum(self.ratios) != 10_000):
            raise ValueError("Mixing shares must be positive and total 100 percent")
        return self


class SliceRequest(BaseModel):
    """Body for `POST /library/files/{file_id}/slice`.

    Two preset shapes are accepted per slot for backwards-compatibility:

    - **Legacy** — bare integer ``*_preset_id`` fields point into the
      ``local_presets`` table. Existing clients (and stale browser tabs after
      a PrintOps upgrade) keep working unchanged.
    - **Source-aware** — ``*_preset`` carries an explicit
      ``{source, id}``. Required for cloud / standard tiers; also accepted
      (and equivalent) for local presets when the client is on the new modal.

    Exactly one of each pair must be set; the validator normalises legacy
    integer ids into a ``PresetRef(source='local', id=str(id))`` so the
    downstream resolver only deals with one shape.
    """

    # Legacy fields — kept optional so older clients continue to work.
    printer_preset_id: int | None = Field(
        default=None,
        description="DEPRECATED: prefer printer_preset. LocalPreset id with preset_type='printer'.",
    )
    process_preset_id: int | None = Field(
        default=None,
        description="DEPRECATED: prefer process_preset. LocalPreset id with preset_type='process'.",
    )
    filament_preset_id: int | None = Field(
        default=None,
        description="DEPRECATED: prefer filament_preset. LocalPreset id with preset_type='filament'.",
    )

    # Source-aware fields — set by the new SliceModal.
    printer_preset: PresetRef | None = None
    process_preset: PresetRef | None = None
    filament_preset: PresetRef | None = None

    # Multi-color: one PresetRef per AMS slot the source plate uses. Order is
    # significant — the slicer matches index-by-index against the plate's
    # filament slots. Always preferred over the legacy singular field; the
    # validator promotes a singular field into ``[singular]`` when the list
    # is empty so older clients keep working.
    filament_presets: list[PresetRef] = Field(default_factory=list)
    filament_colours: list[str] = Field(
        default_factory=list,
        description=(
            "Per-slot '#RRGGBB' or '#RRGGBBAA' colours aligned with filament_presets. "
            "Empty entries use the preset default or source-project colour."
        ),
    )

    add_support_interface_filament: bool = Field(
        default=False,
        description="Add slot 2 as the support interface of a supported single-plate, one-filament 3MF.",
    )
    mixed_recipe_edits: list[MixedRecipeEdit] | None = Field(
        default=None,
        max_length=MAX_FILAMENT_SLOTS,
        description="Use and verify the source's embedded mixing recipes. An empty list keeps the original recipes.",
    )

    nozzle_temperatures: list[NozzleTemperature | None] = Field(
        default_factory=list,
        max_length=_MAX_FILAMENT_OVERRIDE_SLOTS,
        description=(
            "Per-slot nozzle temperatures for normal layers, aligned with filament_presets. "
            "Whole degrees Celsius, 165 to 360; null inherits the selected profile."
        ),
    )

    initial_layer_nozzle_temperatures: list[NozzleTemperature | None] = Field(
        default_factory=list,
        max_length=_MAX_FILAMENT_OVERRIDE_SLOTS,
        description=(
            "Per-slot nozzle temperatures for the first layer, aligned with filament_presets. "
            "Whole degrees Celsius, 165 to 360; null inherits the selected profile."
        ),
    )
    filament_flow_ratios: list[FilamentFlowRatio | None] = Field(
        default_factory=list,
        max_length=_MAX_FILAMENT_OVERRIDE_SLOTS,
        description=(
            "Per-slot filament flow ratios aligned with filament_presets. "
            "A multiplier above 0 and at most 2; null inherits the selected profile."
        ),
    )

    plate: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Plate number to slice. ``None`` defaults to plate 1 on the sidecar "
            "(matches the pre-multi-plate behaviour). ``0`` is the sidecar's "
            "'all plates' sentinel — produces a single multi-plate 3MF whose "
            "``Metadata/plate_N.gcode`` entries cover every plate in the "
            "source. ``>= 1`` slices that one plate."
        ),
    )
    export_3mf: bool = Field(
        default=False,
        description="If true, request a 3MF response with embedded G-code instead of raw G-code.",
    )
    use_embedded_settings: bool = Field(
        default=False,
        description=(
            "3MF only. Slice using the file's embedded project_settings.config "
            "instead of the picked printer/process/filament profile triplet."
        ),
    )
    bed_type: str | None = Field(
        default=None,
        max_length=64,
        description=(
            "Override curr_bed_type with Cool Plate, Engineering Plate, High Temp Plate (Smooth PEI), "
            "Textured PEI Plate, Supertack Plate, or OrcaSlicer's Textured Cool Plate. "
            "None inherits the process preset's setting."
        ),
    )
    auto_orient: bool = Field(
        default=False,
        description=(
            "Let the slicer pick each object's orientation before slicing "
            "(BambuStudio / OrcaSlicer ``--orient 1``, the GUI's 'Auto orient'). "
            "Off by default: it rotates geometry, so a model the designer laid "
            "flat on purpose would silently change. Applies on the embedded-"
            "settings path too — it is a CLI action, not a profile value (#2548)."
        ),
    )
    auto_arrange: bool = Field(
        default=False,
        description=(
            "Let the slicer lay the objects out on the plate before slicing "
            "(``--arrange 1``, the GUI's 'Auto arrange'). Off by default: it "
            "repositions objects, discarding a deliberate layout. Forced on "
            "regardless for cross-nozzle-class re-slices, where the source's "
            "coordinates land in the target's dead zone (#1493). Applies on the "
            "embedded-settings path too (#2548)."
        ),
    )

    @property
    def has_filament_overrides(self) -> bool:
        return (
            self.add_support_interface_filament
            or any(self.nozzle_temperatures)
            or any(self.initial_layer_nozzle_temperatures)
            or any(self.filament_flow_ratios)
        )

    @field_validator("bed_type")
    @classmethod
    def validate_bed_type(cls, value: str | None) -> str | None:
        return checked_bed_type(value)

    @model_validator(mode="after")
    def normalise_preset_refs(self) -> "SliceRequest":
        """Each slot must end up with a `PresetRef` set. Legacy integer ids
        become `(source='local', id=str(int))` so the route handler only
        deals with the canonical shape. For filament: a non-empty
        ``filament_presets`` list satisfies the requirement on its own; an
        empty list falls back to the singular fields, which then promote
        into a one-element list.
        """
        overrides = (
            ("nozzle_temperatures", self.nozzle_temperatures),
            ("initial_layer_nozzle_temperatures", self.initial_layer_nozzle_temperatures),
            ("filament_flow_ratios", self.filament_flow_ratios),
        )
        if self.mixed_recipe_edits is not None:
            if not self.use_embedded_settings or self.add_support_interface_filament:
                raise ValueError("Mixing recipes require the original embedded project profiles")
            if len({edit.slot_id for edit in self.mixed_recipe_edits}) != len(self.mixed_recipe_edits):
                raise ValueError("Provide at most one edit for each mixing recipe")
        if self.add_support_interface_filament and (
            self.use_embedded_settings or self.plate not in (None, 1) or len(self.filament_presets) != 2
        ):
            raise ValueError("An added support interface requires two picked filaments on a single build plate")
        if self.use_embedded_settings:
            for field, values in overrides:
                if any(values):
                    raise ValueError(f"{field} require picked profiles, not embedded settings")
        for slot, ref_attr, legacy_attr in (
            ("printer", "printer_preset", "printer_preset_id"),
            ("process", "process_preset", "process_preset_id"),
        ):
            ref = getattr(self, ref_attr)
            legacy_id = getattr(self, legacy_attr)
            if ref is None and legacy_id is None:
                if self.use_embedded_settings:
                    continue
                raise ValueError(
                    f"{slot} preset is required: provide '{ref_attr}' (preferred) or legacy '{legacy_attr}'"
                )
            if ref is None:
                setattr(self, ref_attr, PresetRef(source="local", id=str(legacy_id)))

        # Filament accepts THREE shapes, in priority order:
        #   1. filament_presets    — multi-color array (new clients)
        #   2. filament_preset     — source-aware singular (single-color new clients)
        #   3. filament_preset_id  — legacy bare integer (old clients)
        # The first non-empty shape wins; missing all three raises.
        if not self.filament_presets:
            if self.filament_preset is not None:
                self.filament_presets = [self.filament_preset]
            elif self.filament_preset_id is not None:
                fallback = PresetRef(source="local", id=str(self.filament_preset_id))
                self.filament_preset = fallback
                self.filament_presets = [fallback]
            elif self.use_embedded_settings:
                return self
            else:
                raise ValueError(
                    "filament preset is required: provide 'filament_presets' (preferred), "
                    "'filament_preset', or legacy 'filament_preset_id'"
                )
        elif self.filament_preset is None:
            # Multi-color caller: backfill the singular from the first slot
            # so callers that still read the legacy field see a stable value.
            self.filament_preset = self.filament_presets[0]

        for field, values in overrides:
            if len(values) > len(self.filament_presets):
                raise ValueError(f"{field} must align with filament_presets")
        normalised_colours: list[str] = []
        for index, colour in enumerate(self.filament_colours):
            value = (colour or "").strip()
            if not value:
                normalised_colours.append("")
                continue
            if not _HEX_COLOUR.fullmatch(value):
                raise ValueError(f"filament_colours[{index}] must be '#RRGGBB' or '#RRGGBBAA', got {colour!r}")
            normalised_colours.append(value.upper())
        self.filament_colours = normalised_colours
        return self


class SliceResponse(BaseModel):
    """Response from `POST /library/files/{file_id}/slice`. The result lands
    in the user's library as a new ``LibraryFile`` (in the same folder as
    the source)."""

    library_file_id: int
    name: str
    print_time_seconds: int
    filament_used_g: float
    filament_used_mm: float
    used_embedded_settings: bool = False


class SliceArchiveResponse(BaseModel):
    """Response from `POST /archives/{archive_id}/slice`. The result lands
    in the user's archives as a new ``PrintArchive`` row, inheriting
    printer / project metadata from the source archive."""

    archive_id: int
    name: str
    print_time_seconds: int
    filament_used_g: float
    filament_used_mm: float
    used_embedded_settings: bool = False
