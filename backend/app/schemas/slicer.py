"""Pydantic schemas for slice requests."""

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

# `#RRGGBB` or `#RRGGBBAA`. Bambu Studio writes the 6-digit form into
# `filament_colour` but accepts and round-trips the 8-digit one, and the AMS
# reports colours with an alpha byte, so both have to pass.
_HEX_COLOUR = re.compile(r"#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")

# The most filaments a slice takes, as the Slice dialog's "Add filament" allows
# (#3826). Every requested slot's preset is resolved before the unused ones are
# trimmed, so a longer list would only cost lookups.
MAX_FILAMENT_SLOTS = 16

# The ``curr_bed_type`` values the slicers know: ``s_keys_map_BedType`` in
# BambuStudio's and OrcaSlicer's PrintConfig.cpp (Textured Cool Plate is Orca
# only). The slicer CLI does not refuse any other name: it slices as Cool Plate
# and then fails on filaments the Cool Plate does not take (#3359). "Default
# Plate" is left out: it only means "the global plate" on a plate, and as the
# global plate the CLI has no bed temperature to read for it.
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

# Plates only OrcaSlicer has; Bambu Studio slices them as Cool Plate.
ORCA_ONLY_BED_TYPES = frozenset({"Textured Cool Plate"})

# Names the Slice modal sent before #3359. Saved pipelines may still hold them.
# Smooth PEI is not a plate of its own: the slicers call it High Temp Plate.
_OLD_BED_TYPE_NAMES = {
    "Cool Plate (SuperTack)": "Supertack Plate",
    "Smooth PEI Plate": "High Temp Plate",
}


def canonical_bed_type(bed_type: str | None) -> str | None:
    """The slicer's name for a bed type; empty means no override."""
    if not bed_type:
        return bed_type
    return _OLD_BED_TYPE_NAMES.get(bed_type, bed_type)


def checked_bed_type(bed_type: str | None) -> str | None:
    """``canonical_bed_type`` for request bodies: a name no slicer knows is
    refused instead of being sliced as Cool Plate."""
    bed_type = canonical_bed_type(bed_type)
    if bed_type and bed_type not in BED_TYPES:
        raise ValueError(f"unknown bed_type {bed_type!r}, expected one of: {', '.join(sorted(BED_TYPES))}")
    return bed_type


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


class MixedEdit(BaseModel):
    """One mixed filament the user tuned in the Slice dialog (#3919).

    Applies to that slice only: written into the copy of the 3MF sent to the
    slicer, never into the library file or archive. A plain mix changes its
    ``ratios`` (one share per component, as Bambu Studio's
    ``filament_mixed_sublayer_ratios``), a gradient mix its ``gradient_range``
    (the first component's share at the bottom and at the top). ``color`` is the
    mix's new display color, written to ``filament_colour``.
    """

    slot_id: int = Field(ge=1)
    ratios: list[float] | None = None
    gradient_range: tuple[float, float] | None = None
    color: str

    @field_validator("color")
    @classmethod
    def _hex_color(cls, value: str) -> str:
        if not _HEX_COLOUR.fullmatch(value):
            raise ValueError("color must be #RRGGBB or #RRGGBBAA")
        return value

    @model_validator(mode="after")
    def _one_change(self) -> "MixedEdit":
        if (self.ratios is None) == (self.gradient_range is None):
            raise ValueError("a mixed edit sets either ratios or gradient_range")
        return self


class ObjectRotation(BaseModel):
    """Additional rotation for one build-plate object instance.

    ``instance_index`` is the zero-based position of the instance in the
    3MF's ``3D/3dmodel.model`` ``<build>`` list. That distinguishes copies
    which share an ``objectid`` and its mesh. STL has exactly one instance,
    at index 0. Printer XYZ angles are in degrees and follow the same X, Y,
    then Z order as the Slice dialog's numeric controls and rotation handles.
    """

    instance_index: int = Field(ge=0)
    x: float = Field(default=0, allow_inf_nan=False)
    y: float = Field(default=0, allow_inf_nan=False)
    z: float = Field(default=0, allow_inf_nan=False)
    # Optional additive translations in millimetres, relative to the source
    # instance's current centre. Z is deliberately not movable: print objects
    # keep their existing relationship to the bed and its minimum-Z repair.
    translate_x_mm: float = Field(default=0, allow_inf_nan=False)
    translate_y_mm: float = Field(default=0, allow_inf_nan=False)


class SliceRequest(BaseModel):
    """Body for `POST /library/files/{file_id}/slice`.

    Two preset shapes are accepted per slot for backwards-compatibility:

    - **Legacy** — bare integer ``*_preset_id`` fields point into the
      ``local_presets`` table. Existing clients (and stale browser tabs after
      a Bambuddy upgrade) keep working unchanged.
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
    filament_presets: list[PresetRef] = Field(default_factory=list, max_length=MAX_FILAMENT_SLOTS)

    # Per-slot filament colour, plate-slot-ordered like ``filament_presets``.
    # Neither Bambu Studio nor OrcaSlicer store a colour on a *filament preset*
    # — it is a per-project property their GUIs set from the plate — so the CLI
    # falls back to its compiled-in default (#00AE42, Bambu green) for every
    # slice unless something supplies one. That default is what #2977 saw: a
    # green plate thumbnail, `filament_colour = #00AE42` in the output, and a
    # "Color mismatch" against the AMS slot the print was mapped to.
    #
    # `default_filament_colour` is NOT a substitute. Measured against a
    # 02.08.02.61 sidecar: sending it alone leaves `filament_colour` at
    # #00AE42, because the CLI never reads it — it is consumed by the GUI when
    # initialising a project. The colour has to be written to `filament_colour`
    # itself, which is what this field ends up doing.
    filament_colours: list[str] = Field(
        default_factory=list,
        description=(
            "Per-slot filament colour as ``#RRGGBB`` / ``#RRGGBBAA``, in the same "
            "plate-slot order as ``filament_presets``. Written onto each resolved "
            "filament profile as ``filament_colour`` so the sliced file records the "
            "colour actually being printed instead of the slicer's built-in default "
            "(#2977). A shorter list than ``filament_presets`` leaves the remaining "
            "slots to the fallback chain; an empty string in any position does the "
            "same for that one slot. An omitted list (older clients) falls back to "
            "the preset's own ``default_filament_colour``, then to the colour the "
            "source file's plate was designed with."
        ),
    )

    # Every Bambu dual-nozzle printer has two slicer extruders; a nozzle rack
    # (H2C) switches hotends on those two. The sidecar takes any positive id
    # and hands it to the CLI, so one past 2 is refused here. 0 is not sent
    # to the slicer: it leaves that filament's side to Bambuddy (#3814).
    filament_map: list[Annotated[int, Field(ge=0, le=2)]] | None = Field(
        default=None,
        description=(
            "Dual-nozzle printers only. The 1-based slicer extruder each filament "
            "prints from, in the same plate-slot order as ``filament_presets`` "
            "(for example ``[1, 2]``): 1 (left) or 2 (right), or 0 to let Bambuddy "
            "pick that filament's side. Sent to the slicer as ``--filament-map`` "
            "in Manual mode, which is the only place the CLI reads it from. "
            "``None``, or all 0, lets Bambuddy work one out from the spools loaded "
            "on the target printer, and leaves the slicer's default grouping when it "
            "cannot. Bambuddy then moves a filament whose side has a nozzle of "
            "another size than the printer profile's to the side that has it, "
            "read from the target printer, else the first connected printer of the "
            "model. A side given as 1 or 2 is used as given."
        ),
    )

    # Sliced with profiles, the CLI cuts every extruder for a Standard nozzle
    # unless told otherwise, and a printer with a High Flow nozzle then warns
    # that the file does not match it (#3136).
    nozzle_volume_type: list[Literal["Standard", "High Flow", "E3D High Flow"]] | None = Field(
        default=None,
        min_length=1,
        max_length=2,
        description=(
            "The nozzle flow to slice for, one per slicer extruder in extruder "
            "order: ``Standard``, ``High Flow`` or ``E3D High Flow`` (for example "
            '``["High Flow"]``, or ``["High Flow", "Standard"]`` on a dual-nozzle '
            "printer). "
            "``None`` takes it from the first connected printer of the profile's "
            "model, by name, that reports its nozzles' flow at the profile's "
            "nozzle size on the extruders the slice prints from (the target "
            "printer when the caller names one), and "
            "slices for Standard when none does. Not used when slicing with the "
            "file's own settings, which keep the file's flow."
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
    one_file_per_plate: bool = Field(
        default=False,
        description=(
            "Only with ``plate=0`` on a 3MF that has several plates: slice each plate "
            'on its own and save it as its own file ("<name> - plate N") instead of '
            "one multi-plate 3MF (#2818). Ignored for any other plate and for a "
            "source with a single plate."
        ),
    )
    export_3mf: bool = Field(
        default=False,
        description="If true, request a 3MF response with embedded G-code instead of raw G-code.",
    )
    design_overrides: list[str] | None = Field(
        default=None,
        description=(
            "3MF only. Process setting keys from the source file's "
            "``different_settings_to_system`` to carry onto the picked process "
            "preset (#2622) — the designer's own wall count, infill, first-layer "
            "height and so on, which ``--load-settings`` would otherwise discard. "
            "Only keys the source actually lists as changed are applied; anything "
            "else is ignored. An empty list is not the same answer as ``None``: "
            "it says the caller was shown the file's settings and chose none of "
            "them, which also holds back the support carry-over (#1881) for the "
            "support keys the file offered, while ``None`` — a caller that "
            "predates the per-key choice — leaves that carry-over unconditional."
        ),
    )
    process_overrides: dict[str, Any] | None = Field(
        default=None,
        description=(
            "The user's own process-setting edits from the slice modal's settings "
            "panel, as a sparse ``{option_key: value}`` map (layer height, wall "
            "count, supports, speeds — OrcaSlicer's process parameter set). Written "
            "into the process JSON *after* the source's support settings and the "
            "designer's carried tweaks, so an explicit choice here wins over both. "
            "Values are normalised to the string forms a process preset stores; "
            "keys that aren't valid config keys are dropped rather than failing "
            "the slice. ``None``/empty leaves the picked preset untouched."
        ),
    )
    design_filament_setting_keys: list[list[str] | None] | None = Field(
        default=None,
        max_length=MAX_FILAMENT_SLOTS,
        description=(
            "3MF only. The filament side of ``design_overrides`` (#3878): per "
            "filament slot, in the same plate-slot order as ``filament_presets``, "
            "the filament settings to carry from the source file's own filament "
            'in that slot, for example ``[[], ["nozzle_temperature", '
            '"filament_flow_ratio"]]``. Only keys are sent; the values are read '
            "from the file, and only the settings ``filament_setting_overrides`` "
            "takes that the file lists as changed for that slot "
            "(``different_settings_to_system``) are applied, as the plates "
            "endpoints offer them in ``design_filament_setting_overrides``. A key "
            "the file did not change, and a slot the file does not have (one "
            "added in the Slice dialog), carries nothing; one the file changed to "
            "``nil`` or a value out of range is skipped with a warning. A dual-nozzle "
            "file's value per nozzle variant goes to the same variant of the picked "
            "profile where the profile names its variants (a local or cloud preset "
            "that carries ``filament_extruder_variant``), else its first value to "
            "all; a bundled preset is sent by name without its variants, so it gets "
            "the first value. Applied after the preset; ``filament_setting_overrides`` "
            "wins over it."
        ),
    )
    filament_setting_overrides: list[dict[str, Any] | None] | None = Field(
        default=None,
        max_length=MAX_FILAMENT_SLOTS,
        description=(
            "The user's own filament settings for this slice (#3878), one sparse "
            "``{setting: value}`` map per filament slot in the same plate-slot "
            "order as ``filament_presets``. The settings are ``nozzle_temperature``, "
            "``nozzle_temperature_initial_layer`` (whole °C, 165-360, the slicer's "
            "own limits), ``filament_flow_ratio`` (more than 0, at most 2), "
            "``filament_retraction_length`` (mm, 0-20, 0 switches retraction off) "
            "and ``filament_max_volumetric_speed`` (mm³/s, more than 0, at most 200), "
            'for example ``[{}, {"nozzle_temperature": 260, "filament_flow_ratio": 0.58}]``. '
            "Written into that slot's filament profile after the preset and after "
            "the values carried by ``design_filament_setting_keys``, so a value here "
            "wins over both. As with ``process_overrides``, an unknown setting, a "
            "value that is not a number in its range, and a map past the last "
            "filament are dropped rather than failing the slice. A shorter list, an "
            "empty map or ``null`` leaves those slots to their preset; ``None`` "
            "leaves every slot to it. Not used when slicing with the file's own "
            "settings, which load no filament profiles."
        ),
    )
    mixed_edits: list[MixedEdit] = Field(
        default_factory=list,
        description=(
            "Mixed filaments tuned in the Slice dialog (#3919): each changes one mix's "
            "ratios or gradient range, and its display color, in the copy of the 3MF "
            "sent to the slicer. Never saved to the source file."
        ),
    )

    use_embedded_settings: bool = Field(
        default=False,
        description=(
            "3MF only. Slice using the file's embedded "
            "``Metadata/project_settings.config`` (the designer's own tweaks — wall "
            "count, infill, etc.) instead of the picked printer/process/filament "
            "triplet. This is the 'slice as designed' path: no ``--load-settings`` "
            "override, so a MakerWorld author's settings survive. Ignored for STL / "
            "plain-model 3MF (no embedded profile to honour). The preset refs are "
            "still required by the validator but go unused on this path. Only makes "
            "sense when the picked printer matches the design's target model — the "
            "UI gates the toggle on that; there is no cross-printer re-targeting here "
            "(that is exactly what the profile path is for)."
        ),
    )
    bed_type: str | None = Field(
        default=None,
        max_length=64,
        description=(
            "Override the process preset's curr_bed_type for this slice. One of "
            "the BambuStudio / OrcaSlicer values: 'Cool Plate', 'Engineering Plate', "
            "'High Temp Plate' (Smooth PEI), 'Textured PEI Plate', 'Supertack "
            "Plate', 'Textured Cool Plate' (OrcaSlicer only). "
            "Any other name is refused (#3359). None ⇒ inherit from the process "
            "preset unchanged (#1337)."
        ),
    )
    object_rotations: list[ObjectRotation] = Field(
        default_factory=list,
        max_length=1000,
        description=(
            "Additional printer XYZ rotations, in degrees, and X/Y translations, "
            "in millimetres, for individual build-plate object instances. "
            "Applied to a copy of the model before either slicer runs, including "
            "embedded-settings and fallback paths. ``instance_index`` identifies "
            "a 3MF build item, not its shared mesh object id. With auto_orient, "
            "the slicer's automatic orientation takes precedence over the Euler "
            "angles; user translations still apply. With auto_arrange, automatic "
            "placement takes precedence over translations. Empty values leave the "
            "source geometry untouched."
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

    copies: int = Field(
        default=1,
        ge=1,
        le=100,
        description=(
            "3MF only. How many copies of the plate to print on one bed (#3865). "
            "Above 1, Bambuddy repeats every object on the plate that many times "
            "(painting, modifiers and per-object settings kept) and slices with "
            "auto-arrange on, whatever ``auto_arrange`` says: the slicer lays the "
            "copies out, and the slice fails when they do not fit on the bed. "
            "Needs one plate, so not ``plate=0``. ``object_rotations`` name the "
            "source's own instances and apply to every copy; their moves are "
            "ignored. An STL, or more than 400 objects with the copies, fails the "
            "slice job."
        ),
    )

    @field_validator("bed_type")
    @classmethod
    def check_bed_type(cls, value: str | None) -> str | None:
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
        for slot, ref_attr, legacy_attr in (
            ("printer", "printer_preset", "printer_preset_id"),
            ("process", "process_preset", "process_preset_id"),
        ):
            ref = getattr(self, ref_attr)
            legacy_id = getattr(self, legacy_attr)
            if ref is None and legacy_id is None:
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
            else:
                raise ValueError(
                    "filament preset is required: provide 'filament_presets' (preferred), "
                    "'filament_preset', or legacy 'filament_preset_id'"
                )
        elif self.filament_preset is None:
            # Multi-color caller: backfill the singular from the first slot
            # so callers that still read the legacy field see a stable value.
            self.filament_preset = self.filament_presets[0]

        # Colours are pasted straight into a profile the slicer parses, so a
        # malformed one is rejected here rather than passed through. Empty
        # strings survive: they are how a caller says "no colour for this
        # slot" without having to shorten the list and shift every slot after
        # it. Normalised to upper-case so a slice never differs from another
        # only by the case of a hex digit.
        normalised: list[str] = []
        for i, colour in enumerate(self.filament_colours):
            value = (colour or "").strip()
            if not value:
                normalised.append("")
                continue
            if not _HEX_COLOUR.fullmatch(value):
                raise ValueError(f"filament_colours[{i}] must be '#RRGGBB' or '#RRGGBBAA', got {colour!r}")
            normalised.append("#" + value[1:].upper())
        self.filament_colours = normalised

        if self.copies > 1 and self.plate == 0:
            raise ValueError("copies need one plate: pick a plate instead of slicing all of them")

        # The slicer pairs the map with the loaded filaments index by index,
        # so a map of another length cannot mean what the caller intended.
        if self.filament_map is not None and len(self.filament_map) != len(self.filament_presets):
            raise ValueError(
                f"filament_map has {len(self.filament_map)} entries but there are "
                f"{len(self.filament_presets)} filament presets"
            )

        instance_indexes = [rotation.instance_index for rotation in self.object_rotations]
        if len(set(instance_indexes)) != len(instance_indexes):
            raise ValueError("object_rotations must contain at most one entry per object instance")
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
    # Set when the source lives in an external folder that could not receive
    # the result (read-only, unreachable, not writable), so the file went to
    # managed storage instead. Names which of those it was. ``None`` on every
    # normal slice. Reported rather than silently absorbed: filing the output
    # somewhere the user isn't looking, with no signal, is what made #2810
    # impossible to reproduce from the UI.
    external_write_fallback: str | None = None
    # Every file the slice made, in plate order, when it made one per plate
    # (``one_file_per_plate``); the fields above describe the first of them.
    # ``None`` for a slice that made a single file.
    library_file_ids: list[int] | None = None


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
    # As on SliceResponse: every archive the slice made, one per plate.
    archive_ids: list[int] | None = None
