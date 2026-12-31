"""Tests for spool_tag_matcher service — RFID auto-assign and relationship loading."""

import pytest
from sqlalchemy import inspect, select

from backend.app.models.color_catalog import ColorCatalogEntry
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.models.spool_catalog import SpoolCatalogEntry
from backend.app.services.spool_tag_matcher import (
    auto_assign_spool,
    create_spool_from_tray,
    find_matching_untagged_spool,
    get_spool_by_tag,
    is_bambu_tag,
    is_valid_tag,
    link_tag_to_inventory_spool,
)

# -- helpers -----------------------------------------------------------------

SAMPLE_TRAY = {
    "tray_type": "PLA",
    "tray_sub_brands": "PLA Basic",
    "tray_color": "FFFFFFFF",
    "tray_id_name": "",
    "tag_uid": "AABBCCDD11223344",
    "tray_uuid": "AABBCCDD11223344AABBCCDD11223344",
    "tray_info_idx": "GFL99",
    "nozzle_temp_min": 190,
    "nozzle_temp_max": 230,
    "tray_weight": "1000",
    "remain": 80,
}


def _relationship_is_loaded(obj, attr_name: str) -> bool:
    """Check if a relationship attribute has been eagerly loaded (not lazy)."""
    return attr_name in inspect(obj).dict


# -- is_valid_tag / is_bambu_tag --------------------------------------------


def test_is_valid_tag_with_real_uid():
    assert is_valid_tag("AABBCCDD11223344", "") is True


def test_is_valid_tag_with_real_uuid():
    assert is_valid_tag("", "AABBCCDD11223344AABBCCDD11223344") is True


def test_is_valid_tag_all_zeros():
    assert is_valid_tag("0000000000000000", "00000000000000000000000000000000") is False


def test_is_valid_tag_empty():
    assert is_valid_tag("", "") is False


def test_is_bambu_tag_with_uuid():
    assert is_bambu_tag("", "AABBCCDD11223344AABBCCDD11223344", "") is True


def test_is_bambu_tag_with_uid_and_preset():
    assert is_bambu_tag("AABBCCDD11223344", "", "GFL99") is True


def test_is_bambu_tag_uid_only_no_preset():
    """A tag UID alone (no UUID, no preset) is NOT considered a Bambu tag."""
    assert is_bambu_tag("AABBCCDD11223344", "", "") is False


# -- create_spool_from_tray -------------------------------------------------


@pytest.mark.asyncio
async def test_create_spool_from_tray_basic(db_session):
    """Created spool has correct material and tag fields."""
    spool = await create_spool_from_tray(db_session, SAMPLE_TRAY)
    await db_session.commit()

    assert spool.id is not None
    assert spool.material == "PLA"
    assert spool.brand == "Bambu Lab"
    assert spool.tag_uid == "AABBCCDD11223344"
    assert spool.tray_uuid == "AABBCCDD11223344AABBCCDD11223344"
    assert spool.data_origin == "rfid_auto"


@pytest.mark.asyncio
async def test_create_spool_from_tray_weight_from_remain(db_session):
    """weight_used is calculated from the AMS remain percentage."""
    spool = await create_spool_from_tray(db_session, SAMPLE_TRAY)
    # remain=80 → 20% used → 200g of 1000g
    assert spool.weight_used == 200.0


@pytest.mark.asyncio
@pytest.mark.parametrize("remain", [0, -1, 101, None, "x"])
async def test_create_spool_from_tray_unknown_remain_is_full(db_session, remain):
    """The AMS reports remain 0 for a new spool it has not measured yet (#4041).

    Recorded as used up, the spool never recovered: the weight sync only
    raises weight_used. So 0 counts as unknown, like the other bad values."""
    spool = await create_spool_from_tray(db_session, {**SAMPLE_TRAY, "remain": remain})
    assert spool.weight_used == 0


@pytest.mark.asyncio
async def test_create_spool_from_tray_low_remain_still_counts(db_session):
    spool = await create_spool_from_tray(db_session, {**SAMPLE_TRAY, "remain": 1})
    assert spool.weight_used == 990.0


@pytest.mark.asyncio
async def test_create_spool_from_tray_inherits_material_number(db_session):
    """A scanned refill of an already-numbered product arrives costed (#2870).

    This is the one create path nobody watches: it fires from the AMS, not
    from a request, and it hardcodes brand="Bambu Lab" in the lookup.
    """
    first = await create_spool_from_tray(db_session, SAMPLE_TRAY)
    await db_session.commit()
    assert first.material_number is None

    first.material_number = "15"
    await db_session.commit()

    second = await create_spool_from_tray(db_session, SAMPLE_TRAY)
    await db_session.commit()

    assert second.material_number == "15"


@pytest.mark.asyncio
async def test_create_spool_from_tray_does_not_inherit_across_products(db_session):
    """The number follows the product, not the brand (#2870)."""
    donor = await create_spool_from_tray(db_session, SAMPLE_TRAY)
    donor.material_number = "15"
    await db_session.commit()

    other = await create_spool_from_tray(db_session, {**SAMPLE_TRAY, "tray_type": "PETG"})
    await db_session.commit()

    assert other.material_number is None


@pytest.mark.asyncio
async def test_create_spool_from_tray_relationships_loaded(db_session):
    """Both k_profiles and assignments must be eagerly initialized.

    If these are lazy, db.add(SpoolAssignment(spool_id=spool.id)) triggers
    a back_populates lazy load outside the async greenlet → greenlet_spawn error.
    Regression test for #612.
    """
    spool = await create_spool_from_tray(db_session, SAMPLE_TRAY)

    assert _relationship_is_loaded(spool, "k_profiles"), "k_profiles not eagerly initialized"
    assert _relationship_is_loaded(spool, "assignments"), "assignments not eagerly initialized"
    assert spool.k_profiles == []
    assert spool.assignments == []


# -- create_spool_from_tray: swatch rendering ------------------------------
#
# `effect_type` and `extra_colors` drive how a roll is drawn in the inventory
# and on the slot card. Nothing set either here, and the shipped colour
# catalogue carries an effect on none of its rows, so every auto-created wood,
# silk, sparkle and gradient roll came out as a flat disc.


@pytest.mark.asyncio
async def test_create_spool_from_tray_takes_effect_from_subtype(db_session):
    """A wood-filled roll is drawn as wood, not as a flat disc.

    The catalogue row that names the colour has no effect of its own -- none
    of the shipped rows do -- so the subtype the printer reported is what the
    swatch has to be read from.
    """
    db_session.add(
        ColorCatalogEntry(
            manufacturer="Bambu Lab",
            color_name="Classic Birch",
            hex_color="#918669",
            material="PLA Wood",
            is_default=True,
        )
    )
    await db_session.flush()

    spool = await create_spool_from_tray(
        db_session,
        {**SAMPLE_TRAY, "tray_sub_brands": "PLA Wood", "tray_color": "918669FF", "tray_id_name": "A16-G0"},
    )

    assert spool.subtype == "Wood"
    assert spool.color_name == "Classic Birch"
    assert spool.effect_type == "wood"


@pytest.mark.asyncio
async def test_create_spool_from_tray_prefers_the_catalogue_row_over_the_subtype(db_session):
    """A catalogue row that does carry rendering columns is what gets used.

    This is the same row the spool form's colour picker reads, and it hands
    both columns to a spool a user adds by hand; taking only the name here is
    what made an RFID roll render differently from a hand-added one.
    """
    db_session.add(
        ColorCatalogEntry(
            manufacturer="Bambu Lab",
            color_name="Dawn Radiance",
            hex_color="#FF0000",
            material="PLA Basic",
            extra_colors="00ff00,0000ff",
            effect_type="marble",
            is_default=True,
        )
    )
    await db_session.flush()

    spool = await create_spool_from_tray(
        db_session,
        {**SAMPLE_TRAY, "tray_color": "FF0000FF"},
    )

    # Subtype "Basic" names no effect, so the catalogue is the only source.
    assert spool.subtype == "Basic"
    assert spool.effect_type == "marble"
    assert spool.extra_colors == "00ff00,0000ff"


@pytest.mark.asyncio
async def test_create_spool_from_tray_leaves_a_plain_subtype_alone(db_session):
    """Basic, Tough, CF and the rest name no effect and must not invent one."""
    spool = await create_spool_from_tray(db_session, SAMPLE_TRAY)

    assert spool.subtype == "Basic"
    assert spool.effect_type is None
    assert spool.extra_colors is None


@pytest.mark.asyncio
async def test_create_spool_from_tray_reads_silk_plus_as_silk(db_session):
    """Silk+ is the Silk finish with a plus on the product name."""
    spool = await create_spool_from_tray(
        db_session,
        {**SAMPLE_TRAY, "tray_sub_brands": "PLA Silk+"},
    )

    assert spool.subtype == "Silk+"
    assert spool.effect_type == "silk"


@pytest.mark.asyncio
async def test_create_spool_from_tray_reads_a_gradient_roll_as_a_gradient(db_session):
    """The M*/T* upgrade already rewrites the subtype; the effect follows it."""
    spool = await create_spool_from_tray(
        db_session,
        {**SAMPLE_TRAY, "tray_id_name": "A00-M0"},
    )

    assert spool.subtype == "Gradient"
    assert spool.effect_type == "gradient"


# -- get_spool_by_tag -------------------------------------------------------


@pytest.mark.asyncio
async def test_get_spool_by_tag_by_uuid(db_session):
    """Look up a spool by tray_uuid."""
    spool = Spool(
        material="PLA",
        tray_uuid="AABBCCDD11223344AABBCCDD11223344",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    found = await get_spool_by_tag(db_session, "", "AABBCCDD11223344AABBCCDD11223344")
    assert found is not None
    assert found.id == spool.id


@pytest.mark.asyncio
async def test_get_spool_by_tag_by_uid(db_session):
    """Fall back to tag_uid when tray_uuid doesn't match."""
    spool = Spool(
        material="PETG",
        tag_uid="1122334455667788",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    found = await get_spool_by_tag(db_session, "1122334455667788", "")
    assert found is not None
    assert found.id == spool.id


@pytest.mark.asyncio
async def test_get_spool_by_tag_skips_archived(db_session):
    """Archived spools are not returned."""
    from datetime import datetime

    spool = Spool(
        material="PLA",
        tray_uuid="AABBCCDD11223344AABBCCDD11223344",
        label_weight=1000,
        core_weight=250,
        archived_at=datetime.now(),
    )
    db_session.add(spool)
    await db_session.commit()

    found = await get_spool_by_tag(db_session, "", "AABBCCDD11223344AABBCCDD11223344")
    assert found is None


@pytest.mark.asyncio
async def test_get_spool_by_tag_relationships_loaded(db_session):
    """Both k_profiles and assignments must be eagerly loaded.

    Regression test for #612 — without selectinload(Spool.assignments),
    accessing spool.assignments after get_spool_by_tag triggers a lazy load
    in async context → greenlet_spawn error.
    """
    spool = Spool(
        material="PLA",
        tray_uuid="AABBCCDD11223344AABBCCDD11223344",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()
    # Expire to clear in-session state — forces selectinload to actually load
    db_session.expire(spool)

    found = await get_spool_by_tag(db_session, "", "AABBCCDD11223344AABBCCDD11223344")
    assert found is not None
    assert _relationship_is_loaded(found, "k_profiles"), "k_profiles not eagerly loaded"
    assert _relationship_is_loaded(found, "assignments"), "assignments not eagerly loaded"


@pytest.mark.asyncio
async def test_get_spool_by_tag_returns_none_for_zeros(db_session):
    """Zero-value tags return None."""
    found = await get_spool_by_tag(db_session, "0000000000000000", "00000000000000000000000000000000")
    assert found is None


@pytest.mark.asyncio
async def test_get_spool_by_tag_first_char_variance_same_length(db_session):
    """Match spool when scanned tag differs only in first character.

    Handles case where same physical tag reports different first bytes
    across different readers (e.g., "A45012F" stored, "B45012F" scanned).
    Both tags have same length and differ only in first char.
    """
    spool = Spool(
        material="PLA",
        tag_uid="A4501234CCDDEE88",  # First tag variant
        label_weight=1000,
        core_weight=250,
    )
    spool.k_profiles = []
    spool.assignments = []
    db_session.add(spool)
    await db_session.commit()

    # Scan with different first character — should still match
    found = await get_spool_by_tag(db_session, "B4501234CCDDEE88", "")
    assert found is not None
    assert found.id == spool.id


@pytest.mark.asyncio
async def test_get_spool_by_tag_first_char_variance_short_uid(db_session):
    """Match spool when 8-char scanned tag differs only in first character.

    Handles short UID (8 char) from 4-byte readers with first-char variance.
    The stored tag is longer (16 char), but the first 8 chars of the stored tag
    should match the scanned 8-char UID with first-char tolerance.
    """
    spool = Spool(
        material="PLA",
        tag_uid="A4501234CCDDEE88",  # 16-char stored tag
        label_weight=1000,
        core_weight=250,
    )
    spool.k_profiles = []
    spool.assignments = []
    db_session.add(spool)
    await db_session.commit()

    # Scan with 8-char short UID whose first char differs but remaining 7 match
    # the first 8 chars of the stored tag: stored[:8] = "A4501234",
    # scanned = "B4501234" → first-char variance on short UID
    found = await get_spool_by_tag(db_session, "B4501234", "")
    assert found is not None
    assert found.id == spool.id


@pytest.mark.asyncio
async def test_get_spool_by_tag_short_uid_exact_match_preferred(db_session):
    """Prefer exact match over first-char variance match."""
    # Spool with exact 8-char UID match
    spool_exact = Spool(
        material="PLA",
        tag_uid="B4501234",
        label_weight=1000,
        core_weight=250,
    )
    spool_exact.k_profiles = []
    spool_exact.assignments = []
    db_session.add(spool_exact)

    # Spool that would match via first-char variance
    spool_variance = Spool(
        material="PETG",
        tag_uid="A4501234",
        label_weight=1000,
        core_weight=250,
    )
    spool_variance.k_profiles = []
    spool_variance.assignments = []
    db_session.add(spool_variance)
    await db_session.commit()

    # Exact match should win over variance match
    found = await get_spool_by_tag(db_session, "B4501234", "")
    assert found is not None
    assert found.id == spool_exact.id


@pytest.mark.asyncio
async def test_get_spool_by_tag_no_false_positive_different_suffix(db_session):
    """Don't match tags with different suffixes just because first char varies."""
    spool = Spool(
        material="PLA",
        tag_uid="AABBCCDD11223344",
        label_weight=1000,
        core_weight=250,
    )
    spool.k_profiles = []
    spool.assignments = []
    db_session.add(spool)
    await db_session.commit()

    # Scan with different suffix (only first char is same) — should NOT match
    found = await get_spool_by_tag(db_session, "AABBCCDD11223355", "")
    assert found is None, "Should not match when suffix differs"


# -- get_spool_by_tag: cascade level 1 links (#3258) ------------------------
#
# SpoolBuddy daemons before #3258 read only cascade level 1 and reported the
# NTAG 04ECE673D32A81 as 8804ECE6 (cascade tag 88 + its first three bytes).

NTAG_UID = "04ECE673D32A81"
NTAG_LEVEL1 = "8804ECE6"


async def _add_spool(db_session, tag_uid: str, archived: bool = False) -> int:
    from datetime import datetime

    spool = Spool(
        material="PLA",
        tag_uid=tag_uid,
        label_weight=1000,
        core_weight=250,
        archived_at=datetime.now() if archived else None,
    )
    db_session.add(spool)
    await db_session.commit()
    return spool.id


async def _stored_tag_uid(db_session, spool_id: int) -> str | None:
    db_session.expire_all()
    return (await db_session.execute(select(Spool.tag_uid).where(Spool.id == spool_id))).scalar_one()


@pytest.mark.asyncio
async def test_get_spool_by_tag_full_uid_rewrites_cascade_level_1_link(db_session):
    """A full read finds the spool linked by a level-1 read and stores the full UID."""
    spool_id = await _add_spool(db_session, NTAG_LEVEL1)

    found = await get_spool_by_tag(db_session, NTAG_UID, "")
    await db_session.commit()

    assert found is not None
    assert found.id == spool_id
    assert await _stored_tag_uid(db_session, spool_id) == NTAG_UID
    # The next read is an exact match.
    assert (await get_spool_by_tag(db_session, NTAG_UID, "")).id == spool_id


@pytest.mark.asyncio
async def test_get_spool_by_tag_full_uid_two_cascade_level_1_links_no_match(db_session):
    """Two spools linked as 8804ECE6 may hold two different tags: no guess, nothing rewritten."""
    first_id = await _add_spool(db_session, NTAG_LEVEL1)
    second_id = await _add_spool(db_session, NTAG_LEVEL1)

    found = await get_spool_by_tag(db_session, NTAG_UID, "")
    await db_session.commit()

    assert found is None
    assert await _stored_tag_uid(db_session, first_id) == NTAG_LEVEL1
    assert await _stored_tag_uid(db_session, second_id) == NTAG_LEVEL1


@pytest.mark.asyncio
async def test_get_spool_by_tag_full_uid_exact_match_wins_over_cascade_level_1_link(db_session):
    exact_id = await _add_spool(db_session, NTAG_UID)
    linked_id = await _add_spool(db_session, NTAG_LEVEL1)

    found = await get_spool_by_tag(db_session, NTAG_UID, "")
    await db_session.commit()

    assert found.id == exact_id
    assert await _stored_tag_uid(db_session, linked_id) == NTAG_LEVEL1


@pytest.mark.asyncio
async def test_get_spool_by_tag_cascade_level_1_skips_archived(db_session):
    """An archived spool with the same link neither matches nor makes the match ambiguous."""
    archived_id = await _add_spool(db_session, NTAG_LEVEL1, archived=True)
    active_id = await _add_spool(db_session, NTAG_LEVEL1)

    found = await get_spool_by_tag(db_session, NTAG_UID, "")
    await db_session.commit()

    assert found.id == active_id
    assert await _stored_tag_uid(db_session, archived_id) == NTAG_LEVEL1


@pytest.mark.asyncio
async def test_get_spool_by_tag_ten_byte_uid_rewrites_cascade_level_1_link(db_session):
    spool_id = await _add_spool(db_session, "88041122")

    found = await get_spool_by_tag(db_session, "04112233445566778899", "")
    await db_session.commit()

    assert found.id == spool_id
    # tag_uid keeps the last 16 hex characters, as every lookup normalizes it.
    assert await _stored_tag_uid(db_session, spool_id) == "2233445566778899"
    assert (await get_spool_by_tag(db_session, "04112233445566778899", "")).id == spool_id


@pytest.mark.asyncio
async def test_get_spool_by_tag_cascade_level_1_read_finds_full_uid(db_session):
    """A daemon not updated yet still finds a spool linked by the full UID."""
    spool_id = await _add_spool(db_session, NTAG_UID)

    found = await get_spool_by_tag(db_session, NTAG_LEVEL1, "")
    await db_session.commit()

    assert found.id == spool_id
    assert await _stored_tag_uid(db_session, spool_id) == NTAG_UID


@pytest.mark.asyncio
async def test_get_spool_by_tag_cascade_level_1_read_with_its_sak_finds_full_uid(db_session):
    """An old daemon reports the SAK of level 1, which says the UID goes on."""
    spool_id = await _add_spool(db_session, NTAG_UID)

    found = await get_spool_by_tag(db_session, NTAG_LEVEL1, "", sak=0x04)

    assert found.id == spool_id


@pytest.mark.asyncio
async def test_get_spool_by_tag_complete_uid_beginning_with_88_is_no_level_1_read(db_session):
    """A 4-byte UID that begins with 88 (a non-ISO clone card) ended there: no fallback."""
    await _add_spool(db_session, NTAG_UID)

    assert await get_spool_by_tag(db_session, NTAG_LEVEL1, "", sak=0x08) is None


@pytest.mark.asyncio
async def test_get_spool_by_tag_cascade_level_1_read_two_full_uids_no_match(db_session):
    """Two stored 7-byte UIDs beginning with the same three bytes: no guess."""
    await _add_spool(db_session, NTAG_UID)
    await _add_spool(db_session, "04ECE6AABBCCDD")

    assert await get_spool_by_tag(db_session, NTAG_LEVEL1, "") is None


@pytest.mark.asyncio
async def test_get_spool_by_tag_cascade_level_1_read_ignores_other_uid_lengths(db_session):
    """Only a stored 7-byte UID can be what a level-1 read begins."""
    await _add_spool(db_session, "04ECE673D32A8100")

    assert await get_spool_by_tag(db_session, NTAG_LEVEL1, "") is None


@pytest.mark.asyncio
async def test_get_spool_by_tag_four_byte_uid_ignores_cascade_level_1_links(db_session):
    await _add_spool(db_session, "8804ECE6")

    assert await get_spool_by_tag(db_session, "04ECE673", "") is None


# -- auto_assign_spool (SpoolAssignment creation) ---------------------------


@pytest.mark.asyncio
async def test_auto_assign_creates_assignment(db_session, printer_factory):
    """auto_assign_spool creates a SpoolAssignment for the given slot."""
    from unittest.mock import MagicMock

    printer = await printer_factory()
    spool = await create_spool_from_tray(db_session, SAMPLE_TRAY)
    await db_session.commit()

    mock_pm = MagicMock()
    mock_pm.get_status.return_value = None
    mock_pm.get_client.return_value = None

    assignment = await auto_assign_spool(
        printer_id=printer.id,
        ams_id=0,
        tray_id=2,
        spool=spool,
        printer_manager=mock_pm,
        db=db_session,
    )
    await db_session.commit()

    assert assignment.spool_id == spool.id
    assert assignment.printer_id == printer.id
    assert assignment.ams_id == 0
    assert assignment.tray_id == 2


@pytest.mark.asyncio
async def test_auto_assign_replaces_existing(db_session, printer_factory):
    """auto_assign_spool removes old assignment for the same slot."""
    from unittest.mock import MagicMock

    from sqlalchemy import select

    printer = await printer_factory()

    # Create two spools
    spool1 = Spool(material="PLA", label_weight=1000, core_weight=250)
    spool1.k_profiles = []
    spool1.assignments = []
    db_session.add(spool1)
    await db_session.flush()

    spool2 = Spool(material="PETG", label_weight=1000, core_weight=250)
    spool2.k_profiles = []
    spool2.assignments = []
    db_session.add(spool2)
    await db_session.flush()

    mock_pm = MagicMock()
    mock_pm.get_status.return_value = None
    mock_pm.get_client.return_value = None

    # Assign spool1 to slot
    await auto_assign_spool(printer.id, 0, 0, spool1, mock_pm, db_session)
    await db_session.commit()

    # Assign spool2 to same slot — should replace
    await auto_assign_spool(printer.id, 0, 0, spool2, mock_pm, db_session)
    await db_session.commit()

    result = await db_session.execute(
        select(SpoolAssignment).where(
            SpoolAssignment.printer_id == printer.id,
            SpoolAssignment.ams_id == 0,
            SpoolAssignment.tray_id == 0,
        )
    )
    assignments = result.scalars().all()
    assert len(assignments) == 1
    assert assignments[0].spool_id == spool2.id


@pytest.mark.asyncio
async def test_auto_assign_no_greenlet_error_new_spool(db_session, printer_factory):
    """Creating a SpoolAssignment for a newly created spool must not trigger
    a lazy load on spool.assignments (greenlet_spawn error).

    Regression test for #612: db.add(SpoolAssignment) resolves
    back_populates synchronously. If spool.assignments is uninitialized,
    SQLAlchemy attempts a lazy load outside the async greenlet.
    """
    from unittest.mock import MagicMock

    printer = await printer_factory()
    spool = await create_spool_from_tray(db_session, SAMPLE_TRAY)
    # Don't commit yet — keep spool in same session state as production flow

    mock_pm = MagicMock()
    mock_pm.get_status.return_value = None
    mock_pm.get_client.return_value = None

    # This must NOT raise MissingGreenlet / greenlet_spawn error
    assignment = await auto_assign_spool(
        printer_id=printer.id,
        ams_id=0,
        tray_id=0,
        spool=spool,
        printer_manager=mock_pm,
        db=db_session,
    )
    await db_session.commit()

    assert assignment is not None
    assert assignment.spool_id == spool.id


@pytest.mark.asyncio
async def test_auto_assign_no_greenlet_error_existing_spool(db_session, printer_factory):
    """Creating a SpoolAssignment for an existing spool (from get_spool_by_tag)
    must not trigger a lazy load on spool.assignments.

    Regression test for #612.
    """
    from unittest.mock import MagicMock

    printer = await printer_factory()

    # Create spool directly (simulating one that was created in a previous session)
    spool = Spool(
        material="PLA",
        tray_uuid="AABBCCDD11223344AABBCCDD11223344",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()
    # Expire to clear in-session state — simulates fresh query
    db_session.expire(spool)

    # Look up via get_spool_by_tag (must eagerly load relationships)
    found = await get_spool_by_tag(db_session, "", "AABBCCDD11223344AABBCCDD11223344")
    assert found is not None

    mock_pm = MagicMock()
    mock_pm.get_status.return_value = None
    mock_pm.get_client.return_value = None

    # This must NOT raise MissingGreenlet / greenlet_spawn error
    assignment = await auto_assign_spool(
        printer_id=printer.id,
        ams_id=0,
        tray_id=0,
        spool=found,
        printer_manager=mock_pm,
        db=db_session,
    )
    await db_session.commit()

    assert assignment is not None
    assert assignment.spool_id == found.id


# -- find_matching_untagged_spool -------------------------------------------


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_exact_match(db_session):
    """Finds an untagged spool with matching material, subtype, and color."""
    spool = Spool(
        material="PLA",
        subtype="Basic",
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is not None
    assert found.id == spool.id


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_skips_tagged(db_session):
    """Spools that already have a tag_uid are not matched."""
    spool = Spool(
        material="PLA",
        subtype="Basic",
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
        tag_uid="1122334455667788",
    )
    db_session.add(spool)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is None


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_skips_uuid_tagged(db_session):
    """Spools that already have a tray_uuid are not matched."""
    spool = Spool(
        material="PLA",
        subtype="Basic",
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
        tray_uuid="AABBCCDD11223344AABBCCDD11223344",
    )
    db_session.add(spool)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is None


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_skips_archived(db_session):
    """Archived spools are not matched."""
    from datetime import datetime

    spool = Spool(
        material="PLA",
        subtype="Basic",
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
        archived_at=datetime.now(),
    )
    db_session.add(spool)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is None


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_wrong_material(db_session):
    """Material mismatch returns None."""
    spool = Spool(
        material="PETG",
        subtype="Basic",
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is None


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_wrong_color(db_session):
    """Color (rgba) mismatch returns None."""
    spool = Spool(
        material="PLA",
        subtype="Basic",
        rgba="FF0000FF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is None


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_wrong_subtype(db_session):
    """Subtype mismatch returns None (PLA Matte vs PLA Basic)."""
    spool = Spool(
        material="PLA",
        subtype="Matte",
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is None


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_fifo(db_session):
    """When multiple match, returns the oldest (FIFO)."""
    import asyncio

    spool_old = Spool(
        material="PLA",
        subtype="Basic",
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool_old)
    await db_session.flush()

    # Small delay to ensure different created_at
    await asyncio.sleep(0.05)

    spool_new = Spool(
        material="PLA",
        subtype="Basic",
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool_new)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is not None
    assert found.id == spool_old.id


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_case_insensitive(db_session):
    """Matching is case-insensitive for material and rgba."""
    spool = Spool(
        material="pla",
        subtype="basic",
        rgba="ffffffff",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is not None
    assert found.id == spool.id


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_no_subtype(db_session):
    """Tray without subtype matches spool without subtype."""
    tray = {**SAMPLE_TRAY, "tray_sub_brands": "PLA", "tray_type": "PLA"}
    spool = Spool(
        material="PLA",
        subtype=None,
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, tray)
    assert found is not None
    assert found.id == spool.id


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_relationships_loaded(db_session):
    """Matched spool has k_profiles and assignments eagerly loaded."""
    spool = Spool(
        material="PLA",
        subtype="Basic",
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()
    db_session.expire(spool)

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is not None
    assert _relationship_is_loaded(found, "k_profiles")
    assert _relationship_is_loaded(found, "assignments")


# -- find_matching_untagged_spool: #918 regressions ------------------------


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_null_subtype_fallback(db_session):
    """#918: Quick-Add spool (subtype=NULL) matches when AMS reports a subtype.

    The form's Quick-Add mode only requires `material`, so bulk-logged spools
    have subtype=NULL. Before the fix, the strict `subtype = 'Basic'` filter
    excluded these rows and the system created duplicates on first AMS read.
    """
    spool = Spool(
        material="PLA",
        subtype=None,  # Quick-Add bulk entry
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    # Tray reports "PLA Basic" → subtype parsed as "Basic"
    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is not None
    assert found.id == spool.id


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_prefers_exact_subtype_over_null(db_session):
    """#918: When both an exact-subtype and a NULL-subtype row match, exact wins.

    The NULL fallback exists only as a backstop for Quick-Add bulk-logged
    spools — if the user did the work to record subtype="Basic", it must
    take precedence over a vague "PLA" record, even if the latter is older.
    """
    import asyncio

    null_spool = Spool(
        material="PLA",
        subtype=None,  # Older but vague — should NOT win
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(null_spool)
    await db_session.flush()

    await asyncio.sleep(0.05)

    exact_spool = Spool(
        material="PLA",
        subtype="Basic",  # Newer but specific — should win
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(exact_spool)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is not None
    assert found.id == exact_spool.id


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_rejects_non_bambu_brand(db_session):
    """#918: A same-color non-Bambu spool must NOT attract a Bambu UUID.

    Without the brand filter, a Polymaker untagged spool of matching
    material/color would silently acquire a Bambu RFID UUID, leaving the
    user with brand="Polymaker" but a Bambu Lab tray UUID — corrupt data.
    """
    spool = Spool(
        material="PLA",
        subtype="Basic",
        rgba="FFFFFFFF",
        brand="Polymaker",  # NOT Bambu — must be rejected
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is None


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_accepts_null_brand(db_session):
    """#918: Quick-Add spools with brand=NULL still match a Bambu RFID read.

    Quick-Add doesn't require brand, so a user bulk-logging Bambu spools may
    leave it empty. The matcher allows NULL brand because the alternative
    (forcing every Quick-Add spool to be tagged "Bambu") is the exact
    friction the auto-matcher exists to remove.
    """
    spool = Spool(
        material="PLA",
        subtype="Basic",
        rgba="FFFFFFFF",
        brand=None,  # Quick-Add left brand blank
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is not None
    assert found.id == spool.id


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_accepts_bambu_brand_variants(db_session):
    """#918: Both 'Bambu' (form dropdown) and 'Bambu Lab' (catalog) match.

    DEFAULT_BRANDS in the form lists 'Bambu'; the catalog uses 'Bambu Lab'.
    Users can pick either. The fuzzy %bambu% LIKE handles both, plus
    'BambuLab', 'bambu lab', etc.
    """
    for brand_value in ("Bambu", "Bambu Lab", "BambuLab", "bambu lab"):
        spool = Spool(
            material="PLA",
            subtype="Basic",
            rgba="FFFFFFFF",
            brand=brand_value,
            label_weight=1000,
            core_weight=250,
        )
        db_session.add(spool)
        await db_session.commit()

        found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
        assert found is not None, f"brand={brand_value!r} should match"
        assert found.id == spool.id

        # Clean up so the next iteration starts fresh.
        await db_session.delete(spool)
        await db_session.commit()


@pytest.mark.asyncio
async def test_find_matching_untagged_spool_null_subtype_with_null_brand(db_session):
    """#918: Pure Quick-Add row (brand=NULL, subtype=NULL) matches.

    This is the exact scenario from Arn0uDz's report: 20 spools logged via
    Quick Add, then placed in the AMS one at a time. Before the fix every
    insertion duplicated; after the fix the first matching row is reused.
    """
    spool = Spool(
        material="PLA",
        subtype=None,
        rgba="FFFFFFFF",
        brand=None,
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    found = await find_matching_untagged_spool(db_session, SAMPLE_TRAY)
    assert found is not None
    assert found.id == spool.id


# -- link_tag_to_inventory_spool -------------------------------------------


@pytest.mark.asyncio
async def test_link_tag_to_inventory_spool(db_session):
    """Links RFID tag data to an existing spool."""
    spool = Spool(
        material="PLA",
        subtype="Basic",
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.flush()

    await link_tag_to_inventory_spool(db_session, spool, SAMPLE_TRAY)
    await db_session.commit()

    assert spool.tag_uid == "AABBCCDD11223344"
    assert spool.tray_uuid == "AABBCCDD11223344AABBCCDD11223344"
    assert spool.data_origin == "rfid_linked"
    assert spool.tag_type == "bambulab"
    assert spool.slicer_filament == "GFL99"


@pytest.mark.asyncio
async def test_link_tag_preserves_existing_slicer_filament(db_session):
    """Does not overwrite an existing slicer_filament preset."""
    spool = Spool(
        material="PLA",
        subtype="Basic",
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
        slicer_filament="CUSTOM01",
        slicer_filament_name="My Custom PLA",
    )
    db_session.add(spool)
    await db_session.flush()

    await link_tag_to_inventory_spool(db_session, spool, SAMPLE_TRAY)
    await db_session.commit()

    assert spool.slicer_filament == "CUSTOM01"
    assert spool.slicer_filament_name == "My Custom PLA"


# -- gradient / multi-color subtype detection --------------------------------


@pytest.mark.asyncio
async def test_create_spool_gradient_from_tray_id_name(db_session):
    """PLA Basic with M* color code → subtype='Gradient'."""
    tray = {
        **SAMPLE_TRAY,
        "tray_sub_brands": "PLA Basic",
        "tray_id_name": "A00-M2",  # Ocean to Meadow
    }
    spool = await create_spool_from_tray(db_session, tray)
    assert spool.material == "PLA"
    assert spool.subtype == "Gradient"


@pytest.mark.asyncio
async def test_create_spool_dual_color_from_tray_id_name(db_session):
    """PLA Silk with A05-M* color code → subtype='Dual Color'."""
    tray = {
        **SAMPLE_TRAY,
        "tray_sub_brands": "PLA Silk",
        "tray_id_name": "A05-M1",  # South Beach
    }
    spool = await create_spool_from_tray(db_session, tray)
    assert spool.material == "PLA"
    assert spool.subtype == "Dual Color"


@pytest.mark.asyncio
async def test_create_spool_tri_color_from_tray_id_name(db_session):
    """PLA Silk with A05-T* color code → subtype='Tri Color'."""
    tray = {
        **SAMPLE_TRAY,
        "tray_sub_brands": "PLA Silk",
        "tray_id_name": "A05-T3",  # Neon City
    }
    spool = await create_spool_from_tray(db_session, tray)
    assert spool.material == "PLA"
    assert spool.subtype == "Tri Color"


@pytest.mark.asyncio
async def test_create_spool_silk_plus_subtype(db_session):
    """PLA Silk+ preserves 'Silk+' subtype (no gradient override)."""
    tray = {
        **SAMPLE_TRAY,
        "tray_sub_brands": "PLA Silk+",
        "tray_id_name": "A06-D0",  # Titan Gray — D code, not M/T
    }
    spool = await create_spool_from_tray(db_session, tray)
    assert spool.material == "PLA"
    assert spool.subtype == "Silk+"


@pytest.mark.asyncio
async def test_create_spool_standard_not_affected(db_session):
    """Standard filaments with D/K/etc codes are not affected."""
    tray = {
        **SAMPLE_TRAY,
        "tray_sub_brands": "PLA Basic",
        "tray_id_name": "A00-D3",  # Dark Gray
    }
    spool = await create_spool_from_tray(db_session, tray)
    assert spool.material == "PLA"
    assert spool.subtype == "Basic"


# -- color resolution (#857) -------------------------------------------------


@pytest.mark.asyncio
async def test_color_resolves_from_catalog_not_suffix_fallback(db_session):
    """Regression for #857 — A17-R1 (PLA Translucent Cherry Pink) must NOT resolve
    to 'Scarlet Red' just because 'R1' also appears in PLA Matte.

    The old resolver fell back to a suffix lookup table when the exact tray_id_name
    wasn't mapped, which produced wrong names across material families. Cross-family
    suffix codes are not globally unique, so only the catalog hex lookup is safe.
    """
    # Seed the catalog with the entry that the Cherry Pink hex should hit.
    db_session.add(
        ColorCatalogEntry(
            manufacturer="Bambu Lab",
            color_name="Cherry Pink",
            hex_color="#F5B6CD",
            material="PLA Translucent",
            is_default=True,
        )
    )
    await db_session.flush()

    tray = {
        **SAMPLE_TRAY,
        "tray_type": "PLA",
        "tray_sub_brands": "PLA Translucent",
        "tray_color": "F5B6CDFF",
        "tray_id_name": "A17-R1",
    }
    spool = await create_spool_from_tray(db_session, tray)
    assert spool.color_name == "Cherry Pink"


@pytest.mark.asyncio
async def test_color_name_is_none_when_catalog_miss_and_code_unreadable(db_session):
    """When the hex isn't in the catalog and tray_id_name is a code ('X##-Y#'),
    color_name must stay None rather than falling through to a wrong suffix match.
    A missing name is preferable to a confidently-wrong one.
    """
    tray = {
        **SAMPLE_TRAY,
        "tray_type": "PLA",
        "tray_sub_brands": "PLA Translucent",
        "tray_color": "F5B6CDFF",  # not seeded
        "tray_id_name": "A17-R1",
    }
    spool = await create_spool_from_tray(db_session, tray)
    assert spool.color_name is None


@pytest.mark.asyncio
async def test_ivory_white_pla_matte_resolves_to_ivory_not_jade(db_session):
    """Regression for #1227 — #FFFFFF is shared by Jade White (PLA Basic),
    Ivory White (PLA Matte), and White (PLA Silk) in the Bambu catalog. The
    matcher must filter by `tray_sub_brands` so a new Ivory White PLA Matte
    roll doesn't auto-name as Jade White just because PLA Basic was inserted
    first.
    """
    # Seed in the order from catalog_defaults.py — PLA Basic first.
    db_session.add(
        ColorCatalogEntry(
            manufacturer="Bambu Lab",
            color_name="Jade White",
            hex_color="#FFFFFF",
            material="PLA Basic",
            is_default=True,
        )
    )
    db_session.add(
        ColorCatalogEntry(
            manufacturer="Bambu Lab",
            color_name="Ivory White",
            hex_color="#FFFFFF",
            material="PLA Matte",
            is_default=True,
        )
    )
    await db_session.flush()

    tray = {
        **SAMPLE_TRAY,
        "tray_type": "PLA",
        "tray_sub_brands": "PLA Matte",
        "tray_color": "FFFFFFFF",
        "tray_id_name": "A01-W1",
    }
    spool = await create_spool_from_tray(db_session, tray)
    assert spool.color_name == "Ivory White", (
        "PLA Matte White must resolve to 'Ivory White', not the PLA Basic 'Jade White' that shares the same hex"
    )


@pytest.mark.asyncio
async def test_pla_silk_white_resolves_to_white_not_jade(db_session):
    """Same shared-hex bug as #1227 but for the third collision: PLA Silk
    White at #FFFFFF must not get the PLA Basic 'Jade White' name either.
    """
    db_session.add(
        ColorCatalogEntry(
            manufacturer="Bambu Lab",
            color_name="Jade White",
            hex_color="#FFFFFF",
            material="PLA Basic",
            is_default=True,
        )
    )
    db_session.add(
        ColorCatalogEntry(
            manufacturer="Bambu Lab",
            color_name="White",
            hex_color="#FFFFFF",
            material="PLA Silk",
            is_default=True,
        )
    )
    await db_session.flush()

    tray = {
        **SAMPLE_TRAY,
        "tray_type": "PLA",
        "tray_sub_brands": "PLA Silk",
        "tray_color": "FFFFFFFF",
        "tray_id_name": "A05-W0",
    }
    spool = await create_spool_from_tray(db_session, tray)
    assert spool.color_name == "White"


@pytest.mark.asyncio
async def test_jade_white_pla_basic_still_resolves_correctly(db_session):
    """Happy-path regression guard for #1227: the PLA Basic Jade White case
    that worked before the fix must still work after it. Catalog has all
    three #FFFFFF entries; the PLA Basic spool must still get 'Jade White'.
    """
    for color_name, material in [
        ("Jade White", "PLA Basic"),
        ("Ivory White", "PLA Matte"),
        ("White", "PLA Silk"),
    ]:
        db_session.add(
            ColorCatalogEntry(
                manufacturer="Bambu Lab",
                color_name=color_name,
                hex_color="#FFFFFF",
                material=material,
                is_default=True,
            )
        )
    await db_session.flush()

    tray = {
        **SAMPLE_TRAY,
        "tray_type": "PLA",
        "tray_sub_brands": "PLA Basic",
        "tray_color": "FFFFFFFF",
        "tray_id_name": "A00-W0",
    }
    spool = await create_spool_from_tray(db_session, tray)
    assert spool.color_name == "Jade White"


@pytest.mark.asyncio
async def test_unknown_material_falls_back_to_hex_only_lookup(db_session):
    """When `tray_sub_brands` is empty (third-party spool / OpenTag tag without
    a Bambu material variant), the material filter is dropped and the lookup
    falls back to hex-only. The deterministic ORDER BY keeps the result
    reproducible across SQLite/PostgreSQL.
    """
    db_session.add(
        ColorCatalogEntry(
            manufacturer="Bambu Lab",
            color_name="Jade White",
            hex_color="#FFFFFF",
            material="PLA Basic",
            is_default=True,
        )
    )
    db_session.add(
        ColorCatalogEntry(
            manufacturer="Bambu Lab",
            color_name="Ivory White",
            hex_color="#FFFFFF",
            material="PLA Matte",
            is_default=True,
        )
    )
    await db_session.flush()

    tray = {
        **SAMPLE_TRAY,
        "tray_type": "PLA",
        "tray_sub_brands": "",  # third-party tag, no material variant
        "tray_color": "FFFFFFFF",
        "tray_id_name": "",
    }
    spool = await create_spool_from_tray(db_session, tray)
    # Either is acceptable so long as the result is deterministic; the first-
    # inserted row (Jade White) wins via ORDER BY id.
    assert spool.color_name == "Jade White"


@pytest.mark.asyncio
async def test_color_name_falls_back_to_readable_tray_id_name(db_session):
    """If tray_id_name is a human-readable label (no code pattern), use it when the
    catalog has no entry for the hex. Preserves behavior for third-party spools whose
    firmware puts a readable string in tray_id_name instead of a Bambu code.
    """
    tray = {
        **SAMPLE_TRAY,
        "tray_color": "123456FF",  # not in catalog
        "tray_id_name": "Custom Purple",  # no '-', readable
    }
    spool = await create_spool_from_tray(db_session, tray)
    assert spool.color_name == "Custom Purple"


@pytest.mark.asyncio
async def test_find_matching_untagged_gradient_spool(db_session):
    """find_matching_untagged_spool matches gradient subtype from tray_id_name."""
    spool = Spool(
        material="PLA",
        subtype="Gradient",
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    tray = {
        **SAMPLE_TRAY,
        "tray_sub_brands": "PLA Basic",
        "tray_id_name": "A00-M2",
    }
    found = await find_matching_untagged_spool(db_session, tray)
    assert found is not None
    assert found.id == spool.id


@pytest.mark.asyncio
async def test_find_matching_untagged_gradient_no_match_basic(db_session):
    """A 'Basic' spool does NOT match a Gradient tray (different subtype)."""
    spool = Spool(
        material="PLA",
        subtype="Basic",
        rgba="FFFFFFFF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
    )
    db_session.add(spool)
    await db_session.commit()

    tray = {
        **SAMPLE_TRAY,
        "tray_sub_brands": "PLA Basic",
        "tray_id_name": "A00-M2",  # Gradient
    }
    found = await find_matching_untagged_spool(db_session, tray)
    assert found is None


# -- core weight catalog lookup (#2909) --------------------------------------


async def _seed_bambu_spool_catalog(db_session):
    """Seed the three Bambu Lab rows in DEFAULT_SPOOL_CATALOG order.

    High Temp is inserted first on purpose: that is the row the old prefix query
    returned, so any test that expects 250 here would have failed before the fix.
    """
    for name, weight in (
        ("Bambu Lab - Plastic High Temp", 216),
        ("Bambu Lab - Plastic Low Temp", 250),
        ("Bambu Lab - Plastic White", 253),
    ):
        db_session.add(SpoolCatalogEntry(name=name, weight=weight, is_default=True))
    await db_session.flush()


@pytest.mark.asyncio
async def test_core_weight_matches_low_temp_row_not_first_bambu_row(db_session):
    """Regression for #2909 — the lookup must select 'Bambu Lab - Plastic Low Temp'
    by name, not take whichever 'Bambu Lab%' row the database returns first.

    Before the fix this asserted 216 (High Temp), because the query had neither a
    matching step nor an ORDER BY. core_weight is the tare in SpoolBuddy's weigh
    flow, so the 34 g error propagated into every scale weighing of an RFID-created
    spool.
    """
    await _seed_bambu_spool_catalog(db_session)

    spool = await create_spool_from_tray(db_session, SAMPLE_TRAY)

    assert spool.core_weight == 250


@pytest.mark.asyncio
async def test_core_weight_records_the_catalog_row_it_used(db_session):
    """core_weight_catalog_id records which catalog row supplied the weight.

    The RFID path never set it, and the spool form does not leave that blank: it
    auto-selects whenever exactly one catalog row matches the weight, and shows
    the first matching row's name otherwise. So an arbitrary tare was displayed
    as a named row and written back as that row's id on the next save of any
    field -- a wrong number laundered into what reads like a deliberate pick.
    Naming the row here is what stops the form having to infer it.
    """
    await _seed_bambu_spool_catalog(db_session)

    spool = await create_spool_from_tray(db_session, SAMPLE_TRAY)

    low_temp = (
        await db_session.execute(
            select(SpoolCatalogEntry).where(SpoolCatalogEntry.name == "Bambu Lab - Plastic Low Temp")
        )
    ).scalar_one()
    assert spool.core_weight_catalog_id == low_temp.id


@pytest.mark.asyncio
async def test_core_weight_honours_a_user_edited_catalog_row(db_session):
    """The catalog is user-editable, and someone who has weighed their own empty
    spool should get their number rather than the shipped default.
    """
    await _seed_bambu_spool_catalog(db_session)
    row = (
        await db_session.execute(
            select(SpoolCatalogEntry).where(SpoolCatalogEntry.name == "Bambu Lab - Plastic Low Temp")
        )
    ).scalar_one()
    row.weight = 244
    await db_session.flush()

    spool = await create_spool_from_tray(db_session, SAMPLE_TRAY)

    assert spool.core_weight == 244
    assert spool.core_weight_catalog_id == row.id


@pytest.mark.asyncio
async def test_core_weight_falls_back_to_default_when_row_is_missing(db_session):
    """A renamed or deleted row must fall back to the 250 g constant, not to some
    other Bambu Lab row — falling back to a row is how the arbitrary pick started.
    """
    db_session.add(SpoolCatalogEntry(name="Bambu Lab - Plastic High Temp", weight=216, is_default=True))
    await db_session.flush()

    spool = await create_spool_from_tray(db_session, SAMPLE_TRAY)

    assert spool.core_weight == 250
    assert spool.core_weight_catalog_id is None


@pytest.mark.asyncio
async def test_core_weight_is_deterministic_when_the_name_is_duplicated(db_session):
    """The catalogue is user-editable and nothing stops two rows sharing a name.

    Without order_by(id).limit(1) this is not merely non-deterministic:
    scalar_one_or_none() raises MultipleResultsFound, so an AMS read would fail
    outright rather than pick badly. The lowest id wins, which is the same
    deterministic tiebreak the colour catalogue lookup above already uses.
    """
    await _seed_bambu_spool_catalog(db_session)
    first = (
        await db_session.execute(
            select(SpoolCatalogEntry).where(SpoolCatalogEntry.name == "Bambu Lab - Plastic Low Temp")
        )
    ).scalar_one()
    db_session.add(SpoolCatalogEntry(name="Bambu Lab - Plastic Low Temp", weight=999, is_default=False))
    await db_session.flush()

    spool = await create_spool_from_tray(db_session, SAMPLE_TRAY)

    assert spool.core_weight == 250
    assert spool.core_weight_catalog_id == first.id


@pytest.mark.asyncio
async def test_core_weight_matches_the_row_name_case_insensitively(db_session):
    """Matching mirrors the colour catalogue lookup above, which compares through
    func.upper(). A user who has retyped the row's name in different case still
    gets their row rather than silently dropping to the fallback constant.
    """
    db_session.add(SpoolCatalogEntry(name="bambu lab - plastic low temp", weight=248, is_default=False))
    await db_session.flush()

    spool = await create_spool_from_tray(db_session, SAMPLE_TRAY)

    assert spool.core_weight == 248


@pytest.mark.asyncio
async def test_core_weight_falls_back_on_empty_catalog(db_session):
    """No catalog at all (fresh install before seeding) still produces a usable
    spool rather than raising.
    """
    spool = await create_spool_from_tray(db_session, SAMPLE_TRAY)

    assert spool.core_weight == 250
    assert spool.core_weight_catalog_id is None


# -- auto_assign_spool: live cali_idx fallback (P9-3) -------------------------


def _make_state_with_tray(ams_id: int, tray_id: int, cali_idx):
    from unittest.mock import MagicMock

    tray_data = {"id": tray_id, "cali_idx": cali_idx, "tray_color": "FF0000FF", "tray_type": "PLA"}
    ams_data = [{"id": ams_id, "tray": [tray_data]}]
    state = MagicMock()
    state.nozzles = []
    state.raw_data = {"ams": ams_data}
    return state


@pytest.mark.asyncio
async def test_auto_assign_no_kprofile_uses_live_cali_idx(db_session, printer_factory):
    """When no K-profile exists, live tray cali_idx is preserved via extrusion_cali_sel."""
    from unittest.mock import MagicMock

    printer = await printer_factory()
    spool = Spool(material="PLA", label_weight=1000, core_weight=250)
    spool.k_profiles = []
    spool.assignments = []
    db_session.add(spool)
    await db_session.flush()

    mqtt_mock = MagicMock()
    state = _make_state_with_tray(ams_id=0, tray_id=1, cali_idx=42)
    mock_pm = MagicMock()
    mock_pm.get_status.return_value = state
    mock_pm.get_client.return_value = mqtt_mock

    await auto_assign_spool(printer.id, 0, 1, spool, mock_pm, db_session)
    await db_session.commit()

    mqtt_mock.extrusion_cali_sel.assert_called_once()
    call_kwargs = mqtt_mock.extrusion_cali_sel.call_args[1]
    assert call_kwargs["cali_idx"] == 42
    assert call_kwargs["ams_id"] == 0
    assert call_kwargs["tray_id"] == 1


@pytest.mark.asyncio
async def test_auto_assign_no_kprofile_no_live_cali_idx_nothing_sent(db_session, printer_factory):
    """When tray has no cali_idx, extrusion_cali_sel is not called."""
    from unittest.mock import MagicMock

    printer = await printer_factory()
    spool = Spool(material="PLA", label_weight=1000, core_weight=250)
    spool.k_profiles = []
    spool.assignments = []
    db_session.add(spool)
    await db_session.flush()

    mqtt_mock = MagicMock()
    state = _make_state_with_tray(ams_id=0, tray_id=0, cali_idx=None)
    mock_pm = MagicMock()
    mock_pm.get_status.return_value = state
    mock_pm.get_client.return_value = mqtt_mock

    await auto_assign_spool(printer.id, 0, 0, spool, mock_pm, db_session)
    await db_session.commit()

    mqtt_mock.extrusion_cali_sel.assert_not_called()


@pytest.mark.asyncio
async def test_auto_assign_negative_live_cali_idx_not_sent(db_session, printer_factory):
    """A negative live cali_idx (-1) is invalid and must not be sent."""
    from unittest.mock import MagicMock

    printer = await printer_factory()
    spool = Spool(material="PLA", label_weight=1000, core_weight=250)
    spool.k_profiles = []
    spool.assignments = []
    db_session.add(spool)
    await db_session.flush()

    mqtt_mock = MagicMock()
    state = _make_state_with_tray(ams_id=0, tray_id=0, cali_idx=-1)
    mock_pm = MagicMock()
    mock_pm.get_status.return_value = state
    mock_pm.get_client.return_value = mqtt_mock

    await auto_assign_spool(printer.id, 0, 0, spool, mock_pm, db_session)
    await db_session.commit()

    mqtt_mock.extrusion_cali_sel.assert_not_called()


@pytest.mark.asyncio
async def test_auto_assign_kprofile_takes_priority_over_live_cali_idx(db_session, printer_factory):
    """Stored K-profile wins over live tray cali_idx."""
    from unittest.mock import MagicMock, patch

    printer = await printer_factory()

    kp_mock = MagicMock()
    kp_mock.printer_id = printer.id
    kp_mock.nozzle_diameter = "0.4"
    kp_mock.cali_idx = 7
    kp_mock.extruder = None

    # Use a fully-mocked spool so SA relationship instrumentation is bypassed.
    # auto_assign_spool only reads attributes — it never persists via the spool.
    # The assignment it writes still points at a real spool row.
    row = Spool(material="PLA")
    db_session.add(row)
    await db_session.flush()
    spool = MagicMock(spec=Spool)
    spool.id = row.id
    spool.material = "PLA"
    spool.slicer_filament = None
    spool.k_profiles = [kp_mock]
    spool.assignments = []

    mqtt_mock = MagicMock()
    # Live tray has cali_idx=99 — stored profile (7) must win
    state = _make_state_with_tray(ams_id=0, tray_id=0, cali_idx=99)
    mock_pm = MagicMock()
    mock_pm.get_status.return_value = state
    mock_pm.get_client.return_value = mqtt_mock

    await auto_assign_spool(printer.id, 0, 0, spool, mock_pm, db_session)

    mqtt_mock.extrusion_cali_sel.assert_called_once()
    call_kwargs = mqtt_mock.extrusion_cali_sel.call_args[1]
    assert call_kwargs["cali_idx"] == 7  # stored profile, not 99


# -- slot_preset_mappings reconciliation on RFID auto-assign ----------------
#
# The slot card on PrintersPage shows slot_preset_mappings.preset_name first
# in its fallback chain (it's the user-configured override for a slot). When a
# new spool gets auto-assigned via RFID the manual-assign path used to be the
# only one that kept this row in sync, so the slot card kept showing the
# previous spool's preset name until the user opened Configure Slot manually.


@pytest.mark.asyncio
async def test_auto_assign_overwrites_stale_slot_preset_mapping(db_session, printer_factory):
    """Pre-seed a slot_preset_mappings row from a previous spool, run RFID
    auto-assign with a different filament, and verify the row reflects the
    NEW spool's preset (not the stale one). The bug being pinned: the user's
    AMS-B3 (PLA-CF) kept showing 'Bambu PLA Silk+' because the row was last
    written when the PLA Silk+ spool was loaded back in March.
    """
    from unittest.mock import MagicMock

    from sqlalchemy import select as sa_select

    from backend.app.models.slot_preset import SlotPresetMapping

    printer = await printer_factory()
    db_session.add(
        SlotPresetMapping(
            printer_id=printer.id,
            ams_id=1,
            tray_id=2,
            preset_id="GFSA06_09",
            preset_name="Bambu PLA Silk+",
            preset_source="cloud",
        )
    )
    await db_session.commit()

    spool = Spool(
        material="PLA-CF",
        subtype="CF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
        slicer_filament="GFA50",
        slicer_filament_name="Bambu PLA-CF",
        rgba="951E23FF",
    )
    spool.k_profiles = []
    spool.assignments = []
    db_session.add(spool)
    await db_session.flush()

    mock_pm = MagicMock()
    mock_pm.get_status.return_value = None
    mock_pm.get_client.return_value = None

    await auto_assign_spool(
        printer_id=printer.id,
        ams_id=1,
        tray_id=2,
        spool=spool,
        printer_manager=mock_pm,
        db=db_session,
        tray_info_idx="GFA50",
    )
    await db_session.commit()

    result = await db_session.execute(
        sa_select(SlotPresetMapping).where(
            SlotPresetMapping.printer_id == printer.id,
            SlotPresetMapping.ams_id == 1,
            SlotPresetMapping.tray_id == 2,
        )
    )
    mapping = result.scalar_one()
    assert mapping.preset_name == "Bambu PLA-CF"
    assert mapping.preset_id == "GFSA50"
    assert mapping.preset_source == "cloud"


@pytest.mark.asyncio
async def test_auto_assign_inserts_slot_preset_when_absent(db_session, printer_factory):
    """No pre-existing row → auto-assign inserts one. Pairs with the upsert
    case to keep both branches of the helper covered from this path."""
    from unittest.mock import MagicMock

    from sqlalchemy import select as sa_select

    from backend.app.models.slot_preset import SlotPresetMapping

    printer = await printer_factory()
    spool = Spool(
        material="PLA-CF",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
        slicer_filament="GFA50",
        slicer_filament_name="Bambu PLA-CF",
    )
    spool.k_profiles = []
    spool.assignments = []
    db_session.add(spool)
    await db_session.flush()

    mock_pm = MagicMock()
    mock_pm.get_status.return_value = None
    mock_pm.get_client.return_value = None

    await auto_assign_spool(
        printer_id=printer.id,
        ams_id=0,
        tray_id=3,
        spool=spool,
        printer_manager=mock_pm,
        db=db_session,
        tray_info_idx="GFA50",
    )
    await db_session.commit()

    result = await db_session.execute(
        sa_select(SlotPresetMapping).where(
            SlotPresetMapping.printer_id == printer.id,
            SlotPresetMapping.ams_id == 0,
            SlotPresetMapping.tray_id == 3,
        )
    )
    mapping = result.scalar_one()
    assert mapping.preset_id == "GFSA50"
    assert mapping.preset_name == "Bambu PLA-CF"


@pytest.mark.asyncio
async def test_auto_assign_records_the_trays_filament_id(db_session, printer_factory):
    """#4186: the row was saved without the tray's filament id, so the slot card
    kept "Bambu PLA Matte" after a custom filament was set on the printer. The
    id left by the filament before is replaced."""
    from unittest.mock import MagicMock

    from sqlalchemy import select as sa_select

    from backend.app.models.slot_preset import SlotPresetMapping

    printer = await printer_factory()
    db_session.add(
        SlotPresetMapping(
            printer_id=printer.id,
            ams_id=128,
            tray_id=0,
            preset_id="Pe0be4c2",
            preset_name="SUNLU PETG 2.0",
            preset_source="cloud",
            tray_info_idx="Pe0be4c2",
        )
    )
    spool = Spool(
        material="PLA",
        subtype="Matte",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
        slicer_filament="GFA01",
        slicer_filament_name="Bambu PLA Matte",
    )
    spool.k_profiles = []
    spool.assignments = []
    db_session.add(spool)
    await db_session.flush()

    mock_pm = MagicMock()
    mock_pm.get_status.return_value = None
    mock_pm.get_client.return_value = None

    await auto_assign_spool(
        printer_id=printer.id,
        ams_id=128,
        tray_id=0,
        spool=spool,
        printer_manager=mock_pm,
        db=db_session,
        tray_info_idx="GFA01",
    )
    await db_session.commit()

    result = await db_session.execute(
        sa_select(SlotPresetMapping).where(
            SlotPresetMapping.printer_id == printer.id,
            SlotPresetMapping.ams_id == 128,
            SlotPresetMapping.tray_id == 0,
        )
    )
    mapping = result.scalar_one()
    assert (mapping.preset_id, mapping.preset_name) == ("GFSA01", "Bambu PLA Matte")
    assert mapping.tray_info_idx == "GFA01"


@pytest.mark.asyncio
async def test_auto_assign_local_preset_uses_local_prefix(db_session, printer_factory):
    """Spools whose slicer_filament is a numeric local-preset id get saved
    with a `local_{n}` preset_id (matches the manual-assign path's shape).
    """
    from unittest.mock import MagicMock

    from sqlalchemy import select as sa_select

    from backend.app.models.slot_preset import SlotPresetMapping

    printer = await printer_factory()
    spool = Spool(
        material="PLA",
        brand="Bambu Lab",
        label_weight=1000,
        core_weight=250,
        slicer_filament="50",  # numeric → local preset
        slicer_filament_name="My Custom PLA",
    )
    spool.k_profiles = []
    spool.assignments = []
    db_session.add(spool)
    await db_session.flush()

    mock_pm = MagicMock()
    mock_pm.get_status.return_value = None
    mock_pm.get_client.return_value = None

    await auto_assign_spool(
        printer_id=printer.id,
        ams_id=0,
        tray_id=0,
        spool=spool,
        printer_manager=mock_pm,
        db=db_session,
    )
    await db_session.commit()

    result = await db_session.execute(
        sa_select(SlotPresetMapping).where(
            SlotPresetMapping.printer_id == printer.id,
            SlotPresetMapping.ams_id == 0,
            SlotPresetMapping.tray_id == 0,
        )
    )
    mapping = result.scalar_one()
    assert mapping.preset_id == "local_50"
    assert mapping.preset_source == "local"
    assert mapping.preset_name == "My Custom PLA"
