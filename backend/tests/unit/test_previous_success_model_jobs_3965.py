"""'Only if the previous print succeeded' on an "any model" job (#3965).

A printer of the model whose last print failed is checked before it counts as
anything else: it is named "Last print failed", never held for filament,
woken, returned, or chosen to release a short job onto. The other printers'
waits and filament holds stand next to it. The Resume banner is told the
model by the scheduler. A job the scheduler put on a printer goes back to its
model when that printer's last print failed; a job the user pinned is skipped.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.models.printer import Printer
from backend.app.services.print_scheduler import MODEL_GATE_WAIT_REASON, PrintScheduler
from backend.app.services.queue_todo import TodoFilament
from backend.tests.unit.test_scheduler_model_filament_short_3137 import (
    _add_item,
    _get_item,
    _run,
    queue_db,  # noqa: F401 - fixture
)

pytestmark = pytest.mark.asyncio

PLA = TodoFilament("PLA", "")


async def _failed(ctx, printer_id: int, status: str = "failed") -> None:
    async with ctx.session_maker() as db:
        db.add(
            PrintQueueItem(printer_id=printer_id, status=status, position=0, completed_at=datetime.now(timezone.utc))
        )
        await db.commit()


async def _job(ctx, **fields) -> int:
    return await _add_item(ctx, printer_id=None, require_previous_success=True, **fields)


def _missing(per_printer: dict[int, list[str]]):
    return MagicMock(side_effect=lambda pid, _types, **_: per_printer.get(pid, []))


class TestMatcher:
    """``_find_idle_printer_for_model`` with ``failed_ids``: X1C-1..3, all connected and idle unless said."""

    async def _find(self, ctx, scheduler, *, connected=lambda pid: True, idle=lambda pid: True, **kwargs):
        with (
            patch(
                "backend.app.services.print_scheduler.printer_manager.is_connected",
                MagicMock(side_effect=connected),
            ),
            patch.object(scheduler, "_is_printer_idle", MagicMock(side_effect=lambda pid, *a: idle(pid))),
        ):
            async with ctx.session_maker() as db:
                return await scheduler._find_idle_printer_for_model(db, "X1C", kwargs.pop("exclude", set()), **kwargs)

    async def test_a_failed_printer_is_passed_over(self, queue_db):
        assert await self._find(queue_db, PrintScheduler(), failed_ids={1}) == (2, None)

    async def test_only_failed_printers_free_keeps_the_banner_wording(self, queue_db):
        assert await self._find(queue_db, PrintScheduler(), failed_ids={1, 2, 3}) == (None, MODEL_GATE_WAIT_REASON)

    async def test_the_other_printers_waits_stand_next_to_it(self, queue_db):
        scheduler = PrintScheduler()
        holds: dict = {}
        with patch.object(scheduler, "_get_missing_filament_types", _missing({2: ["PLA"], 3: ["PLA"]})):
            result = await self._find(
                queue_db, scheduler, failed_ids={1}, required_filament_types=["PLA"], holds_out=holds
            )

        assert result == (
            None,
            "Waiting for filament: X1C-2 (needs PLA); X1C-3 (needs PLA) | Last print failed: X1C-1",
        )
        assert set(holds) == {2, 3}

    async def test_a_failed_printer_is_no_filament_wait(self, queue_db):
        """Point 3: short or without the type, it is named for its failed print only."""
        scheduler = PrintScheduler()
        holds: dict = {}

        async def is_short(pid):
            return pid == 1

        with patch.object(scheduler, "_get_missing_filament_types", _missing({1: ["PLA"]})):
            result = await self._find(
                queue_db,
                scheduler,
                exclude={2, 3},
                failed_ids={1},
                required_filament_types=["PLA"],
                is_short=is_short,
                short_is_missing=True,
                holds_out=holds,
            )

        assert result == (None, "Last print failed: X1C-1 | Busy: X1C-2, X1C-3")
        assert holds == {}

    async def test_a_short_failed_printer_is_not_the_fallback(self, queue_db):
        async def is_short(pid):
            return True

        assert await self._find(queue_db, PrintScheduler(), failed_ids={1}, is_short=is_short) == (2, None)

    async def test_a_switched_off_failed_printer_is_named_not_its_old_trays(self, queue_db):
        """Point 4: neither a filament wait from its last known trays nor "Offline"."""
        scheduler = PrintScheduler()
        with patch.object(
            scheduler, "_cached_filament_shortfall_entries", MagicMock(return_value=[("PLA", PLA)])
        ) as cached:
            result = await self._find(
                queue_db, scheduler, connected=lambda pid: pid != 1, idle=lambda pid: False, failed_ids={1}
            )

        assert result == (None, "Last print failed: X1C-1 | Busy: X1C-2, X1C-3")
        assert all(call.args[0] != 1 for call in cached.call_args_list)

    async def test_a_failed_printer_that_prints_again_is_busy(self, queue_db):
        # A print runs on all three: the one on X1C-1 becomes its last (#4021).
        result = await self._find(
            queue_db, PrintScheduler(), idle=lambda pid: False, failed_ids={1}, printing_ids={1, 2, 3}
        )
        assert result == (None, "Busy: X1C-1, X1C-2, X1C-3")

    async def test_a_forced_colour_wait_keeps_the_failed_printer(self, queue_db):
        scheduler = PrintScheduler()
        overrides = [{"slot_id": 1, "type": "PLA", "color": "#FF0000", "force_color_match": True}]
        pairs = MagicMock(side_effect=lambda pid, ovr, **_: [("PLA (#FF0000)", ovr[0])] if pid != 1 else [])
        with (
            patch.object(scheduler, "_missing_force_color_pairs", pairs),
            patch.object(scheduler, "_mark_out_of_stock", AsyncMock(side_effect=lambda db, m, *a: m)),
        ):
            result = await self._find(queue_db, scheduler, failed_ids={1}, filament_overrides=overrides)

        assert result == (
            None,
            "No matching material/color. Waiting on PLA (#FF0000) | Last print failed: X1C-1",
        )

    async def test_a_wrong_nozzle_does_not_hide_the_failed_printer(self, queue_db):
        with patch(
            "backend.app.services.print_scheduler._wrong_nozzle_label",
            MagicMock(side_effect=lambda name, *a: f"{name} (0.4mm)" if name != "X1C-1" else None),
        ):
            result = await self._find(queue_db, PrintScheduler(), failed_ids={1}, sliced_nozzle=0.6)
        assert result == (None, MODEL_GATE_WAIT_REASON)


class TestPass:
    async def test_the_other_printers_hold_stays_and_the_banner_is_told(self, queue_db):
        """Point 1: X1C-1 failed, X1C-2 and X1C-3 lack PLA."""
        await _failed(queue_db, 1)
        item_id = await _job(queue_db, required_filament_types=json.dumps(["PLA"]))
        scheduler = PrintScheduler()

        with patch.object(scheduler, "_get_missing_filament_types", _missing({2: ["PLA"], 3: ["PLA"]})):
            await _run(queue_db, scheduler, short=set(), launched=MagicMock())

        item = await _get_item(queue_db, item_id)
        assert item.waiting_reason.endswith("| Last print failed: X1C-1")
        assert item.waiting_reason.startswith("Waiting for filament: X1C-2 (needs PLA); X1C-3 (needs PLA)")
        assert sorted(h.printer_id for h in scheduler.filament_holds_snapshot()[item_id]) == [2, 3]
        assert scheduler._gate_models == {item_id: ["X1C"]}

    async def test_aborted_counts_as_failed(self, queue_db):
        for pid in (1, 2, 3):
            await _failed(queue_db, pid, "aborted")
        item_id = await _job(queue_db)

        await _run(queue_db, PrintScheduler(), short=set(), launched=MagicMock())

        assert (await _get_item(queue_db, item_id)).waiting_reason == MODEL_GATE_WAIT_REASON

    async def test_without_the_setting_a_failed_printer_takes_the_job(self, queue_db):
        await _failed(queue_db, 1)
        item_id = await _add_item(queue_db, printer_id=None)
        launched = MagicMock()

        await _run(queue_db, PrintScheduler(), short=set(), launched=launched)

        assert (await _get_item(queue_db, item_id)).printer_id == 1

    async def test_a_failed_printer_is_not_woken(self, queue_db):
        """Point 4: the wake step leaves the failed printers out."""
        await _failed(queue_db, 1)
        item_id = await _job(queue_db)
        scheduler = PrintScheduler()
        wake = AsyncMock(return_value=(None, None))

        with patch.object(scheduler, "_wake_printer_for_model", wake):
            await _run(queue_db, scheduler, short=set(), launched=MagicMock(), idle=lambda pid: pid == 1)

        assert (await _get_item(queue_db, item_id)).printer_id is None
        assert 1 in wake.await_args.args[3]

    async def test_the_banner_names_the_model_whose_printer_failed(self, queue_db):
        """Point 2: a job with versions for X1C and P1S, the P1S checked last."""
        async with queue_db.session_maker() as db:
            db.add(
                Printer(
                    id=4, name="P1S-1", serial_number="P1S0004", ip_address="10.0.0.4", access_code="x", model="P1S"
                )
            )
            await db.commit()
        for pid in (1, 2, 3):
            await _failed(queue_db, pid)
        item_id = await _job(queue_db, target_model=None)
        async with queue_db.session_maker() as db:
            for position, model in enumerate(("X1C", "P1S")):
                lib = LibraryFile(
                    filename=f"{model}.gcode.3mf",
                    file_path=f"/library/{model}.gcode.3mf",
                    file_size=1,
                    file_type="3mf",
                    file_metadata={"sliced_for_model": model},
                )
                db.add(lib)
                await db.flush()
                db.add(
                    PrintQueueVariant(
                        queue_item_id=item_id, position=position, library_file_id=lib.id, target_model=model
                    )
                )
            await db.commit()
        scheduler = PrintScheduler()

        await _run(queue_db, scheduler, short=set(), launched=MagicMock(), idle=lambda pid: pid != 4)

        assert scheduler._gate_models == {item_id: ["X1C"]}

    async def test_a_job_that_starts_is_not_on_the_banner(self, queue_db):
        await _failed(queue_db, 1)
        await _job(queue_db)
        scheduler = PrintScheduler()

        await _run(queue_db, scheduler, short=set(), launched=MagicMock())

        assert scheduler._gate_models == {}


class TestRelease:
    async def test_a_short_job_is_not_moved_onto_a_failed_printer(self, queue_db):
        """Point 5: X1C-2 has the filament but failed its last print."""
        await _failed(queue_db, 2)
        item_id = await _add_item(
            queue_db, printer_id=1, manual_start=True, filament_short=True, require_previous_success=True
        )

        await _run(queue_db, PrintScheduler(), short={1}, launched=MagicMock(), idle=lambda pid: pid != 3)

        item = await _get_item(queue_db, item_id)
        assert (item.printer_id, item.manual_start) == (1, True)

    async def test_it_is_moved_onto_one_that_passed(self, queue_db):
        await _failed(queue_db, 2)
        item_id = await _add_item(
            queue_db, printer_id=1, manual_start=True, filament_short=True, require_previous_success=True
        )

        await _run(queue_db, PrintScheduler(), short={1}, launched=MagicMock())

        assert (await _get_item(queue_db, item_id)).printer_id == 3


class TestPlacedJob:
    async def test_a_placed_model_job_goes_back_to_its_model(self, queue_db):
        """Point 6: staged on X1C-1, started, and X1C-1's last print failed since."""
        await _failed(queue_db, 1)
        item_id = await _add_item(
            queue_db, printer_id=1, filament_short=True, require_previous_success=True, ams_mapping="[0]"
        )

        await _run(queue_db, PrintScheduler(), short=set(), launched=MagicMock())

        item = await _get_item(queue_db, item_id)
        assert (item.status, item.printer_id, item.filament_short, item.ams_mapping) == ("pending", None, False, None)
        assert item.target_model == "X1C"

    async def test_then_it_goes_to_a_printer_that_passed(self, queue_db):
        await _failed(queue_db, 1)
        item_id = await _add_item(queue_db, printer_id=1, require_previous_success=True)
        scheduler = PrintScheduler()

        await _run(queue_db, scheduler, short=set(), launched=MagicMock())
        launched = MagicMock()
        await _run(queue_db, scheduler, short=set(), launched=launched)

        assert (await _get_item(queue_db, item_id)).printer_id == 2
        launched.assert_called_once()

    async def test_a_job_the_user_pinned_is_still_skipped(self, queue_db):
        await _failed(queue_db, 1)
        item_id = await _add_item(queue_db, printer_id=1, target_model=None, require_previous_success=True)

        with patch("backend.app.services.notification_service.notification_service.on_queue_job_skipped", AsyncMock()):
            await _run(queue_db, PrintScheduler(), short=set(), launched=MagicMock())

        item = await _get_item(queue_db, item_id)
        assert (item.status, item.printer_id) == ("skipped", 1)


async def test_a_pass_that_stops_early_keeps_what_it_did_not_reach():
    scheduler = PrintScheduler()
    scheduler._gate_models = {7: ["X1C"], 8: ["X1C"]}

    async def stops_early():
        scheduler._pass_gate_models[8] = ["P1S"]
        raise RuntimeError("boom")

    with patch.object(scheduler, "_check_queue_pass", AsyncMock(side_effect=stops_early)), pytest.raises(RuntimeError):
        await scheduler.check_queue()

    assert scheduler._gate_models == {7: ["X1C"], 8: ["P1S"]}
    assert scheduler._pass_gate_models is None
