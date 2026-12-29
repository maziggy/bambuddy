"""Resolve a roll's colour from the colour catalogue, and recognise its product line.

Extracted so the two inventory modes stop answering the same question in two
places. ``spool_tag_matcher.create_spool_from_tray`` had this logic inline since
#857, and three separate fixes landed there without crossing to the Spoolman
side -- the sub-brand filter (#1227), the alpha guard (#1545) and the translucent
handling. #2907 is the fourth. Both callers now go through here.
"""

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.color_catalog import ColorCatalogEntry
from backend.app.utils.filament_names import BUILTIN_FILAMENT_NAMES

BAMBU_MANUFACTURER = "BAMBU LAB"


@dataclass(frozen=True)
class CatalogColor:
    """What the catalogue row says about a roll's colour.

    The name alone is not enough for the built-in path: a row can carry gradient
    stops (``extra_colors``) and a rendering hint (``effect_type``), which is how
    a roll the AMS identified draws the same as one picked by hand from that row.
    """

    name: str
    extra_colors: str | None = None
    effect_type: str | None = None


async def resolve_bambu_color(db: AsyncSession, rgba: str | None, sub_brand: str | None) -> CatalogColor | None:
    """The catalogue's colour for this roll, or None when it has no row for it.

    Hex alone is not an identity: ``#FFFFFF`` is "Jade White" in PLA Basic,
    "Ivory White" in PLA Matte and "White" in PLA Silk. The printer reports which
    product line the roll belongs to as ``tray_sub_brands``, and the catalogue
    stores the same string in its ``material`` column -- so the two compare
    directly, with no need to rebuild one from a type plus a subtype.

    None is a real answer and not a failure. The catalogue is seeded from Bambu's
    published hex list and lags new colours, so a roll it has never heard of has
    no name to give and the caller has to cope rather than pick something.

    Alpha 00 short-circuits to "Clear" (#1545) before the catalogue is consulted.
    The catalogue stores RGB only, so a clear roll's ``00000000`` would look up
    ``#000000`` and come back "Black" -- the exact bug #1545 was filed for.

    That short-circuit is also a limit worth stating. "Clear" is the answer for
    every product line, so a PLA Matte clear roll and a PLA Basic clear roll get
    the same name, and nothing downstream that keys on the name can tell them
    apart. The Spoolman path's product-line criterion is inert for translucent
    rolls for exactly this reason. Naming a genuinely translucent roll from the
    catalogue would very likely beat "Clear", but that changes both modes and
    what the built-in path has returned since #1545, so it is not something an
    extraction should decide on its way past.
    """
    if not rgba:
        return None
    # #1545, and the same test the built-in path has always applied.
    if len(rgba) == 8 and rgba[6:8].lower() == "00":
        return CatalogColor("Clear")
    if len(rgba) < 6:
        return None
    hex_prefix = f"#{rgba[:6].upper()}"
    query = (
        select(ColorCatalogEntry)
        .where(func.upper(ColorCatalogEntry.hex_color) == hex_prefix)
        .where(func.upper(ColorCatalogEntry.manufacturer) == BAMBU_MANUFACTURER)
    )
    if sub_brand:
        query = query.where(func.upper(ColorCatalogEntry.material) == sub_brand.upper())
    # Deterministic tiebreak for the case the sub-brand filter cannot settle --
    # a roll reporting no sub-brand at all.
    entries = (await db.execute(query.order_by(ColorCatalogEntry.id))).scalars().all()
    if not entries:
        return None
    # Within one product line, rows with different names at this hex leave it
    # undecided: PLA Silk's Neon City and Midnight Blaze both start at #0047BB
    # (#3850), and the lowest id would hand one roll the other's name and second
    # colour. No name is the answer then, as for a brand's ambiguous hex in
    # ``resolve_brand_color``. Without a sub-brand the lowest id still decides,
    # as it always has: there #FFFFFF is many colours, and Jade White, seeded
    # first, is the long-standing answer.
    if sub_brand and len({e.color_name for e in entries}) > 1:
        return None
    entry = entries[0]
    return CatalogColor(entry.color_name, entry.extra_colors, entry.effect_type)


async def resolve_brand_color(
    db: AsyncSession,
    brand: str | None,
    rgba: str | None,
    material: str | None,
    subtype: str | None,
) -> CatalogColor | None:
    """The catalogue's colour for a roll of *brand* at *rgba*, or None unless one row names it (#3657).

    For a tag that carries brand and colour but no colour name (OpenSpool,
    FilaMan System). Only an exact hex match counts: tag writers often pick a
    hex near the real colour, and a near miss would give a wrong name that
    reads as the tag's own. Where the brand has several rows at that hex, the
    product line ("PETG Matte") and then the material ("PETG") narrow them;
    rows still left with different names give no answer rather than a guess.
    Alpha 00 is "Clear", as for a Bambu roll (#1545).
    """
    if rgba and len(rgba) == 8 and rgba[6:8].lower() == "00":
        return CatalogColor("Clear")
    if not brand or not brand.strip() or not rgba or len(rgba) < 6:
        return None
    query = (
        select(ColorCatalogEntry)
        .where(func.upper(ColorCatalogEntry.hex_color) == f"#{rgba[:6].upper()}")
        .where(func.upper(ColorCatalogEntry.manufacturer) == brand.strip().upper())
        .order_by(ColorCatalogEntry.id)
    )
    rows = list((await db.execute(query)).scalars())
    line = _normalise(f"{material or ''} {subtype or ''}")
    for wanted in (line, _normalise(material)):
        if len({row.color_name for row in rows}) <= 1:
            break
        narrowed = [row for row in rows if wanted and _normalise(row.material) == wanted]
        if narrowed:
            rows = narrowed
    if not rows or len({row.color_name for row in rows}) > 1:
        return None
    entry = rows[0]
    return CatalogColor(entry.color_name, entry.extra_colors, entry.effect_type)


async def catalog_color_name(
    db: AsyncSession, color: str | None, material: str | None, tray_info_idx: str | None = None
) -> str | None:
    """The catalogue's name for the colour of a sliced filament, or None when no row has it (#4033).

    The exact lookups of ``getColorName`` on the queue page, over the rows
    ``/inventory/colors/map`` serves it: the Bambu Lab row wins, then a default
    one, then the first. The product line of the filament's preset ("PLA Matte",
    else its bare type) picks among the winning brand's own names, so #000000 is
    Charcoal in PLA Matte and Black elsewhere (#2875). Rows with colour stops
    are left out: their hex is only the first stop (#3850). The page's guesses
    for a hex the catalogue does not have (the nearest Bambu colour, "Blue") are
    not made here.
    """
    raw = (color or "").strip().lstrip("#")
    if len(raw) == 8 and raw[6:8] == "00":
        return "Clear"
    if len(raw) < 6:
        return None
    rows = (
        (
            await db.execute(
                select(ColorCatalogEntry)
                # The first six digits, as the map reads them: a user's row may carry alpha.
                .where(func.upper(func.substr(func.ltrim(ColorCatalogEntry.hex_color, "#"), 1, 6)) == raw[:6].upper())
                .where(ColorCatalogEntry.extra_colors.is_(None) | (ColorCatalogEntry.extra_colors == ""))
                .order_by(ColorCatalogEntry.id)
            )
        )
        .scalars()
        .all()
    )
    rows = [row for row in rows if row.color_name]
    if not rows:
        return None

    def brand(row: ColorCatalogEntry) -> str:
        return (row.manufacturer or "").strip().upper()

    def priority(row: ColorCatalogEntry) -> int:
        return (2 if brand(row) == BAMBU_MANUFACTURER else 0) + (1 if row.is_default else 0)

    best = max(rows, key=priority)
    # "Bambu PLA Matte" -> "PLA Matte": the catalogue's material has no brand.
    preset = BUILTIN_FILAMENT_NAMES.get((tray_info_idx or "").upper()) or ""
    line = (preset.partition(" ")[2] or material or "").strip().lower()
    in_line = [row for row in rows if line and (row.material or "").strip().lower() == line]
    if in_line:
        named = max(in_line, key=priority)
        if brand(named) == brand(best):
            return named.color_name
    return best.color_name


def _normalise(name: str | None) -> str:
    # "Tough+ Black" and "Silk+ Gold" are the library's spelling of lines the
    # printer reports as "PLA Tough" and "PLA Silk". The plus is part of the
    # product name, not the line, so it is dropped before comparing.
    return " ".join((name or "").replace("+", " ").lower().split())


def _line_word(sub_brand: str | None, material: str | None) -> str:
    """The product line with the base material taken off: "PLA Matte" -> "matte"."""
    line = _normalise(sub_brand)
    base = _normalise(material)
    if base and line.startswith(base + " "):
        return line[len(base) + 1 :]
    return ""


def product_line_rank(
    filament_name: str | None,
    color_name: str | None,
    sub_brand: str | None,
    material: str | None,
) -> int | None:
    """How specifically a filament name identifies this roll's product line, or None if it does not.

    Material and colour alone cannot answer this: PLA Basic Black and PLA Matte
    Charcoal are both PLA at ``#000000``, which is why a Matte roll was linked to
    the Basic filament (#2907). The name is the only field on a Spoolman filament
    that carries the line.

    Three spellings count, ranked by how much of the line they carry:

    0. the sub-brand itself ("PLA Matte") -- what Bambuddy names the filaments
       it creates, and has since before this fix;
    1. the line folded into the colour ("Matte Charcoal", "Tough+ Black",
       "Brown Galaxy") -- how SpoolmanDB names every Bambu Lab entry outside PLA
       Basic, and so what a filament taken from the library used to be called;
    2. the bare colour name ("Black") -- how SpoolmanDB names PLA Basic, and the
       lines that have a base material of their own (ABS, ASA, PLA-CF ...).

    Rank 2 is the weak one and callers must prefer anything better. "Black" is
    the bare name for PLA Basic, PLA Tough, PETG HF and TPU 90A alike, so on its
    own it cannot tell two lines of the same material apart -- it is accepted
    because an existing instance is full of filaments called that and refusing
    it would duplicate every one of them.
    """
    name = _normalise(filament_name)
    if not name:
        return None
    if sub_brand and name == _normalise(sub_brand):
        return 0
    color = _normalise(color_name)
    if not color:
        return None
    line = _line_word(sub_brand, material)
    if line and name in (f"{line} {color}", f"{color} {line}"):
        return 1
    if name == color:
        return 2
    return None


def best_product_line_match(
    filaments: list[dict],
    color_name: str | None,
    sub_brand: str | None,
    material: str | None,
) -> dict | None:
    """The filament whose name identifies this roll's line most specifically; first wins a tie."""
    best: dict | None = None
    best_rank: int | None = None
    for filament in filaments:
        rank = product_line_rank(filament.get("name"), color_name, sub_brand, material)
        if rank is not None and (best_rank is None or rank < best_rank):
            best, best_rank = filament, rank
    return best
