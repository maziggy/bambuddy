"""A short spool is named in the waiting reason: filament, slot and grams (#4033).

An "any model" job read "X1C-3 (needs more filament)", a pinned one "PLA (20 g
left, needs 300 g)". Both now read "PLA Sakura Pink in A4 (20 g left, needs
300 g)", the first behind its printer's name, in the same words as the
notification. These passes read a real 3MF and real spool assignments; only the
printers and the slot mapping stand in.
"""

import json
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from backend.app.models.color_catalog import ColorCatalogEntry
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.services.color_catalog_lookup import catalog_color_name
from backend.app.services.filament_deficit import FilamentDeficit, compute_deficit_for_queue_item
from backend.app.services.inventory_stock import StockEntry
from backend.app.services.print_scheduler import (
    _NO_STOCK_SUFFIX,
    _SHORT_SPOOL_RE,
    PrintScheduler,
    _describe_deficit,
    _describe_deficit_for_notification,
    printer_manager,
)
from backend.tests.unit.test_scheduler_loaded_filament_first_3587 import (
    _BROWN_TEXT,
    _add_item,
    _dispatched,
    _get,
    _mode,
    _run,
    ctx,  # noqa: F401 - fixture
)

SCHED = "backend.app.services.print_scheduler"
PINK = "#F4C6D7"


def _write_3mf(path, filaments) -> None:
    body = "".join(
        f'<filament id="{slot}" type="{ftype}" color="{color}" used_g="{grams}" tray_info_idx="{idx}"/>'
        for slot, ftype, color, grams, idx in filaments
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/slice_info.config", f'<?xml version="1.0"?><config>{body}</config>')


async def _job(ctx, tmp_path, filaments, *, name="job", **fields) -> int:
    """A waiting job whose file prints ``filaments``: (slot, type, colour, grams, preset id)."""
    item_id = await _add_item(ctx, **fields)
    path = tmp_path / f"{name}.gcode.3mf"
    _write_3mf(path, filaments)
    async with ctx.session_maker() as db:
        item = await db.get(PrintQueueItem, item_id)
        lib = await db.get(LibraryFile, item.library_file_id)
        lib.file_path = str(path)
        await db.commit()
    return item_id


async def _spool(ctx, printer_id, ams_id, tray_id, left) -> None:
    """Put a spool with ``left`` grams in the slot, or change the one that is there."""
    async with ctx.session_maker() as db:
        row = (
            await db.execute(
                select(SpoolAssignment).where(
                    SpoolAssignment.printer_id == printer_id,
                    SpoolAssignment.ams_id == ams_id,
                    SpoolAssignment.tray_id == tray_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            spool = Spool(material="PLA", label_weight=1000, weight_used=1000 - left, rgba="F4C6D7FF")
            db.add(spool)
            await db.flush()
            db.add(SpoolAssignment(spool_id=spool.id, printer_id=printer_id, ams_id=ams_id, tray_id=tray_id))
        else:
            spool = await db.get(Spool, row.spool_id)
            spool.weight_used = 1000 - left
        await db.commit()


async def _catalog(ctx, *rows) -> None:
    async with ctx.session_maker() as db:
        for name, hex_color, material in rows:
            db.add(
                ColorCatalogEntry(
                    manufacturer="Bambu Lab", color_name=name, hex_color=hex_color, material=material, is_default=True
                )
            )
        await db.commit()


def _override(name, color=PINK, slot_id=1) -> str:
    return json.dumps(
        [{"slot_id": slot_id, "type": "PLA", "color": color, "color_name": name, "force_color_match": True}]
    )


async def _pass(ctx, scheduler, mappings, *, deficit=compute_deficit_for_queue_item, extra=(), **kwargs):
    """A pass with the real deficit check. ``mappings``: printer id -> its trays per 3MF slot."""
    return await _run(
        ctx,
        scheduler,
        real_short=True,
        extra_patches=[
            patch(f"{SCHED}.compute_deficit_for_queue_item", AsyncMock(side_effect=deficit)),
            patch.object(
                scheduler,
                "_compute_ams_mapping_for_printer",
                AsyncMock(side_effect=lambda db, pid, item: mappings.get(pid)),
            ),
            patch.object(scheduler, "_missing_force_color_pairs", MagicMock(return_value=[])),
            patch.object(scheduler, "_get_missing_filament_types", MagicMock(return_value=[])),
            *extra,
        ],
        **kwargs,
    )


class TestModelJob:
    @pytest.mark.asyncio
    async def test_each_short_printer_names_its_spool(self, ctx, tmp_path):
        """Printers "; " apart, each with its own slot and grams."""
        await _mode(ctx, hours="None")
        await _spool(ctx, 4, 0, 0, 40)
        await _spool(ctx, 5, 1, 1, 15)
        item_id = await _job(
            ctx,
            tmp_path,
            [(1, "PLA", "#C12E1F", 120, "GFA00")],
            target_model="P1S",
            filament_overrides=_override("Red", "#C12E1F"),
        )

        result = await _pass(ctx, PrintScheduler(), {4: [0], 5: [5]})

        assert _dispatched(result) == []
        reason = (
            "Waiting for filament: "
            "P1S-4: PLA Red in A1 (40 g left, needs 120 g); P1S-5: PLA Red in B2 (15 g left, needs 120 g)"
        )
        assert (await _get(ctx, item_id)).waiting_reason == reason
        # The notification is the row's own text.
        assert result.waiting.await_args.kwargs["waiting_reason"] == reason

    @pytest.mark.asyncio
    async def test_one_printers_spools_are_comma_separated(self, ctx, tmp_path):
        await _mode(ctx, hours="None")
        for pid in (4, 5):
            await _spool(ctx, pid, 0, 0, 40)
            await _spool(ctx, pid, 0, 1, 5)
        item_id = await _job(ctx, tmp_path, [(1, "PLA", "", 120, ""), (2, "PETG", "", 80, "")], target_model="P1S")

        await _pass(ctx, PrintScheduler(), {4: [0, 1], 5: [1, 0]})

        assert (await _get(ctx, item_id)).waiting_reason == (
            "Waiting for filament: "
            "P1S-4: PLA in A1 (40 g left, needs 120 g), PETG in A2 (5 g left, needs 80 g); "
            "P1S-5: PLA in A2 (5 g left, needs 120 g), PETG in A1 (40 g left, needs 80 g)"
        )

    @pytest.mark.asyncio
    async def test_what_is_left_is_not_known(self, ctx, tmp_path):
        async def unknown(db, item, *, printer_id=None, ams_mapping=None, require_known=False):
            return [FilamentDeficit(1, 0, 3, "PLA", 300.0, None)]

        await _mode(ctx, hours="None")
        item_id = await _job(ctx, tmp_path, [(1, "PLA", "", 300, "")], target_model="P1S")

        await _pass(ctx, PrintScheduler(), {4: [3], 5: [3]}, deficit=unknown)

        assert (await _get(ctx, item_id)).waiting_reason == (
            "Waiting for filament: P1S-4: PLA in A4 (needs 300 g); P1S-5: PLA in A4 (needs 300 g)"
        )

    @pytest.mark.asyncio
    async def test_a_printer_that_lacks_the_filament_reads_as_before(self, ctx, tmp_path):
        await _mode(ctx, hours="None")
        await _spool(ctx, 5, 0, 0, 40)
        item_id = await _job(ctx, tmp_path, [(1, "PLA", "", 120, "")], target_model="P1S")

        await _pass(ctx, PrintScheduler(), {5: [0]}, unmatched_on={4})

        assert (await _get(ctx, item_id)).waiting_reason == (
            "Waiting for filament: P1S-4 (needs PLA #FFFFFF); P1S-5: PLA in A1 (40 g left, needs 120 g)"
        )

    @pytest.mark.asyncio
    async def test_slots_are_named_by_the_printers_layout(self, ctx, tmp_path):
        """HT-A and Ext-L on a dual-nozzle printer, as the notification names them."""
        await _mode(ctx, hours="None")
        for pid in (4, 5):
            await _spool(ctx, pid, 128, 0, 40)
            await _spool(ctx, pid, 255, 0, 5)
        item_id = await _job(ctx, tmp_path, [(1, "PLA", "", 120, ""), (2, "PETG", "", 80, "")], target_model="P1S")

        await _pass(ctx, PrintScheduler(), {4: [128, 254], 5: [128, 254]})

        assert (await _get(ctx, item_id)).waiting_reason.startswith(
            "Waiting for filament: "
            "P1S-4: PLA in HT-A (40 g left, needs 120 g), PETG in Ext-L (5 g left, needs 80 g); P1S-5: "
        )

    @pytest.mark.asyncio
    async def test_a_job_with_versions_names_each_versions_spool(self, ctx, tmp_path):
        """Each version's own file, behind its model."""
        await _mode(ctx, hours="None")
        for pid in (1, 2, 3, 4, 5):
            await _spool(ctx, pid, 0, 0, 40)
        item_id = await _add_item(ctx, variants=["X1C", "P1S"])
        async with ctx.session_maker() as db:
            rows = (
                await db.execute(select(PrintQueueVariant).where(PrintQueueVariant.queue_item_id == item_id))
            ).scalars()
            for variant in rows:
                path = tmp_path / f"{variant.target_model}.gcode.3mf"
                _write_3mf(path, [(1, "PLA", "", 120 if variant.target_model == "X1C" else 90, "")])
                lib = await db.get(LibraryFile, variant.library_file_id)
                lib.file_path = str(path)
            await db.commit()

        await _pass(ctx, PrintScheduler(), {pid: [0] for pid in (1, 2, 3, 4, 5)})

        x1c = "; ".join(f"X1C-{n}: PLA in A1 (40 g left, needs 120 g)" for n in (1, 2, 3))
        p1s = "; ".join(f"P1S-{n}: PLA in A1 (40 g left, needs 90 g)" for n in (4, 5))
        assert (await _get(ctx, item_id)).waiting_reason == (
            f"X1C: Waiting for filament: {x1c}; P1S: Waiting for filament: {p1s}"
        )

    @pytest.mark.asyncio
    async def test_a_job_given_back_names_the_printer_it_was_on(self, ctx, tmp_path):
        """Short only once it was assigned: the slot is that printer's, so it is named too."""
        await _mode(ctx, hours="None")
        await _spool(ctx, 4, 0, 0, 40)
        item_id = await _job(ctx, tmp_path, [(1, "PLA", "", 120, "")], target_model="P1S")
        scheduler = PrintScheduler()

        async def mapped(db, printer_id, item, *args, **kwargs):
            item.ams_mapping = "[0]"

        await _pass(
            ctx,
            scheduler,
            {4: [0]},
            extra=[
                patch.object(scheduler, "_filament_short_on", AsyncMock(return_value=False)),
                patch.object(scheduler, "_ensure_ams_mapping", mapped),
            ],
        )

        item = await _get(ctx, item_id)
        assert item.printer_id is None
        assert item.waiting_reason == "Waiting for filament: P1S-4: PLA in A1 (40 g left, needs 120 g)"


class TestPinnedJob:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("idle", "tail"), [(True, ""), (False, " | Busy: X1C-1")], ids=["idle", "printing"])
    async def test_the_short_spool_is_named(self, ctx, tmp_path, idle, tail):
        await _mode(ctx, hours="None")
        await _spool(ctx, 1, 0, 3, 20)
        item_id = await _job(
            ctx,
            tmp_path,
            [(1, "PLA", PINK, 300, "GFA00")],
            printer_id=1,
            ams_mapping="[3]",
            filament_overrides=_override("Sakura Pink"),
        )

        result = await _pass(ctx, PrintScheduler(), {1: [3]}, idle=lambda pid: idle)

        reason = f"Waiting for filament: PLA Sakura Pink in A4 (20 g left, needs 300 g){tail}"
        assert (await _get(ctx, item_id)).waiting_reason == reason
        assert result.waiting.await_args.kwargs["waiting_reason"] == reason

    @pytest.mark.asyncio
    @pytest.mark.parametrize("idle", [True, False], ids=["idle", "printing"])
    async def test_what_is_left_is_not_known(self, ctx, tmp_path, idle):
        async def unknown(db, item, *, printer_id=None, ams_mapping=None, require_known=False):
            return [FilamentDeficit(1, 0, 3, "PLA", 300.0, None)]

        await _mode(ctx, hours="None")
        item_id = await _job(ctx, tmp_path, [(1, "PLA", "", 300, "")], printer_id=1, ams_mapping="[3]")

        await _pass(ctx, PrintScheduler(), {1: [3]}, deficit=unknown, idle=lambda pid: idle)

        assert (await _get(ctx, item_id)).waiting_reason.startswith("Waiting for filament: PLA in A4 (needs 300 g)")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("idle", [True, False], ids=["idle", "printing"])
    async def test_a_missing_filament_then_several_short_spools(self, ctx, tmp_path, idle):
        await _mode(ctx, hours="None")
        await _spool(ctx, 1, 128, 0, 20)
        await _spool(ctx, 1, 255, 0, 5)
        item_id = await _job(
            ctx,
            tmp_path,
            [(1, "PLA", "", 300, ""), (2, "PETG", "", 80, "")],
            printer_id=1,
            ams_mapping="[128, 254]",
        )

        await _pass(ctx, PrintScheduler(), {1: [128, 254]}, idle=lambda pid: idle, unmatched_items={item_id})

        assert (await _get(ctx, item_id)).waiting_reason.startswith(
            f"Waiting for filament: {_BROWN_TEXT}, "
            "PLA in HT-A (20 g left, needs 300 g), PETG in Ext-L (5 g left, needs 80 g)"
        )

    @pytest.mark.asyncio
    async def test_the_staged_jobs_notification_words_the_spool_the_same(self, ctx, tmp_path):
        """Mode off the job is staged and told by notification: the same spool, the same words."""
        await _mode(ctx, on=False)
        await _catalog(ctx, ("Sakura Pink", PINK, "PLA Matte"))
        await _spool(ctx, 1, 0, 3, 20)
        fields = {"printer_id": 1, "ams_mapping": "[3]"}
        item_id = await _job(ctx, tmp_path, [(1, "PLA", PINK, 300, "GFA01")], **fields)

        staged = await _pass(ctx, PrintScheduler(), {1: [3]})

        spool = "PLA Sakura Pink in A4 (20 g left, needs 300 g)"
        assert (await _get(ctx, item_id)).filament_short is True
        assert staged.waiting.await_args.kwargs["waiting_reason"] == f"Not enough filament on X1C-1: {spool}"

        await _mode(ctx, hours="None")
        item_id = await _job(ctx, tmp_path, [(1, "PLA", PINK, 300, "GFA01")], name="second", **fields)
        await _pass(ctx, PrintScheduler(), {1: [3]})
        assert (await _get(ctx, item_id)).waiting_reason == f"Waiting for filament: {spool}"


class TestColourName:
    async def _reason(self, ctx, tmp_path, color, idx="", **fields) -> str:
        await _mode(ctx, hours="None")
        await _spool(ctx, 1, 0, 0, 20)
        item_id = await _job(ctx, tmp_path, [(1, "PLA", color, 300, idx)], printer_id=1, ams_mapping="[0]", **fields)
        await _pass(ctx, PrintScheduler(), {1: [0]})
        return (await _get(ctx, item_id)).waiting_reason.removeprefix("Waiting for filament: ")

    @pytest.mark.asyncio
    async def test_the_catalogue_names_the_sliced_colour_in_its_product_line(self, ctx, tmp_path):
        await _catalog(ctx, ("Black", "#000000", "PLA Basic"), ("Charcoal", "#000000", "PLA Matte"))
        assert (await self._reason(ctx, tmp_path, "#000000", "GFA01")).startswith("PLA Charcoal in A1 (")

    @pytest.mark.asyncio
    async def test_the_overrides_name_comes_first(self, ctx, tmp_path):
        await _catalog(ctx, ("Pink", PINK, "PLA Basic"))
        reason = await self._reason(ctx, tmp_path, "#000000", filament_overrides=_override("Sakura Pink"))
        assert reason.startswith("PLA Sakura Pink in A1 (")

    @pytest.mark.asyncio
    async def test_an_override_without_a_name_is_named_from_the_catalogue(self, ctx, tmp_path):
        await _catalog(ctx, ("Pink", PINK, "PLA Basic"))
        reason = await self._reason(ctx, tmp_path, "#000000", filament_overrides=_override(""))
        assert reason.startswith("PLA Pink in A1 (")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("color", ["", "#123456"])
    async def test_without_a_name_it_is_the_material_alone(self, ctx, tmp_path, color):
        assert await self._reason(ctx, tmp_path, color) == "PLA in A1 (20 g left, needs 300 g)"

    @pytest.mark.asyncio
    async def test_a_failing_lookup_costs_the_name_only(self, ctx, tmp_path):
        with patch(f"{SCHED}.catalog_color_name", AsyncMock(side_effect=RuntimeError)):
            assert await self._reason(ctx, tmp_path, PINK) == "PLA in A1 (20 g left, needs 300 g)"

    def test_the_reasons_separators_are_kept_out_of_the_name(self):
        """The queue page splits the reason at them."""
        deficit = [FilamentDeficit(1, 0, 0, "PLA", 300.0, 20.0)]
        assert _describe_deficit(deficit, {1: "RAL 3020: red, matte | new; "}) == (
            "PLA RAL 3020 red matte new in A1 (20 g left, needs 300 g)"
        )


class TestCatalogueReads:
    @pytest.mark.asyncio
    async def test_a_slot_is_looked_up_once_per_pass_and_job(self, ctx, tmp_path):
        """Two short printers and two jobs, one of them short on two slots: one read per job and slot."""
        await _mode(ctx, hours="None")
        for pid in (4, 5):
            for tray in (0, 1):
                await _spool(ctx, pid, 0, tray, 40)
        two = [(1, "PLA", "#C12E1F", 120, "GFA00"), (2, "PLA", "#0A2989", 80, "GFA00")]
        first = await _job(ctx, tmp_path, two, name="first", target_model="P1S")
        second = await _job(ctx, tmp_path, two[:1], name="second", target_model="P1S", position=2)
        await _catalog(ctx, ("Red", "#C12E1F", "PLA Basic"), ("Blue", "#0A2989", "PLA Basic"))
        scheduler = PrintScheduler()

        with patch(f"{SCHED}.catalog_color_name", AsyncMock(side_effect=catalog_color_name)) as lookup:
            await _pass(ctx, scheduler, {4: [0, 1], 5: [0, 1]})
            assert lookup.await_count == 3
            # A pass reads the catalogue afresh.
            await _pass(ctx, scheduler, {4: [0, 1], 5: [0, 1]})
            assert lookup.await_count == 6

        reason = (await _get(ctx, first)).waiting_reason
        assert reason.count("PLA Red in A1") == reason.count("PLA Blue in A2") == 2
        assert (await _get(ctx, second)).waiting_reason.count("PLA Red in A1") == 2

    @pytest.mark.asyncio
    async def test_each_version_of_a_job_has_its_own_names(self, ctx, tmp_path):
        """The same slot number is another filament in another version's file."""
        item = MagicMock(id=1, archive_id=None, library_file_id=1, plate_id=None, filament_overrides=None)
        deficit = [FilamentDeficit(1, 0, 0, "PLA", 120.0, 40.0)]
        scheduler = PrintScheduler()
        names = []
        await _catalog(ctx, ("Red", "#C12E1F", "PLA Basic"), ("Blue", "#0A2989", "PLA Basic"))
        async with ctx.session_maker() as db:
            for file_id, color in ((1, "#C12E1F"), (2, "#0A2989")):
                item.library_file_id = file_id
                required = [{"slot_id": 1, "type": "PLA", "color": color, "tray_info_idx": "GFA00"}]
                with patch.object(scheduler, "_get_filament_requirements", AsyncMock(return_value=required)):
                    names.append(await scheduler._deficit_color_names(db, item, deficit))
        assert names == [{1: "Red"}, {1: "Blue"}]


@pytest.mark.asyncio
async def test_a_short_spool_is_never_marked_out_of_stock(ctx):
    """X1C-1 lacks the forced red, of which none is left. X1C-2 has it and too little of it:
    its spool's text is no colour to look up in the inventory, even when it reads the same."""
    red = {"slot_id": 1, "type": "PLA", "color": "#FF0000", "color_name": "Red", "force_color_match": True}
    blue = {"slot_id": 2, "type": "PLA", "color": "#0000FF", "color_name": "Blue"}
    scheduler = PrintScheduler()
    scheduler._inventory_hints = True
    entries = [StockEntry("PLA", "#FF0000", "", "", "", None, None, None, 0, 0.0)]
    with (
        patch(f"{SCHED}.printer_manager.is_connected", MagicMock(side_effect=lambda pid: pid != 3)),
        patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)),
        patch.object(
            scheduler,
            "_missing_force_color_pairs",
            MagicMock(side_effect=lambda pid, *a, **_: [("PLA (Red)", red)] if pid == 1 else []),
        ),
        patch.object(scheduler, "_count_override_color_matches", MagicMock(return_value=1)),
        patch.object(scheduler, "_cached_filament_shortfall_entries", MagicMock(return_value=[])),
        patch.object(scheduler, "_stock_entries", AsyncMock(return_value=entries)),
    ):
        async with ctx.session_maker() as db:
            _, reason = await scheduler._find_idle_printer_for_model(
                db,
                "X1C",
                set(),
                filament_overrides=[red, blue],
                is_short=AsyncMock(side_effect=lambda pid: pid == 2),
                short_is_missing=True,
                short_text=AsyncMock(return_value="PLA (Red)"),
            )

    assert reason.startswith(f"Waiting for filament: X1C-1 (needs PLA (Red){_NO_STOCK_SUFFIX}); X1C-2: PLA (Red) | ")


class TestNotificationsAndGrams:
    """The reason changes with the grams; the notification is sent once."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pinned", [False, True], ids=["any-model", "pinned"])
    @pytest.mark.parametrize(("hours", "age"), [("None", 1), ("48", 100)], ids=["no-limit", "priority"])
    async def test_changing_grams_do_not_notify_again(self, ctx, tmp_path, pinned, hours, age):
        await _mode(ctx, hours=hours)
        fields = {"printer_id": 4, "ams_mapping": "[0]"} if pinned else {"target_model": "P1S"}
        item_id = await _job(ctx, tmp_path, [(1, "PLA", "", 300, "")], age_hours=age, **fields)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        reasons = []

        # (grams left, printer idle): also down to what reads as empty, and while it prints.
        for left, idle in ((200, True), (150, True), (150, False), (90, False), (90, True), (0, True)):
            for pid in (4, 5):
                await _spool(ctx, pid, 0, 0, left)
            await _pass(ctx, scheduler, {4: [0], 5: [0]}, waiting=waiting, idle=lambda pid, idle=idle: idle)
            reasons.append((await _get(ctx, item_id)).waiting_reason)
            assert f"in A1 ({left} g left, needs 300 g)" in reasons[-1]

        assert len(set(reasons)) == 6
        assert waiting.await_count == 1

        # A restart forgets what was announced; the saved reason still says it.
        await _spool(ctx, 4, 0, 0, 10)
        await _pass(ctx, PrintScheduler(), {4: [0], 5: [0]}, waiting=waiting)
        assert "(10 g left, needs 300 g)" in (await _get(ctx, item_id)).waiting_reason
        assert waiting.await_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("saved", "fields"),
        [
            ("Waiting for filament: P1S-4 (needs more filament); P1S-5 (needs more filament)", {"target_model": "P1S"}),
            ("Waiting for filament: PLA (40 g left, needs 300 g)", {"printer_id": 4, "ams_mapping": "[0]"}),
        ],
        ids=["any-model", "pinned"],
    )
    async def test_a_reason_saved_before_the_update_is_rewritten_silently(self, ctx, tmp_path, saved, fields):
        await _mode(ctx, hours="None")
        for pid in (4, 5):
            await _spool(ctx, pid, 0, 0, 40)
        item_id = await _job(ctx, tmp_path, [(1, "PLA", "", 300, "")], waiting_reason=saved, **fields)
        assert _SHORT_SPOOL_RE.search(saved)

        result = await _pass(ctx, PrintScheduler(), {4: [0], 5: [0]})

        assert "PLA in A1 (40 g left, needs 300 g)" in (await _get(ctx, item_id)).waiting_reason
        result.waiting.assert_not_awaited()


class TestOneWording:
    DEFICIT = [FilamentDeficit(1, 0, 3, "PLA", 300.0, 20.0), FilamentDeficit(2, 255, 1, "PETG", 80.0, None)]

    def test_row_and_notification_share_it(self):
        row = _describe_deficit(self.DEFICIT, {1: "Red"})
        assert row == "PLA Red in A4 (20 g left, needs 300 g), PETG in Ext-R (needs 80 g)"
        assert _describe_deficit_for_notification(self.DEFICIT, "Workshop", None, {1: "Red"}) == (
            f"Not enough filament on Workshop: {row}"
        )

    @pytest.mark.asyncio
    async def test_the_row_uses_the_printers_layout(self):
        """A P3C numbers its external inputs per hotend: (255, 1) is "Ext-1", not "Ext-R"."""
        scheduler = PrintScheduler()
        with (
            patch.object(printer_manager, "get_model", return_value="P3C"),
            patch.object(printer_manager, "get_status", return_value=None),
            patch.object(scheduler, "_get_filament_requirements", AsyncMock(return_value=None)),
        ):
            text = await scheduler._describe_deficit_on(AsyncMock(), MagicMock(), self.DEFICIT[1:], 1)
        assert text == "PETG in Ext-1 (needs 80 g)"

    @pytest.mark.parametrize(
        ("reason", "short"),
        [
            ("Waiting for filament: P1: PLA Red in A1 (40 g left, needs 120 g)", True),
            ("Waiting for filament: PLA in A1 (needs 120 g) | Busy: P1", True),
            ("Waiting for filament: P1 (needs PLA #FFFFFF)", False),
            ("Waiting for filament: P1 (needs PLA)", False),
            ("No matching material/color. Waiting on PLA (Red)", False),
            ("Busy: P1", False),
        ],
    )
    def test_a_saved_reason_is_read_by_its_grams(self, reason, short):
        assert bool(_SHORT_SPOOL_RE.search(reason)) is short


class TestInventorySpoolName:
    """#4178: the spool in the slot is named as the inventory names it, before the job's colour."""

    async def _named_spool(self, ctx, name) -> None:
        await _spool(ctx, 1, 0, 3, 20)
        async with ctx.session_maker() as db:
            row = (await db.execute(select(SpoolAssignment).where(SpoolAssignment.tray_id == 3))).scalar_one()
            (await db.get(Spool, row.spool_id)).color_name = name
            await db.commit()

    @pytest.mark.asyncio
    async def test_the_reason_and_notification_name_the_inventory_spool(self, ctx, tmp_path):
        await _mode(ctx, hours="None")
        await _catalog(ctx, ("Pink", PINK, "PLA Basic"))
        await self._named_spool(ctx, "Sakura Pink")
        item_id = await _job(
            ctx,
            tmp_path,
            [(1, "PLA", PINK, 300, "GFA00")],
            printer_id=1,
            ams_mapping="[3]",
            filament_overrides=_override("Pink"),
        )

        result = await _pass(ctx, PrintScheduler(), {1: [3]})

        reason = "Waiting for filament: PLA Sakura Pink in A4 (20 g left, needs 300 g)"
        assert (await _get(ctx, item_id)).waiting_reason == reason
        assert result.waiting.await_args.kwargs["waiting_reason"] == reason

    @pytest.mark.asyncio
    async def test_a_spool_without_a_name_keeps_the_jobs_name(self, ctx, tmp_path):
        await _mode(ctx, hours="None")
        await self._named_spool(ctx, None)
        item_id = await _job(
            ctx,
            tmp_path,
            [(1, "PLA", PINK, 300, "GFA00")],
            printer_id=1,
            ams_mapping="[3]",
            filament_overrides=_override("Pink"),
        )

        await _pass(ctx, PrintScheduler(), {1: [3]})

        assert (await _get(ctx, item_id)).waiting_reason == (
            "Waiting for filament: PLA Pink in A4 (20 g left, needs 300 g)"
        )

    @pytest.mark.asyncio
    async def test_the_todo_entry_and_notification_filament_carry_the_name(self, ctx, tmp_path):
        item_id = await _job(
            ctx,
            tmp_path,
            [(1, "PLA", PINK, 300, "GFA00"), (2, "PLA", PINK, 50, "GFA00")],
            printer_id=1,
            ams_mapping="[3, 2]",
            filament_overrides=_override("Pink"),
        )
        named = FilamentDeficit(1, 0, 3, "PLA", 300.0, 20.0, "Sakura Pink")
        unnamed = FilamentDeficit(2, 0, 2, "PLA", 50.0, 5.0)
        scheduler = PrintScheduler()

        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, item_id)
            todo = await scheduler._deficit_todo_filaments(db, item, [named, unnamed])
        filaments = scheduler._deficit_filaments(1, [named, unnamed])

        assert [(f.color_name, [t.color_name for t in f.short_trays]) for f in todo] == [
            ("Sakura Pink", ["Sakura Pink"]),
            ("", [None]),
        ]
        assert [f.color_name for f in filaments] == ["Sakura Pink", None]
        # The pinned short wait builds its notification from the To-do entry.
        assert [f.color_name for f in scheduler._short_notice_filaments(1, todo)] == ["Sakura Pink", None]
