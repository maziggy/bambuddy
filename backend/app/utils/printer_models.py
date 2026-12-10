"""Printer model normalization utilities.

Converts 3MF printer model names (e.g., "Bambu Lab X1 Carbon") to
normalized short names (e.g., "X1C") that match database storage.
"""

from backend.app.utils.tray_ids import AmsType

# Map from 3MF printer_model strings to normalized short names
PRINTER_MODEL_MAP = {
    "Bambu Lab X1 Carbon": "X1C",
    "Bambu Lab X1": "X1",
    "Bambu Lab X1E": "X1E",
    "Bambu Lab P1S": "P1S",
    "Bambu Lab P1P": "P1P",
    "Bambu Lab P2S": "P2S",
    "Bambu Lab A1": "A1",
    "Bambu Lab A1 Mini": "A1 Mini",
    "Bambu Lab A1 mini": "A1 Mini",
    # Bambu cloud rolled out a terse model-code rename mid-2026 (#1649);
    # 3MFs prepared with newer cloud presets may carry this short form.
    "Bambu Lab A1M": "A1 Mini",
    "Bambu Lab H2D": "H2D",
    "Bambu Lab H2D Pro": "H2D Pro",
    "Bambu Lab H2C": "H2C",
    "Bambu Lab H2S": "H2S",
    "Bambu Lab X2D": "X2D",
    "Bambu Lab A2L": "A2L",
    "Bambu Lab H3C": "H3C",
    "Bambu Lab P3C": "P3C",
}

# Map from printer_model_id (internal codes in slice_info.config) to short names
# These are the codes Bambu Studio uses internally, and the same codes the
# printers announce over SSDP (DevModel), so Printer.model can hold them too.
# A real P1P 3MF carries printer_model_id "C11" next to "Bambu Lab P1P"; the
# X1 Carbon's code is "BL-P001", not a C-code.
PRINTER_MODEL_ID_MAP = {
    # X1 series
    "BL-P001": "X1C",
    "BL-P002": "X1",
    "C13": "X1E",
    # P1 series
    "C11": "P1P",
    "C12": "P1S",
    "P1P": "P1P",
    "P1S": "P1S",
    # P2 series
    "N7": "P2S",
    "P2S": "P2S",
    # X2 series
    "N6": "X2D",
    # A2 series (A2L is single-FDM + integrated cutter/plotter — single nozzle)
    "N9": "A2L",
    # A1 series
    "A11": "A1",
    "A12": "A1 Mini",
    "N1": "A1 Mini",
    "N2S": "A1",
    "A04": "A1 Mini",
    # H2 series (Office/H series)
    "O1D": "H2D",
    "O1E": "H2D Pro",  # Some devices report O1E
    "O2D": "H2D Pro",  # Some devices report O2D
    "O1C": "H2C",
    "O1C2": "H2C",
    "O1S": "H2S",
    # H3 series ("Bambu Lab H3C.json" model_id). One extruder with nine
    # nozzles in Studio's profile, so not in DUAL_NOZZLE_MODELS or
    # NOZZLE_RACK_MODELS: the H2C's rack ids and left/right split don't fit it.
    "N10": "H3C",
    # P3 series ("Bambu Lab P3C.json" model_id N11, sn_prefix 331): Studio's
    # N11 is a copy of the H3C's N10 with a seven-dock rack (#3737).
    "N11": "P3C",
}


# Rod/rail type classification for maintenance tasks.
# Carbon rods: X1, P1 series (CoreXY with carbon fiber rods)
# Steel rods: P2S, X2D, P3C (hardened steel linear shafts)
# Linear rails: A1, H2 series (linear rail motion system)
# Values must be uppercase with spaces stripped for normalized comparison.
CARBON_ROD_MODELS = frozenset(
    [
        # Display names (uppercase, no spaces)
        "X1",
        "X1C",
        "X1E",
        "P1P",
        "P1S",
        # Internal codes (dashes stripped, as the lookup strips them)
        "BLP001",  # X1C (BL-P001)
        "BLP002",  # X1 (BL-P002)
        "C13",  # X1E
        "C11",  # P1P
        "C12",  # P1S
    ]
)

STEEL_ROD_MODELS = frozenset(
    [
        # Display names (uppercase, no spaces)
        "P2S",
        "X2D",
        "P3C",
        # Internal codes
        "N7",  # P2S
        "N6",  # X2D
        "N11",  # P3C
    ]
)

LINEAR_RAIL_MODELS = frozenset(
    [
        # Display names (uppercase, no spaces)
        "A1",
        "A1MINI",
        "A2L",
        "H2D",
        "H2DPRO",
        "H2C",
        "H2S",
        "H3C",
        # Internal codes
        "N1",  # A1 Mini
        "N2S",  # A1
        "N9",  # A2L
        "A04",  # A1 Mini (alternate)
        "A11",  # A1
        "A12",  # A1 Mini
        "O1D",  # H2D
        "O1E",  # H2D Pro
        "O2D",  # H2D Pro (alternate)
        "O1C",  # H2C
        "O1C2",  # H2C (dual nozzle variant)
        "O1S",  # H2S
        "N10",  # H3C
    ]
)


# Models sold with a single nozzle flow variant, so a Standard / High Flow
# choice on a K-profile is meaningless there. Derived from the slicer's own
# rule (len(nozzle_volume) // len(nozzle_diameter) > 1 over the bundled Bambu
# machine presets), not from nozzle count — P1P/P1S/P2S/X1/X1C/X1E/H2S are
# single-nozzle and all carry two variants. Only the A-series has one.
SINGLE_NOZZLE_FLOW_MODELS = frozenset(
    [
        # Display names (uppercase, no spaces)
        "A1",
        "A1MINI",
        "A2L",
        # Internal codes
        "N1",  # A1 Mini
        "N2S",  # A1
        "N9",  # A2L
        "A04",  # A1 Mini (alternate)
        "A11",  # A1
        "A12",  # A1 Mini
    ]
)


# Models without any external storage (MicroSD / SD card slot).
# The A1 and A1 Mini ship with internal storage only — there is no
# firmware-side "Store sent files on external storage" toggle and no
# slicer-side equivalent surfaces one. The connection diagnostic's
# external_storage check (printer_diagnostic.py) must skip on these
# models instead of reporting fail from a 0-valued home_flag bit.
NO_EXTERNAL_STORAGE_MODELS = frozenset(
    [
        # Display names (uppercase, no spaces)
        "A1",
        "A1MINI",
        # Internal codes
        "N1",  # A1 Mini
        "N2S",  # A1
        "A04",  # A1 Mini (alternate)
        "A11",  # A1
        "A12",  # A1 Mini
    ]
)


# Models that HAVE a MicroSD slot but expose NO reachable control to enable
# the "Store sent files on external storage" option. The toggle only renders
# in Bambu Studio when the printer publishes the
# `support_save_remote_print_file_to_storage` capability in its live status;
# current P1-series firmware (through 01.10.00.00) never publishes it, and
# the P1S/P1P have no on-printer screen, so `store_to_sdcard` (home_flag bit
# 11) is stuck at False with no way for the user to change it. The
# external_storage diagnostic must therefore skip (not fail) on these models
# — a hard fail would be permanently unresolvable (#2524). If a future
# firmware surfaces the capability, remove the model here and the check
# reactivates. Bambu Lab's own storage-cache wiki lists P1 Series as "Not
# Supported", corroborating this.
NO_REMOTE_STORAGE_TOGGLE_MODELS = frozenset(
    [
        # Display names (uppercase, no spaces)
        "P1S",
        "P1P",
        # A2L (#3499): neither the printer (firmware 01.01.05.00) nor Bambu
        # Studio or OrcaSlicer offers the option, per the reporter.
        "A2L",
        # Internal codes
        "C11",  # P1P
        "C12",  # P1S
        "N9",  # A2L
    ]
)


# Models with an ethernet port.
# X1, P1P, A1, A1 Mini do NOT have ethernet.
ETHERNET_MODELS = frozenset(
    [
        # Display names (uppercase, no spaces)
        "X1C",
        "X1E",
        "X2D",
        "P1S",
        "P2S",
        "H2D",
        "H2DPRO",
        "H2C",
        "H2S",
        # Internal codes (dashes stripped, as the lookup strips them)
        "BLP001",  # X1C (BL-P001)
        "C13",  # X1E
        "N6",  # X2D
        "C12",  # P1S
        "N7",  # P2S
        "O1D",  # H2D
        "O1E",  # H2D Pro
        "O2D",  # H2D Pro (alternate)
        "O1C",  # H2C
        "O1C2",  # H2C (dual nozzle variant)
        "O1S",  # H2S
    ]
)


# Dual-nozzle (dual-extruder) printers. Single source of truth for nozzle
# class — consumed by ``BambuMQTTClient.start_print``, the K-profile routes,
# and the re-slice nozzle-class guard (previously an inline model tuple
# duplicated across all three). Re-slicing a model laid out for a single-nozzle
# printer onto one of these — or vice versa — is not yet supported: the source
# 3MF's embedded single-nozzle filament/extruder layout is not a valid
# dual-nozzle project and BambuStudio's multi-extruder validator rejects it.
DUAL_NOZZLE_MODELS = frozenset(
    [
        # Display names (uppercase, no spaces)
        "H2D",
        "H2DPRO",
        "H2C",
        "X2D",
        # Internal codes
        "O1D",  # H2D
        "O1E",  # H2D Pro
        "O2D",  # H2D Pro (alternate)
        "O1C",  # H2C
        "O1C2",  # H2C (dual nozzle variant)
        "N6",  # X2D
    ]
)


# Printers with a swappable nozzle rack ("Vortek"): the H2C carries six
# hotends in a rack and mounts one of them on its right extruder at a time.
#
# Why this needs its own set rather than reusing DUAL_NOZZLE_MODELS: on every
# other dual-nozzle printer the dispatch `nozzle_mapping` values ARE the MQTT
# extruder indices (0 = right, 1 = left). On a rack model the wire wants the
# *physical* nozzle position for both carriages: the rack positions the
# firmware reports as IDs 16-21 — see `device.nozzle.info` handling in
# bambu_mqtt — and 1 for the fixed hotend, which is not its extruder index.
# Note the H2C does not follow the 0 = right convention either: extruder
# index 1 is the rack side, confirmed on hardware in #2800.
# Sending an extruder index where a physical position is expected makes the
# printer clean and level with one nozzle and then print with another, at the
# wrong Z (#2800).
NOZZLE_RACK_MODELS = frozenset(
    [
        # Display names (uppercase, no spaces)
        "H2C",
        # Internal codes
        "O1C",  # H2C
        "O1C2",  # H2C (dual nozzle variant)
    ]
)


# Models where Bambu names the enclosure fan (big_fan2 / airduct part id 3)
# "Exhaust" rather than "Chamber". Bambu Studio calls part 3 "Exhaust" unless a
# printer's file renames it, and only the X1 Carbon, X1, X1E and P1S files
# rename it to "Chamber". On the P2S it is an add-on kit rather than built-in
# hardware. The H2 series and the H3C were missing (#3521); Studio's P3C file
# (N11) names it "Exhaust" too (#3737). Must match
# MODELS_WITH_EXHAUST_LABEL in frontend PrintersPage.tsx (a test checks).
EXHAUST_FAN_LABEL_MODELS = frozenset(
    [
        # Display names, as the printer card spells them
        "P2S",
        "X2D",
        "H2D",
        "H2D Pro",
        "H2C",
        "H2S",
        "H3C",
        "P3C",
        # Internal codes
        "N7",  # P2S
        "N6",  # X2D
        "O1D",  # H2D
        "O1E",  # H2D Pro
        "O2D",  # H2D Pro
        "O1C",  # H2C
        "O1C2",  # H2C
        "O1S",  # H2S
        "N10",  # H3C
        "N11",  # P3C
    ]
)


def _model_key(model: str | None) -> str:
    return model.strip().upper().replace(" ", "").replace("-", "") if isinstance(model, str) else ""


_EXHAUST_FAN_LABEL_KEYS = frozenset(_model_key(m) for m in EXHAUST_FAN_LABEL_MODELS)


def uses_exhaust_fan_label(model: str | None) -> bool:
    """Return True if this model calls the big_fan2 enclosure fan "Exhaust".

    The models in EXHAUST_FAN_LABEL_MODELS name that fan "Exhaust"; the X1
    series and P1S call it the chamber fan. Used so the UI badge and the API
    response message agree on what the user sees.
    """
    if not model:
        return False
    return _model_key(model) in _EXHAUST_FAN_LABEL_KEYS


# Models whose airduct part 10 is the RIGHT auxiliary fan and part 2 the left
# one (#3373). Bambu Studio names the fans per model (resources/printers/*.json):
# on the X2D (N6) "2" is Left(Aux) and "10" Right(Aux); on the P2S (N7) it is
# the other way round.
AUX_FANS_LEFT_FIRST_MODELS = frozenset(["X2D", "N6"])


def aux_fan_sides(model: str | None) -> tuple[str, str]:
    """Which side the ``aux`` (part 2) and ``aux2`` (part 10) fans are on: ("left"|"right", ...)."""
    normalized = (model or "").strip().upper().replace(" ", "").replace("-", "")
    if normalized in AUX_FANS_LEFT_FIRST_MODELS:
        return "left", "right"
    return "right", "left"


# Ceiling for every chamber-temperature target the UI and API accept (manual
# M141, the preheat filament map, the per-item preheat override, the chamber
# quick-select presets). The H2 series (H2C / H2D / H2D Pro / H2S) and X2D
# heat the chamber to 65 °C; X1E tops out at 60. We validate against the
# highest of those and let the firmware clamp on the lower-ceiling models —
# the preheat filament map is global rather than per printer, so a per-model
# maximum could not be expressed there anyway.
MAX_CHAMBER_TEMP_C = 65


def has_ethernet(model: str | None) -> bool:
    """Return True if the printer model has an ethernet port."""
    if not model:
        return False
    normalized = model.strip().upper().replace(" ", "").replace("-", "")
    return normalized in ETHERNET_MODELS


def has_external_storage(model: str | None) -> bool:
    """Return True if the printer model can have a MicroSD / external storage slot.

    Defaults to True when the model is unknown — the diagnostic only flips
    its check on for the explicit no-storage list. New models added to the
    Bambu lineup without a slot must be added to ``NO_EXTERNAL_STORAGE_MODELS``
    or the diagnostic will continue to evaluate ``store_to_sdcard`` against
    a hardware feature the printer doesn't have.
    """
    if not model:
        return True
    normalized = model.strip().upper().replace(" ", "").replace("-", "")
    return normalized not in NO_EXTERNAL_STORAGE_MODELS


def has_remote_storage_toggle(model: str | None) -> bool:
    """Return True if the model exposes a reachable control for the
    "Store sent files on external storage" option.

    False for P1-series (has an SD slot, but no on-printer screen and no
    published `support_save_remote_print_file_to_storage` capability, so the
    Bambu Studio toggle never renders), and for the A2L, which offers the
    option nowhere (#3499). The external_storage diagnostic uses
    this to skip rather than report an unresolvable fail (#2524). Defaults to
    True for unknown models so the check keeps working on anything not
    explicitly listed.
    """
    if not model:
        return True
    normalized = model.strip().upper().replace(" ", "").replace("-", "")
    return normalized not in NO_REMOTE_STORAGE_TOGGLE_MODELS


def is_dual_nozzle_model(model: str | None) -> bool:
    """Return True if the printer model has two nozzles (H2D family / X2D)."""
    if not model:
        return False
    normalized = model.strip().upper().replace(" ", "").replace("-", "")
    return normalized in DUAL_NOZZLE_MODELS


# Printers Bambu Studio offers nozzle offset calibration for (its printer
# files' support_nozzle_offset_calibration): the two-nozzle printers and the
# H3C / P3C, whose hotends come from a rack. Sent as 0 ("never") to an H3C, a
# multi-hotend job was refused with 0502-4014 (#3886). Must match
# NOZZLE_OFFSET_CALI_MODELS in frontend utils/printerModel.ts (a test checks).
NOZZLE_OFFSET_CALI_MODELS = DUAL_NOZZLE_MODELS | frozenset(["H3C", "N10", "P3C", "N11"])


def supports_nozzle_offset_cali(model: str | None) -> bool:
    """Whether a print command to ``model`` carries the nozzle offset calibration choice."""
    return _model_key(model) in NOZZLE_OFFSET_CALI_MODELS


# Chamber heater runs only in the airduct's heating mode (in cooling mode the
# H3C acks M141 and stays off; the H2 series heats in either).
CHAMBER_HEATER_NEEDS_HEATING_MODE_MODELS = frozenset(["H3C", "N10"])

# `mc_percent` counts the start sequence (an H3C is at ~20% on layer 0, a P3C
# at 43% on layer 73 of 240, #3737), so a stopped print is charged by layers
# instead (usage_progress).
PROGRESS_INCLUDES_START_SEQUENCE_MODELS = frozenset(["H3C", "N10", "P3C", "N11"])

# The rack AMS each rack printer comes with: the H3C's AMS 3H, the P3C's AMS 3P.
_RACK_AMS_BY_MODEL = {
    "H3C": AmsType.ZMULTI_A,
    "N10": AmsType.ZMULTI_A,
    "P3C": AmsType.ZMULTI_B,
    "N11": AmsType.ZMULTI_B,
}

# Models that take a slot's remaining weight in grams (set_filament_weight):
# those whose Bambu Studio printer profile declares support_filament_remain_edit
# (N10.json, the H3C, and N11.json, the P3C).
FILAMENT_REMAIN_EDIT_MODELS = frozenset(["H3C", "N10", "P3C", "N11"])
# ...and also for a Bambu Lab RFID spool (support_filament_remain_edit_rfid).
FILAMENT_REMAIN_EDIT_RFID_MODELS = frozenset(["H3C", "N10", "P3C", "N11"])


def progress_includes_start_sequence(model: str | None) -> bool:
    """True when the printer's progress percent counts its start sequence (H3C)."""
    return _model_key(model) in PROGRESS_INCLUDES_START_SEQUENCE_MODELS


def model_rack_ams(model: str | None) -> AmsType | None:
    """The rack AMS a model comes with (H3C: AMS 3H, P3C: AMS 3P), else None."""
    return _RACK_AMS_BY_MODEL.get(_model_key(model))


def supports_filament_remain_edit(model: str | None) -> bool:
    """True for a model that takes a slot's remaining weight via set_filament_weight (H3C, P3C)."""
    return _model_key(model) in FILAMENT_REMAIN_EDIT_MODELS


def supports_filament_remain_edit_rfid(model: str | None) -> bool:
    """True for a model that also takes a Bambu Lab RFID spool's remaining weight (H3C, P3C)."""
    return _model_key(model) in FILAMENT_REMAIN_EDIT_RFID_MODELS


def usage_progress(
    model: str | None,
    progress: float | int | None,
    layer_num: int | None,
    total_layers: int | None,
) -> float | int:
    """How much of a stopped print was printed, in percent, for charging its filament.

    The printer's own progress, except on a model whose progress counts the
    start sequence: there the share of layers printed (0 before layer 1).
    """
    if not progress_includes_start_sequence(model):
        return progress if progress is not None else 0.0
    if layer_num and layer_num > 0 and total_layers and total_layers > 0:
        return min(100.0, 100.0 * layer_num / total_layers)
    return 0.0


def chamber_heater_needs_heating_mode(model: str | None) -> bool:
    """True when a chamber target only takes effect with the airduct in heating mode (H3C)."""
    return _model_key(model) in CHAMBER_HEATER_NEEDS_HEATING_MODE_MODELS


def is_nozzle_rack_model(model: str | None) -> bool:
    """Return True if the model mounts its nozzles from a swappable rack (H2C).

    Accepts both the display name and the internal SSDP code, because
    ``BambuMQTTClient.model`` carries whichever the printer row happens to
    hold — the same reason the P2S dispatch tweak checks ``("P2S", "N7")``.
    """
    if not model:
        return False
    normalized = model.strip().upper().replace(" ", "").replace("-", "")
    return normalized in NOZZLE_RACK_MODELS


def supports_nozzle_flow_type(model: str | None) -> bool:
    """Return True if the model offers a Standard / High Flow nozzle choice.

    A K-profile is filed under a ``nozzle_id`` of the form ``HS00-0.4``
    (Standard) or ``HH00-0.4`` (High Flow), so the flow type is part of the
    profile's identity on any printer where both exist — and meaningless noise
    on one where only a single variant is sold.

    The split is NOT the nozzle count: P1S, P2S, X1C and H2S are single-nozzle
    and all offer both flows. BambuStudio/OrcaSlicer derive the same capability
    from the machine preset — ``support_nozzle_volume()`` is
    ``len(nozzle_volume) // len(nozzle_diameter) > 1`` — and every bundled
    Bambu profile evaluated against that formula puts only the A-series on the
    "one variant" side (A1 and A1 Mini at 1, A2L at 1; everything from P1P
    upward at 2 or more per extruder).

    Defaults to True for unknown models: offering the choice on a printer that
    turns out to have one flow type costs the user a redundant dropdown, while
    hiding it on one that has two makes half its calibration table
    unreachable.
    """
    if not model:
        return True
    normalized = model.strip().upper().replace(" ", "").replace("-", "")
    return normalized not in SINGLE_NOZZLE_FLOW_MODELS


# Models whose firmware predates Bambu's newer MQTT protocol, so Bambu Studio
# re-reads an AMS tag on them with the M620 R gcode rather than ams_get_rfid
# (#3206). Short display names (uppercase, no spaces).
LEGACY_RFID_REFRESH_MODELS = frozenset(["X1", "X1C", "X1E", "P1P", "P1S", "A1", "A1MINI"])


def uses_legacy_rfid_refresh(model: str | None) -> bool:
    """True for models that may need M620 R instead of ams_get_rfid (#3206)."""
    if not model:
        return False
    short = PRINTER_MODEL_ID_MAP.get(model.strip(), model)
    return short.strip().upper().replace(" ", "") in LEGACY_RFID_REFRESH_MODELS


def get_rod_type(model: str | None) -> str | None:
    """Return the rod/rail type for a printer model.

    Returns:
        "carbon" for X1/P1 series (carbon fiber rods),
        "steel_rod" for P2S/X2D series (hardened steel rods),
        "linear_rail" for A1/H2 series (linear rails),
        None for unknown models.
    """
    if not model:
        return None
    normalized = model.strip().upper().replace(" ", "").replace("-", "")
    if normalized in CARBON_ROD_MODELS:
        return "carbon"
    if normalized in STEEL_ROD_MODELS:
        return "steel_rod"
    if normalized in LINEAR_RAIL_MODELS:
        return "linear_rail"
    return None


# G-code interchange families (#2578). A sliced 3MF may target a different
# model ONLY within its family: same kinematics, build volume and G-code
# dialect. X1/P1 series are the one proven-interchangeable group (256mm
# CoreXY, single nozzle — mixed farms intentionally run X1-sliced jobs on
# P1S/P1P). Everything else is exact-match only; extend deliberately, never
# by assumption — a wrong entry here dispatches G-code onto hardware it was
# not sliced for.
# Short display names only (uppercase, no spaces) — is_gcode_compatible()
# resolves internal codes (C11, O1D, ...) to short names before lookup.
GCODE_COMPAT_FAMILIES = (frozenset(["X1", "X1C", "X1E", "P1P", "P1S"]),)
# Bare names the maps above only know with the "Bambu Lab " prefix.
_GCODE_MODEL_ALIASES = {"X1CARBON": "X1C", "A1M": "A1MINI"}


def is_gcode_compatible(sliced_for_model: str | None, target_model: str | None) -> bool:
    """Return True when G-code sliced for one model may be dispatched to the other.

    Unknown/missing metadata on either side returns True — we can only
    validate what the 3MF declares, and legacy files without
    ``sliced_for_model`` must keep working.
    """
    if not sliced_for_model or not target_model:
        return True

    def _norm(model: str) -> str:
        # Any spelling of a model to one form: internal codes (e.g. "C11", which
        # Printer.model can hold from SSDP) and long names ("Bambu Lab X1
        # Carbon", a printer row added by hand) resolve to short names first,
        # so they compare equal instead of leaning on family membership. Every
        # caller gets this, so a job the queue routes accept is never one the
        # scheduler holds (#3843). Mirrored by isGcodeCompatible in the
        # frontend's utils/printer.ts.
        resolved = PRINTER_MODEL_ID_MAP.get(model.strip(), model.strip())
        resolved = normalize_printer_model(resolved) or resolved
        key = resolved.upper().replace(" ", "").replace("-", "")
        return _GCODE_MODEL_ALIASES.get(key, key)

    a = _norm(sliced_for_model)
    b = _norm(target_model)
    if a == b:
        return True
    return any(a in family and b in family for family in GCODE_COMPAT_FAMILIES)


def gcode_mismatch_message(sliced_for_model: str | None, target_model: str | None) -> str | None:
    """Why a file sliced for one model may not go to the other, or None when it may (#2578).

    For a model-targeted job and for one sent to a named printer alike: the
    printer runs whatever G-code it is sent, and another model's drives the
    toolhead where this one has no room (#3843).
    """

    if is_gcode_compatible(sliced_for_model, target_model):
        return None
    return f"File was sliced for {sliced_for_model} and cannot be dispatched to {target_model} printers"


def normalize_printer_model_id(model_id: str | None) -> str | None:
    """Convert printer_model_id (internal code) to normalized short name.

    Args:
        model_id: The printer_model_id from slice_info.config (e.g., "C11", "O1D")

    Returns:
        Normalized short name (e.g., "X1C", "H2D") or the original ID if unknown.
    """
    if not model_id:
        return None

    # Check known mappings
    if model_id in PRINTER_MODEL_ID_MAP:
        return PRINTER_MODEL_ID_MAP[model_id]

    # Return original if unknown (might already be a short name)
    return model_id


def normalize_printer_model(raw_model: str | None) -> str | None:
    """Convert 3MF printer_model to normalized short name.

    Args:
        raw_model: The printer_model string from 3MF metadata
            (e.g., "Bambu Lab X1 Carbon")

    Returns:
        Normalized short name (e.g., "X1C") or None if input is empty.
        Unknown models have "Bambu Lab " prefix stripped.
    """
    if not raw_model:
        return None

    # Check known mappings first
    if raw_model in PRINTER_MODEL_MAP:
        return PRINTER_MODEL_MAP[raw_model]

    # Strip "Bambu Lab " prefix for unknown models
    stripped = raw_model.replace("Bambu Lab ", "").strip()
    return stripped or None
