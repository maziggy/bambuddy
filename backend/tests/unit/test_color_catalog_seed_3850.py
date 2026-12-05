"""Default colours are added, never changed, and a deleted one stays deleted (#3850).

The catalogue used to be seeded only when it was empty, so an existing install
never got a colour added to the defaults later. ``seed_color_catalog`` now adds
the defaults it has not had yet and keeps their keys in Settings, so a default
the user deleted is not offered again.
"""

import json
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.core import catalog_defaults
from backend.app.core.catalog_defaults import (
    COLOR_CATALOG_SEEDED_KEY,
    DEFAULT_COLOR_CATALOG,
    color_key,
    default_colors,
)
from backend.app.core.database import seed_color_catalog
from backend.app.models.color_catalog import ColorCatalogEntry
from backend.app.models.settings import Settings
from backend.app.services.color_catalog_lookup import resolve_bambu_color

NEW = ("Bambu Lab", "Test Teal", "#00FFEE", "PLA Basic", None, None)


@pytest.fixture
async def session_maker(test_engine):
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    with patch("backend.app.core.database.async_session", maker):
        yield maker


async def _rows(maker) -> dict[tuple[str, str, str], ColorCatalogEntry]:
    async with maker() as db:
        rows = (await db.execute(select(ColorCatalogEntry))).scalars().all()
    return {color_key(r.manufacturer, r.material, r.color_name): r for r in rows}


async def _record(maker) -> set[tuple[str, ...]] | None:
    async with maker() as db:
        row = (await db.execute(select(Settings).where(Settings.key == COLOR_CATALOG_SEEDED_KEY))).scalar_one_or_none()
    return None if row is None else {tuple(key) for key in json.loads(row.value)}


def _key(color) -> tuple[str, str, str]:
    return color_key(color[0], color[3], color[1])


@pytest.mark.asyncio
async def test_a_new_install_gets_every_default_and_records_them(session_maker):
    await seed_color_catalog()

    rows = await _rows(session_maker)
    defaults = default_colors()
    assert set(rows) == {_key(c) for c in defaults}
    assert all(r.is_default for r in rows.values())
    assert await _record(session_maker) == {_key(c) for c in defaults}


@pytest.mark.asyncio
async def test_a_colour_new_since_the_last_start_is_added(session_maker, monkeypatch):
    await seed_color_catalog()
    monkeypatch.setattr(catalog_defaults, "STUDIO_COLOR_CATALOG", [*catalog_defaults.STUDIO_COLOR_CATALOG, NEW])

    await seed_color_catalog()

    row = (await _rows(session_maker))[_key(NEW)]
    assert (row.hex_color, row.is_default) == ("#00FFEE", True)
    assert _key(NEW) in await _record(session_maker)


@pytest.mark.asyncio
async def test_an_edited_default_is_left_as_the_user_made_it(session_maker, monkeypatch):
    await seed_color_catalog()
    jade = color_key("Bambu Lab", "PLA Basic", "Jade White")
    async with session_maker() as db:
        row = await db.get(ColorCatalogEntry, (await _rows(session_maker))[jade].id)
        row.hex_color = "#FAFAFA"
        row.extra_colors = "fafafa,ffffff"
        await db.commit()
    # A colour that is new, and one the user had already added by hand with
    # another hex: theirs stays, no second row appears.
    mine = ("Bambu Lab", "Test Teal", "#123456", "PLA Basic")
    async with session_maker() as db:
        db.add(ColorCatalogEntry(manufacturer=mine[0], color_name=mine[1], hex_color=mine[2], material=mine[3]))
        await db.commit()
    monkeypatch.setattr(catalog_defaults, "STUDIO_COLOR_CATALOG", [*catalog_defaults.STUDIO_COLOR_CATALOG, NEW])

    await seed_color_catalog()

    rows = await _rows(session_maker)
    assert (rows[jade].hex_color, rows[jade].extra_colors, rows[jade].is_default) == ("#FAFAFA", "fafafa,ffffff", True)
    assert (rows[_key(NEW)].hex_color, rows[_key(NEW)].is_default) == ("#123456", False)
    async with session_maker() as db:
        teal = (await db.execute(select(ColorCatalogEntry).where(ColorCatalogEntry.color_name == "Test Teal"))).all()
    assert len(teal) == 1


@pytest.mark.asyncio
async def test_a_deleted_default_does_not_come_back(session_maker, monkeypatch):
    monkeypatch.setattr(catalog_defaults, "STUDIO_COLOR_CATALOG", [*catalog_defaults.STUDIO_COLOR_CATALOG, NEW])
    await seed_color_catalog()
    jade = color_key("Bambu Lab", "PLA Basic", "Jade White")
    rows = await _rows(session_maker)
    async with session_maker() as db:
        for key in (jade, _key(NEW)):
            await db.delete(await db.get(ColorCatalogEntry, rows[key].id))
        await db.commit()
    # The next start has a colour to add, so the seed does run.
    later = ("Bambu Lab", "Test Plum", "#8E4585", "PLA Basic", None, None)
    monkeypatch.setattr(catalog_defaults, "STUDIO_COLOR_CATALOG", [*catalog_defaults.STUDIO_COLOR_CATALOG, later])

    await seed_color_catalog()

    rows = await _rows(session_maker)
    assert _key(later) in rows
    assert jade not in rows
    assert _key(NEW) not in rows


@pytest.mark.asyncio
async def test_a_default_the_user_already_had_is_recorded_and_stays_gone_once_deleted(session_maker, monkeypatch):
    """Skipped because the user's own row has its key, it still counts as
    seeded: deleting their row later does not bring the default in."""
    await seed_color_catalog()
    async with session_maker() as db:
        db.add(
            ColorCatalogEntry(
                manufacturer="Bambu Lab", color_name="test teal", hex_color="#123456", material="PLA Basic"
            )
        )
        await db.commit()
    monkeypatch.setattr(catalog_defaults, "STUDIO_COLOR_CATALOG", [*catalog_defaults.STUDIO_COLOR_CATALOG, NEW])
    await seed_color_catalog()
    assert _key(NEW) in await _record(session_maker)
    async with session_maker() as db:
        mine = (
            await db.execute(select(ColorCatalogEntry).where(ColorCatalogEntry.hex_color == "#123456"))
        ).scalar_one()
        await db.delete(mine)
        await db.commit()

    await seed_color_catalog()

    assert _key(NEW) not in await _rows(session_maker)


@pytest.mark.asyncio
async def test_an_unreadable_record_does_not_stop_startup(session_maker):
    """It reads as no record: an install with colours counts the hand-kept list
    as seeded, and the record is written again."""
    async with session_maker() as db:
        db.add(ColorCatalogEntry(manufacturer="Mine", color_name="Odd", hex_color="#010203", material="PLA"))
        db.add(Settings(key=COLOR_CATALOG_SEEDED_KEY, value="{not json"))
        await db.commit()

    await seed_color_catalog()

    rows = await _rows(session_maker)
    assert {_key(c) for c in catalog_defaults.STUDIO_COLOR_CATALOG} <= set(rows)
    assert color_key("Bambu Lab", "PLA Basic", "Jade White") not in rows
    assert await _record(session_maker) == {_key(c) for c in default_colors()}


@pytest.mark.asyncio
async def test_an_install_seeded_before_the_record_gets_only_the_studio_colours(session_maker):
    """It was seeded once from the hand-kept list; what it deleted from that
    list since stays deleted, and Bambu Studio's colours are what is new."""
    kept = [c for c in DEFAULT_COLOR_CATALOG if c[1] != "Jade White"]
    async with session_maker() as db:
        db.add_all(
            ColorCatalogEntry(manufacturer=m, color_name=n, hex_color=h, material=mat, is_default=True)
            for m, n, h, mat in kept
        )
        await db.commit()

    await seed_color_catalog()

    rows = await _rows(session_maker)
    assert color_key("Bambu Lab", "PLA Basic", "Jade White") not in rows
    studio = {_key(c) for c in catalog_defaults.STUDIO_COLOR_CATALOG}
    assert studio <= set(rows)
    assert len(rows) == len(kept) + len(studio)
    assert await _record(session_maker) == {_key(c) for c in default_colors()}


@pytest.mark.asyncio
async def test_a_catalogue_the_user_emptied_stays_empty(session_maker):
    await seed_color_catalog()
    async with session_maker() as db:
        for row in (await db.execute(select(ColorCatalogEntry))).scalars().all():
            await db.delete(row)
        await db.commit()

    await seed_color_catalog()

    assert await _rows(session_maker) == {}


@pytest.mark.asyncio
async def test_a_hand_added_tpu_75a_row_with_the_spaced_name_is_the_default(session_maker):
    """Bambu Studio's colour file spells the product line "TPU 75A (2.85mm)",
    the preset "TPU 75A(2.85mm)". The default uses the preset's spelling, and a
    row added by hand the other way is the same colour."""
    async with session_maker() as db:
        db.add(
            ColorCatalogEntry(
                manufacturer="Bambu Lab", color_name="Black", hex_color="#111111", material="TPU 75A (2.85mm)"
            )
        )
        await db.commit()

    await seed_color_catalog()

    async with session_maker() as db:
        tpu = (
            (await db.execute(select(ColorCatalogEntry).where(ColorCatalogEntry.material.like("TPU 75A%"))))
            .scalars()
            .all()
        )
    black = [r for r in tpu if r.color_name == "Black"]
    assert [(r.material, r.hex_color) for r in black] == [("TPU 75A (2.85mm)", "#111111")]
    assert {r.material for r in tpu if r.color_name != "Black"} == {"TPU 75A(2.85mm)"}


@pytest.mark.asyncio
async def test_reset_restores_every_default_and_records_them(async_client, db_session):
    db_session.add(ColorCatalogEntry(manufacturer="Mine", color_name="Odd", hex_color="#010203", material="PLA"))
    await db_session.commit()

    response = await async_client.post("/api/v1/inventory/colors/reset")

    assert response.status_code == 200
    rows = (await db_session.execute(select(ColorCatalogEntry))).scalars().all()
    by_key = {color_key(r.manufacturer, r.material, r.color_name): r for r in rows}
    assert set(by_key) == {_key(c) for c in default_colors()}
    gradient = next(c for c in default_colors() if c.extra_colors)
    row = by_key[_key(gradient)]
    assert (row.extra_colors, row.effect_type) == (gradient.extra_colors, gradient.effect_type)
    record = (await db_session.execute(select(Settings).where(Settings.key == COLOR_CATALOG_SEEDED_KEY))).scalar_one()
    assert {tuple(k) for k in json.loads(record.value)} == set(by_key)


def test_no_two_defaults_are_the_same_colour():
    keys = [_key(c) for c in default_colors()]
    assert len(keys) == len(set(keys))


class TestTheNewRowsDoNotMisnameColours:
    @pytest.mark.asyncio
    async def test_a_hex_two_colours_of_the_line_share_gets_no_name(self, session_maker):
        """PLA Silk's Neon City and Midnight Blaze both start at #0047BB."""
        await seed_color_catalog()
        async with session_maker() as db:
            assert await resolve_bambu_color(db, "0047BBFF", "PLA Silk") is None
            gilded = await resolve_bambu_color(db, "FF9425FF", "PLA Silk")
            assert (gilded.name, gilded.extra_colors, gilded.effect_type) == (
                "Gilded Rose",
                "ff9425,c16784",
                "dual-color",
            )
            # Without a sub-brand the first row still decides, as before.
            assert (await resolve_bambu_color(db, "FFFFFFFF", None)).name == "Jade White"

    @pytest.mark.asyncio
    async def test_a_multi_colour_row_does_not_name_a_plain_hex(self, async_client, db_session):
        db_session.add_all(
            ColorCatalogEntry(**c._asdict(), is_default=True) for c in default_colors() if c.manufacturer == "Bambu Lab"
        )
        await db_session.commit()

        data = (await async_client.get("/api/v1/inventory/colors/map")).json()

        solar = next(c for c in default_colors() if c.color_name == "Solar Breeze")
        key = solar.hex_color.lstrip("#").lower()
        assert key not in data["colors"]
        assert all(entry["name"] != "Solar Breeze" for entry in data["bambu"])
        assert data["colors"]["ffa06a"] == "Mandarin Orange"
