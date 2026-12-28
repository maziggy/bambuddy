"""CSV import/export for the spool inventory (#1576).

One module owns the round-trip: the same fixed column schema is used to
serialise existing spools out and to parse + validate a user-supplied CSV
back in. Validation reuses the `SpoolCreate` Pydantic model so the CSV path
and the form path share a single source of truth — anything the form rejects,
the import rejects too, with the same rules.

The import flow is two-phase by design: `parse_and_validate()` never writes.
The route calls it once for the dry-run preview (so the user sees per-row
valid/error/skipped before committing) and again on confirm, then persists
only the rows that came back `valid`.
"""

import csv
import io
import math
import re
from collections.abc import Mapping
from datetime import datetime, timezone

from pydantic import BaseModel, ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.color_catalog import ColorCatalogEntry
from backend.app.models.spool import Spool
from backend.app.schemas.spool import SpoolCreate
from backend.app.services.filament_sku_identity import ensure_sku
from backend.app.services.location_service import lock_entered_spool_weight
from backend.app.services.warehouse_number_sequence import lock_material_numbers, reserve_number
from backend.app.utils.tag_normalization import MAX_TAG_UID_LENGTH, normalize_hex, normalize_tag_uid

# Fixed CSV header, in output order. Round-trips cleanly: export writes these
# columns, import expects them. `material` is the only required field; the rest
# are optional. Keep aligned with the SpoolCreate fields referenced below.
#
# `remaining` is a derived, export-only column (= label_weight - weight_used).
# On import it only disambiguates an overdrawn row with zero remaining.
# `weight_used` remains the source of truth. `last_used` is a timestamp the model
# carries but SpoolCreate does not, so import applies it to the ORM object directly.
# `storage_location`, `category` and `low_stock_threshold_pct` are SpoolCreate
# fields included so a round-trip preserves them (they'd otherwise be lost).
CSV_COLUMNS = [
    "material",
    "brand",
    "subtype",
    "color_name",
    "rgba",
    "extra_colors",
    "effect_type",
    "label_weight",
    "weight_used",
    "remaining",
    "cost_per_kg",
    "nozzle_temp_min",
    "nozzle_temp_max",
    "last_used",
    "note",
    "storage_location",
    "category",
    "low_stock_threshold_pct",
    "spool_number",
    "tag_uid",
    "tray_uuid",
    "tag_type",
    "core_weight",
    "slicer_filament",
    "slicer_filament_name",
    "data_origin",
    "weight_locked",
    "weight_used_baseline",
    "last_scale_weight",
    "last_weighed_at",
    "last_dried_at",
    "last_dried_temp",
    "last_dried_hours",
    "encode_time",
    "added_full",
]

# Written on export, not imported: they point at rows the target does not share.
_EXPORT_ONLY_COLUMNS = ("id", "core_weight_catalog_id", "location_id", "stock_checked_at", "created_at", "updated_at")

# Export-only columns that are still read back. The spool id is printed on
# labels and encoded in QR codes, so a migration keeps it when it is free (#626);
# renumbering it would leave every printed label pointing at the wrong spool.
_IMPORTABLE_EXPORT_COLUMNS = frozenset({"id"})

# Upload ceiling for the import endpoint. A spool inventory CSV is a few KB
# even with thousands of rows; 5 MB is a generous cap that still refuses an
# OOM-sized body before it's read into memory.
MAX_CSV_IMPORT_BYTES = 5 * 1024 * 1024

# Largest value the ``spool.id`` column can hold: PostgreSQL maps it to INTEGER.
MAX_SPOOL_ID = 2**31 - 1

# Spreadsheet formula-injection guard. A cell whose first character is one of
# these is treated as a formula by Excel / LibreOffice / Sheets; we prefix it
# with a single quote on export so the value renders as literal text.
_FORMULA_INJECTION_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# Columns whose CSV cell must be coerced to a number before SpoolCreate sees it.
# DictReader hands us strings; SpoolCreate wants int/float. Empty cell → omit
# the field (falls back to the schema default / None).
_INT_COLUMNS = {
    "label_weight",
    "core_weight",
    "last_scale_weight",
    "last_dried_temp",
    "nozzle_temp_min",
    "nozzle_temp_max",
    "low_stock_threshold_pct",
}
_FLOAT_COLUMNS = {"cost_per_kg", "weight_used", "weight_used_baseline", "last_dried_hours"}
_DATETIME_COLUMNS = ("last_used", "last_weighed_at", "last_dried_at", "encode_time")
_BOOLEAN_COLUMNS = ("weight_locked", "added_full")
_BOOLEAN_VALUES = {"true": True, "yes": True, "1": True, "false": False, "no": False, "0": False}

# label_weight default, pulled from the schema so the weight_used bounds check
# stays in sync if the schema default ever changes.
_DEFAULT_LABEL_WEIGHT = SpoolCreate.model_fields["label_weight"].default


class ImportRowResult(BaseModel):
    """Per-row outcome of a parse+validate pass.

    `spool` carries the validated, SpoolCreate-shaped dict for `valid` rows so
    the route can persist without re-parsing. `resolved_color` flags rows whose
    rgba/extra_colors/effect_type were filled in from the Color Catalog rather
    than supplied in the CSV — surfaced in the preview so the user knows a
    colour was inferred.
    """

    row_number: int  # 1-based data row (header is not counted)
    status: str  # "valid" | "error" | "skipped"
    reason: str | None = None
    material: str | None = None
    brand: str | None = None
    color_name: str | None = None
    rgba: str | None = None
    resolved_color: bool = False
    # True when the colour was resolved from a catalog entry of a DIFFERENT
    # material (no exact material match existed). Surfaced so the preview can
    # warn the user the colour came from another material's variant.
    cross_material_color: bool = False
    # True when an active spool with the same material+brand+color_name already
    # exists. Informational only — the import still creates the row (there's no
    # unique constraint); the preview warns so a double-click / re-upload of the
    # same CSV doesn't silently duplicate the inventory.
    duplicate_of_existing: bool = False
    spool: dict | None = None


class ImportPreview(BaseModel):
    """Result of a dry-run (or the pre-write pass of a real import)."""

    columns: list[str]
    total: int
    valid_count: int
    error_count: int
    skipped_count: int
    rows: list[ImportRowResult]
    warnings: list[str] = []


class ImportResult(BaseModel):
    """Summary returned after a real (non-dry-run) import."""

    created: int
    skipped: int
    errors: int
    error_rows: list[ImportRowResult] = []


def _normalize_header(name: str) -> str:
    """Map a CSV header cell to a canonical field name.

    Case- and space-tolerant: "Color Name", "color-name", " COLOR_NAME "
    all collapse to "color_name".
    """
    return name.strip().lower().replace(" ", "_").replace("-", "_")


def _normalize_rgba(value: str) -> str | None:
    """Coerce a user-supplied colour cell to 8-char RRGGBBAA hex, or None.

    Accepts an optional leading `#` and a 6-char RRGGBB form (alpha defaults to
    `ff`). Returns None if the value isn't valid hex of length 6 or 8 — the
    caller turns that into a row error so it isn't silently dropped.
    """
    raw = value.strip().lstrip("#")
    if len(raw) not in (6, 8):
        return None
    try:
        int(raw, 16)
    except ValueError:
        return None
    if len(raw) == 6:
        raw += "ff"
    return raw.lower()


def _parse_datetime(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp, or None if it isn't valid.

    Accepts what `datetime.isoformat()` produces (what export writes) plus a
    trailing 'Z' for UTC, which `fromisoformat` rejects before Python 3.11.

    Returned as naive UTC, as the column holds it: SQLite would keep the wall
    time of a value with an offset and drop the offset. A value without one is
    taken as UTC, which is how export writes it.
    """
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


async def _load_color_catalog(db: AsyncSession) -> list[ColorCatalogEntry]:
    """Load the whole Color Catalog once so per-row resolution is in-memory.

    A CSV can hold hundreds of rows; resolving each with its own SELECT would
    be an N+1 against a small, rarely-changing table. We pull it once here and
    let `_resolve_color` match against the list.
    """
    result = await db.execute(select(ColorCatalogEntry))
    return list(result.scalars().all())


def _spool_key(material: str | None, brand: str | None, color_name: str | None) -> tuple[str, str, str]:
    """Case/space-insensitive identity used for the duplicate soft-warn."""
    return (
        (material or "").strip().lower(),
        (brand or "").strip().lower(),
        (color_name or "").strip().lower(),
    )


async def _load_existing_spool_keys(db: AsyncSession) -> set[tuple[str, str, str]]:
    """Load material+brand+color_name keys of active spools for the dup warning.

    Spool has no unique constraint, so a double-click or re-upload of the same
    CSV would silently duplicate the inventory. We pull the active spools' keys
    once and let the preview flag matching rows — informational only, the import
    still creates them.
    """
    result = await db.execute(select(Spool.material, Spool.brand, Spool.color_name).where(Spool.archived_at.is_(None)))
    return {_spool_key(m, b, c) for m, b, c in result.all()}


def _resolve_color(
    catalog: list[ColorCatalogEntry], brand: str | None, color_name: str | None, material: str | None
) -> tuple[str, str | None, str | None, bool] | None:
    """Match brand + color_name against the preloaded catalog (case-insensitive).

    Returns (rgba, extra_colors, effect_type, cross_material) on a match, else
    None. Prefers an entry whose material matches the row; a catalog entry with
    a NULL material is the project's "matches any material" convention and counts
    as an exact match too. Only when neither exists does it fall back to another
    material's entry and set cross_material=True so the caller can warn that the
    colour came from a different material's variant.
    """
    if not brand or not color_name:
        return None

    brand_l = brand.strip().lower()
    name_l = color_name.strip().lower()
    material_l = material.strip().lower() if material else None

    matches = [
        entry
        for entry in catalog
        if entry.hex_color and entry.manufacturer.lower() == brand_l and entry.color_name.lower() == name_l
    ]
    if not matches:
        return None

    exact = next(
        (e for e in matches if e.material is None or (material_l and e.material.lower() == material_l)),
        None,
    )
    row = exact or matches[0]
    cross_material = exact is None

    rgba = _normalize_rgba(row.hex_color)
    if rgba is None:
        return None
    return rgba, row.extra_colors, row.effect_type, cross_material


def _readable_validation_error(exc: ValidationError) -> str:
    """Flatten a Pydantic ValidationError into one short, user-facing line."""
    parts = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ())) or "value"
        parts.append(f"{loc}: {err.get('msg', 'invalid')}")
    return "; ".join(parts)


_IDENTITY_FIELDS = ("spool_number", "tag_uid", "tray_uuid")
_IDENTITY_COLUMNS = (*_IDENTITY_FIELDS, "tag_type")
_FORMATTED_TAG = re.compile(r"[0-9A-Fa-f][0-9A-Fa-f:\- ]*")


def _tag_identity(value: str | None) -> str:
    value = (value or "").strip()
    return normalize_hex(value) if _FORMATTED_TAG.fullmatch(value) else value.casefold()


def _identity_keys(row: Mapping[str, str | None]) -> dict[str, str]:
    fields = (
        ("spool_number", row.get("spool_number")),
        ("tag_uid", _tag_identity(row.get("tag_uid"))),
        ("tray_uuid", _tag_identity(row.get("tray_uuid"))),
    )
    return {field: value for field, value in fields if value}


class _ImportIdentities:
    def __init__(self):
        self.keys: set[tuple[str, str]] = set()
        self.long_uid_suffixes: set[str] = set()

    def add(self, row: Mapping[str, str | None]) -> None:
        keys = _identity_keys(row)
        self.keys.update(keys.items())
        uid = keys.get("tag_uid", "")
        if _FORMATTED_TAG.fullmatch(uid) and (legacy_uid := normalize_tag_uid(uid)) != uid:
            self.long_uid_suffixes.add(legacy_uid)

    def conflict(self, row: Mapping[str, str | None]) -> str | None:
        keys = _identity_keys(row)
        conflicts = self.keys.intersection(keys.items())
        uid = keys.get("tag_uid", "")
        if _FORMATTED_TAG.fullmatch(uid):
            legacy_uid = normalize_tag_uid(uid)
            # A short tag can alias a full one. Full tags sharing a suffix are independent.
            if (legacy_uid != uid and ("tag_uid", legacy_uid) in self.keys) or uid in self.long_uid_suffixes:
                conflicts.add(("tag_uid", uid))
        return min((field for field, _ in conflicts), default=None)


async def _import_identities(db: AsyncSession) -> _ImportIdentities:
    rows = await db.execute(select(Spool.spool_number, Spool.tag_uid, Spool.tray_uuid))
    existing = _ImportIdentities()
    for spool_number, tag_uid, tray_uuid in rows:
        existing.add({"spool_number": spool_number, "tag_uid": tag_uid, "tray_uuid": tray_uuid})
    return existing


async def _import_spool_ids(db: AsyncSession) -> set[int]:
    """Spool ids already taken in the target inventory.

    A CSV carries the ids of the inventory it came from. Keeping a free one is
    what makes printed spool labels survive a migration; a taken one has to be
    reported rather than renumbered behind the user's back (#626).
    """
    return set((await db.scalars(select(Spool.id))).all())


def _id_error(raw_id: int, occupied: set[int], seen_in_file: set[int]) -> str | None:
    if raw_id <= 0:
        return f"id must be a positive whole number (got {raw_id})"
    # ``id`` bypasses SpoolCreate, so the range is checked here. PostgreSQL maps
    # the column to INTEGER; a larger value would abort the whole import there and
    # on SQLite (integer overflow) instead of failing this one row.
    if raw_id > MAX_SPOOL_ID:
        return f"id must be at most {MAX_SPOOL_ID} (got {raw_id})"
    if raw_id in seen_in_file:
        return f"id {raw_id} appears more than once in this file"
    if raw_id in occupied:
        return f"id {raw_id} already exists in this inventory"
    return None


async def _realign_spool_id_sequence(db: AsyncSession) -> None:
    """Move the PostgreSQL id sequence past the highest stored spool.

    Writing an explicit id leaves the sequence untouched, so the next ordinary
    spool would reuse a number that is already assigned. SQLite derives the next
    rowid from MAX(id) and needs nothing here.
    """
    if db.get_bind().dialect.name != "postgresql":
        return
    await db.execute(
        text(
            "SELECT setval(pg_get_serial_sequence('spool', 'id'), (SELECT COALESCE(MAX(id), 1) FROM spool))"
            " WHERE pg_get_serial_sequence('spool', 'id') IS NOT NULL"
        )
    )


def _identity_error(identities: dict, occupied: _ImportIdentities) -> str | None:
    for field, limit in (("spool_number", 100), ("tag_uid", MAX_TAG_UID_LENGTH), ("tray_uuid", 32), ("tag_type", 20)):
        value = identities[field]
        if len(value) > limit or chr(0) in value:
            return f"{field} must be at most {limit} characters and contain no null bytes"
    if field := occupied.conflict(identities):
        return f"{field} already exists in this inventory or file"
    return None


def _parse_number(value: str, delimiter: str) -> float:
    number = float(value.replace(",", ".") if delimiter == ";" else value)
    if not math.isfinite(number):
        raise ValueError
    return number


def _reports_no_remaining(value: str, delimiter: str) -> bool:
    try:
        return _parse_number(value, delimiter) == 0
    except ValueError:
        return False


def _empty_preview(warnings: list[str]) -> ImportPreview:
    """A preview with no rows — used for the early-exit cases (bad/empty file)."""
    return ImportPreview(
        columns=CSV_COLUMNS,
        total=0,
        valid_count=0,
        error_count=0,
        skipped_count=0,
        rows=[],
        warnings=warnings,
    )


async def parse_and_validate(raw_bytes: bytes, db: AsyncSession) -> ImportPreview:
    """Parse a CSV blob, validate + colour-resolve each row. Never writes.

    Decodes UTF-8 (BOM tolerant), reads with DictReader against the fixed
    schema, and classifies each row as valid / error / skipped. Valid rows
    carry a SpoolCreate-shaped `spool` dict ready to persist.
    """
    warnings: list[str] = []

    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _empty_preview(["File is not valid UTF-8 text."])

    # Match the delimiter against known columns in the header. Sniffing the
    # body would confuse decimal commas and delimiters in quoted notes.
    stream = io.StringIO(text)
    candidates = [",", ";"]
    header_scores = []
    for delimiter in candidates:
        candidate = {_normalize_header(c) for c in next(csv.reader(stream, delimiter=delimiter), [])}
        header_scores.append(("material" in candidate, len(candidate.intersection(CSV_COLUMNS))))
        stream.seek(0)
    delimiter = candidates[header_scores.index(max(header_scores))]
    reader = csv.reader(stream, delimiter=delimiter)
    try:
        header = next(reader)
    except StopIteration:
        return _empty_preview(["CSV is empty."])

    norm_header = [_normalize_header(h) for h in header]
    known = set(CSV_COLUMNS) | _IMPORTABLE_EXPORT_COLUMNS
    unknown = [h for h in norm_header if h and h not in known and h not in _EXPORT_ONLY_COLUMNS]
    export_only = [
        field for field in _EXPORT_ONLY_COLUMNS if field in norm_header and field not in _IMPORTABLE_EXPORT_COLUMNS
    ]
    if export_only:
        warnings.append(f"Export-only columns not imported: {', '.join(export_only)}")
    if unknown:
        warnings.append(f"Ignoring unknown columns: {', '.join(unknown)}")
    # Map canonical field name → column index in this file (first occurrence).
    col_index: dict[str, int] = {}
    for idx, h in enumerate(norm_header):
        if h in known and h not in col_index:
            col_index[h] = idx

    if "material" not in col_index:
        return _empty_preview(warnings + ["Required column 'material' is missing from the header."])

    # Pull the catalog and the existing-spool keys once; per-row colour
    # resolution and the duplicate soft-warn both match in memory rather than
    # issuing a SELECT per row.
    catalog = await _load_color_catalog(db)
    existing_keys = await _load_existing_spool_keys(db)
    identities_in_use = (
        await _import_identities(db) if any(field in col_index for field in _IDENTITY_FIELDS) else _ImportIdentities()
    )
    # A free spool id is kept so printed labels and QR codes still resolve (#626).
    # Loading the occupied ids once matches in memory instead of a SELECT per row.
    occupied_ids: set[int] = await _import_spool_ids(db) if "id" in col_index else set()
    ids_in_file: set[int] = set()

    def cell(row: list[str], field: str) -> str:
        idx = col_index.get(field)
        if idx is None or idx >= len(row):
            return ""
        if field in _IDENTITY_COLUMNS:
            return _desanitize_cell(row[idx], preserve_quotes=True)
        # Strip whitespace, then undo any export-side formula-injection quoting
        # so export → import round-trips without accumulating a leading quote.
        return _desanitize_cell(row[idx].strip())

    rows: list[ImportRowResult] = []
    valid = error = skipped = 0

    for row_number, raw_row in enumerate(reader, start=1):
        # Fully blank row (no non-empty cell) → skip silently.
        if not any(c.strip() for c in raw_row):
            rows.append(ImportRowResult(row_number=row_number, status="skipped", reason="Empty row"))
            skipped += 1
            continue

        material = cell(raw_row, "material")
        brand = cell(raw_row, "brand") or None
        color_name = cell(raw_row, "color_name") or None

        if not material:
            rows.append(
                ImportRowResult(
                    row_number=row_number,
                    status="error",
                    reason="material is required",
                    brand=brand,
                    color_name=color_name,
                )
            )
            error += 1
            continue

        data: dict = {"material": material}
        if brand:
            data["brand"] = brand
        if color_name:
            data["color_name"] = color_name

        row_error: str | None = None

        # Plain text passthrough columns.
        for field in (
            "subtype",
            "effect_type",
            "extra_colors",
            "note",
            "storage_location",
            "category",
            "slicer_filament",
            "slicer_filament_name",
            "data_origin",
        ):
            value = cell(raw_row, field)
            if value:
                limit = getattr(Spool.__table__.c[field].type, "length", None)
                if limit is not None and len(value) > limit:
                    row_error = f"{field} is longer than {limit} characters"
                    break
                data[field] = value

        # Numeric columns: parse only if present, else leave to schema defaults.
        if row_error is None:
            for field in _INT_COLUMNS:
                value = cell(raw_row, field)
                if value:
                    try:
                        number = int(value)
                    except ValueError:
                        row_error = f"{field} must be a whole number (got '{value}')"
                        break
                    if not -(2**31) <= number < 2**31:
                        row_error = f"{field} is outside the supported range"
                        break
                    data[field] = number
        if row_error is None:
            for field in _FLOAT_COLUMNS:
                value = cell(raw_row, field)
                if value:
                    try:
                        data[field] = _parse_number(value, delimiter)
                    except ValueError:
                        row_error = f"{field} must be a number (got '{value}')"
                        break

        # Native exports explicitly record zero remaining for an overdrawn spool.
        # Keep the measured usage in those rows and keep rejecting ambiguous imports.
        if row_error is None and "weight_used" in data:
            used = data["weight_used"]
            label = data.get("label_weight", _DEFAULT_LABEL_WEIGHT)
            if used < 0:
                row_error = f"weight_used cannot be negative (got {used})"
            elif used > label and not _reports_no_remaining(cell(raw_row, "remaining"), delimiter):
                row_error = f"weight_used ({used}) exceeds label_weight ({label})"

        # Some portable fields come from previous usage and are not part of
        # SpoolCreate. Validate them before adding them to the import payload.
        recorded_fields: dict = {}
        if row_error is None:
            for field in _DATETIME_COLUMNS:
                value = cell(raw_row, field)
                if value:
                    parsed_date = _parse_datetime(value)
                    if parsed_date is None:
                        row_error = f"{field} must be an ISO date/time (got '{value}')"
                        break
                    recorded_fields[field] = parsed_date
        if row_error is None:
            for field in _BOOLEAN_COLUMNS:
                value = cell(raw_row, field)
                if value:
                    parsed_bool = _BOOLEAN_VALUES.get(value.lower())
                    if parsed_bool is None:
                        row_error = f"{field} must be true or false (got '{value}')"
                        break
                    recorded_fields[field] = parsed_bool

        resolved_color = False
        cross_material_color = False
        if row_error is None:
            # Colour precedence: explicit rgba wins; else resolve brand+name
            # from the catalog; else leave blank.
            rgba_cell = cell(raw_row, "rgba")
            if rgba_cell:
                normalized = _normalize_rgba(rgba_cell)
                if normalized is None:
                    row_error = f"rgba must be 6- or 8-char hex (got '{rgba_cell}')"
                else:
                    data["rgba"] = normalized
            else:
                resolved = _resolve_color(catalog, brand, color_name, material)
                if resolved is not None:
                    rgba_val, extra_val, effect_val, cross_material_color = resolved
                    data["rgba"] = rgba_val
                    # CSV-supplied extra_colors/effect_type take precedence over
                    # the catalog's; only fill from catalog when absent.
                    if extra_val and "extra_colors" not in data:
                        data["extra_colors"] = extra_val
                    if effect_val and "effect_type" not in data:
                        data["effect_type"] = effect_val
                    resolved_color = True

        identities = {field: cell(raw_row, field) for field in _IDENTITY_COLUMNS}
        for field in ("tag_uid", "tray_uuid"):
            value = identities[field].strip()
            if _FORMATTED_TAG.fullmatch(value):
                identities[field] = normalize_hex(value)
        if row_error is None:
            row_error = _identity_error(identities, identities_in_use)

        # A free spool id is carried over so a label printed before the migration
        # still finds its spool. A taken id is a row error, never a silent rename.
        explicit_id: int | None = None
        if row_error is None:
            raw_id = cell(raw_row, "id").strip()
            if raw_id:
                try:
                    explicit_id = int(raw_id)
                except ValueError:
                    row_error = f"id must be a whole number (got '{raw_id}')"
                else:
                    row_error = _id_error(explicit_id, occupied_ids, ids_in_file)

        if row_error is not None:
            rows.append(
                ImportRowResult(
                    row_number=row_number,
                    status="error",
                    reason=row_error,
                    material=material,
                    brand=brand,
                    color_name=color_name,
                )
            )
            error += 1
            continue

        # Final gate: SpoolCreate runs the same validators the form uses
        # (rgba pattern, extra_colors/effect_type normalisation, bounds).
        try:
            spool = SpoolCreate(**data)
        except ValidationError as exc:
            rows.append(
                ImportRowResult(
                    row_number=row_number,
                    status="error",
                    reason=_readable_validation_error(exc),
                    material=material,
                    brand=brand,
                    color_name=color_name,
                )
            )
            error += 1
            continue

        spool_data = spool.model_dump()
        identities_in_use.add(identities)
        spool_data.update({field: value for field, value in identities.items() if value})
        if explicit_id is not None:
            spool_data["id"] = explicit_id
            ids_in_file.add(explicit_id)
        spool_data.update(recorded_fields)
        for field in ("last_dried_temp", "last_dried_hours"):
            if field in data:
                spool_data[field] = data[field]
        lock_entered_spool_weight(spool_data, set(recorded_fields))

        rows.append(
            ImportRowResult(
                row_number=row_number,
                status="valid",
                material=material,
                brand=brand,
                color_name=color_name,
                rgba=spool.rgba,
                resolved_color=resolved_color,
                cross_material_color=cross_material_color,
                duplicate_of_existing=_spool_key(material, brand, color_name) in existing_keys,
                spool=spool_data,
            )
        )
        valid += 1

    return ImportPreview(
        columns=CSV_COLUMNS,
        total=valid + error + skipped,
        valid_count=valid,
        error_count=error,
        skipped_count=skipped,
        rows=rows,
        warnings=warnings,
    )


def serialize(spools: list[Spool]) -> bytes:
    """Render spools to CSV bytes using the fixed schema (export side).

    rgba is written without a leading `#`, matching the import-side
    normalisation, so export → import round-trips without transformation.
    `remaining` is derived (label_weight - weight_used) and `last_used` is
    written as ISO-8601; empty/None fields become empty cells.
    """
    output = io.StringIO()
    writer = csv.writer(output)
    columns = [*CSV_COLUMNS, *_EXPORT_ONLY_COLUMNS]
    writer.writerow(columns)
    for spool in spools:
        writer.writerow(
            [_sanitize_cell(_cell_value(spool, col), preserve_quotes=col in _IDENTITY_COLUMNS) for col in columns]
        )
    return output.getvalue().encode("utf-8")


def _sanitize_cell(value: str, *, preserve_quotes: bool = False) -> str:
    """Neutralise spreadsheet formula injection.

    A free-text field (note, color_name) starting with =, +, -, @, tab, or CR
    is evaluated as a formula by Excel/Sheets/LibreOffice when the CSV is
    opened. Prefixing with a single quote forces it to render as literal text.
    `_desanitize_cell` is the exact inverse, applied on import.
    """
    candidate = value.lstrip("'") if preserve_quotes else value
    if candidate.startswith(_FORMULA_INJECTION_PREFIXES):
        return "'" + value
    return value


def _desanitize_cell(value: str, *, preserve_quotes: bool = False) -> str:
    """Undo `_sanitize_cell` on import so the round-trip is lossless.

    Export prefixes formula-looking cells with a single quote; strip exactly
    that quote back off when the next character is one of the guarded prefixes,
    so `'=SUM(A1)` reads back as `=SUM(A1)` and the value doesn't accumulate a
    leading quote on every export→import cycle. A quote followed by anything
    else is left untouched — only the prefix `_sanitize_cell` could have added
    is removed.
    """
    candidate = value.lstrip("'") if preserve_quotes else value[1:]
    if value.startswith("'") and candidate.startswith(_FORMULA_INJECTION_PREFIXES):
        return value[1:]
    return value


def _cell_value(spool: Spool, col: str) -> str:
    """Render one spool field for export. Handles the derived `remaining`
    column and ISO-formats `last_used`; everything else is str() of the value."""
    if col == "remaining":
        # Derived for display: label_weight - weight_used, clamped at 0.
        return str(max(0, round((spool.label_weight or 0) - (spool.weight_used or 0))))
    value = getattr(spool, col, None)
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    # Whole-number floats (weight_used, cost_per_kg) export as ints — "300",
    # not "300.0" — for a cleaner, human-friendly CSV. import re-parses fine.
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


async def persist_valid_rows(db: AsyncSession, preview: ImportPreview) -> int:
    """Add validated CSV rows and reserve their spool numbers in the same transaction."""
    created = 0
    if not preview.valid_count:
        return created

    # The inventory writer also serializes competing CSV writes. Recheck after
    # obtaining it so another request cannot import the same identity twice.
    await lock_material_numbers(db)
    occupied = await _import_identities(db)
    occupied_ids = await _import_spool_ids(db)
    kept_ids = False
    # Reserve explicit ids and numbers first, in that order: a preceding legacy
    # row must not consume a number later in this file, and a row with a
    # database-allocated id must not consume an id this file promises to a row
    # further down (SQLite picks MAX(id)+1, so inserting the explicit ids first
    # keeps them out of reach).
    ordered = sorted(
        preview.rows,
        key=lambda row: (
            (row.spool or {}).get("id") is None,
            not (row.spool or {}).get("spool_number"),
        ),
    )
    for row in ordered:
        if row.status != "valid" or row.spool is None:
            continue
        if field := occupied.conflict(row.spool):
            row.status = "error"
            row.reason = f"{field} already exists in this inventory"
            row.spool = None
            preview.valid_count -= 1
            preview.error_count += 1
            continue
        # Another request may have taken the id between the preview and this
        # write; the lock is held now, so this check is the authoritative one.
        if (explicit_id := row.spool.get("id")) is not None:
            if explicit_id in occupied_ids:
                row.status = "error"
                row.reason = f"id {explicit_id} already exists in this inventory"
                row.spool = None
                preview.valid_count -= 1
                preview.error_count += 1
                continue
        spool = Spool(**row.spool)
        await ensure_sku(db, spool)
        if not spool.spool_number:
            spool.spool_number = await reserve_number(db, key="spool")
        db.add(spool)
        if explicit_id is not None:
            occupied_ids.add(explicit_id)
            kept_ids = True
        occupied.add({"spool_number": spool.spool_number, "tag_uid": spool.tag_uid, "tray_uuid": spool.tray_uuid})
        created += 1
    if kept_ids:
        # The realignment reads MAX(id) in plain SQL; pending objects are only
        # visible to the ORM, so flush them first or the last imported spool is
        # excluded and the next ordinary insert reuses its id.
        await db.flush()
        await _realign_spool_id_sequence(db)
    return created
