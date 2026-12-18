"""Start and "Print Anyway" ask about everything the skip skips (#3966).

"Print Anyway" sets ``skip_filament_check``, which skips every filament check
at dispatch. So the question before it names a filament that is not loaded
together with the short spools, it is about the mapping the job will print
with (a stored one the spools have moved away from is matched again, and that
match is stored on release), and a job with versions for other models (#671)
is asked about the short spools on each version's printers.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.services.filament_deficit import FilamentDeficit
from backend.app.services.print_scheduler import scheduler

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

ROUTE = "backend.app.api.routes.print_queue"
SCHED = "backend.app.services.print_scheduler"


def _short(printer_id: int = 0) -> list[FilamentDeficit]:
    return [
        FilamentDeficit(
            slot_id=1,
            ams_id=0,
            tray_id=printer_id,
            filament_type="PLA",
            required_grams=505.0,
            remaining_grams=196.0,
        )
    ]


async def _pinned(db_session, printer_id: int, archive_id: int, **fields) -> PrintQueueItem:
    item = PrintQueueItem(
        **{
            "printer_id": printer_id,
            "archive_id": archive_id,
            "status": "pending",
            "position": 1,
            "manual_start": True,
            "ams_mapping": json.dumps([0]),
            **fields,
        }
    )
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item)
    return item


async def _start(async_client, item_id: int, skip: bool = False):
    query = "?skip_filament_check=true" if skip else ""
    return await async_client.post(f"/api/v1/queue/{item_id}/start{query}")


@pytest.fixture(autouse=True)
def _printer_reports_trays():
    """The questions are asked while the printer reports its trays (#4022)."""
    with patch.object(scheduler, "start_mapping_unjudged", MagicMock(return_value=False)):
        yield


@pytest.fixture
async def pinned_setup(printer_factory, archive_factory):
    printer = await printer_factory(name="X1C-1", model="X1C")
    archive = await archive_factory(printer.id)
    return printer, archive


class TestOneQuestion:
    async def test_a_missing_filament_is_asked_with_the_short_spools(self, async_client, db_session, pinned_setup):
        printer, archive = pinned_setup
        item = await _pinned(db_session, printer.id, archive.id)

        with (
            patch(f"{ROUTE}.compute_deficit_for_queue_item", AsyncMock(return_value=_short())),
            patch.object(scheduler, "missing_filament_for_start", AsyncMock(return_value=["PETG #2850E0"])),
            patch.object(scheduler, "mapping_for_start", AsyncMock(return_value=None)),
        ):
            response = await _start(async_client, item.id)

        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "unmatched_filament"
        assert detail["missing"] == ["PETG #2850E0"]
        assert [(d["slot_id"], d["required_grams"], d["remaining_grams"]) for d in detail["deficit"]] == [
            (1, 505.0, 196.0)
        ]
        await db_session.refresh(item)
        assert item.skip_filament_check is False

    async def test_only_short_still_asks_about_the_spool(self, async_client, db_session, pinned_setup):
        printer, archive = pinned_setup
        item = await _pinned(db_session, printer.id, archive.id)

        with (
            patch(f"{ROUTE}.compute_deficit_for_queue_item", AsyncMock(return_value=_short())),
            patch.object(scheduler, "missing_filament_for_start", AsyncMock(return_value=None)),
            patch.object(scheduler, "mapping_for_start", AsyncMock(return_value=None)),
        ):
            response = await _start(async_client, item.id)

        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "insufficient_filament"


class TestTheMappingAskedAbout:
    async def test_the_deficit_is_read_on_the_mapping_dispatch_would_use(self, async_client, db_session, pinned_setup):
        printer, archive = pinned_setup
        item = await _pinned(db_session, printer.id, archive.id)
        deficit = AsyncMock(return_value=_short())

        with (
            patch(f"{ROUTE}.compute_deficit_for_queue_item", deficit),
            patch.object(scheduler, "missing_filament_for_start", AsyncMock(return_value=None)),
            patch.object(scheduler, "mapping_for_start", AsyncMock(return_value=[1])),
        ):
            await _start(async_client, item.id)

        assert deficit.await_args.kwargs["ams_mapping"] == [1]

    async def test_print_anyway_stores_that_mapping(self, async_client, db_session, pinned_setup):
        """The stored [0] points at a tray the spools have moved away from."""
        printer, archive = pinned_setup
        item = await _pinned(db_session, printer.id, archive.id)

        with patch.object(scheduler, "mapping_for_start", AsyncMock(return_value=[1])):
            response = await _start(async_client, item.id, skip=True)

        assert response.status_code == 200, response.text
        await db_session.refresh(item)
        assert json.loads(item.ams_mapping) == [1]
        assert item.skip_filament_check is True

    async def test_an_unresolved_match_is_not_stored(self, async_client, db_session, pinned_setup):
        printer, archive = pinned_setup
        item = await _pinned(db_session, printer.id, archive.id)

        with patch.object(scheduler, "mapping_for_start", AsyncMock(return_value=[-1])):
            response = await _start(async_client, item.id, skip=True)

        assert response.status_code == 200, response.text
        await db_session.refresh(item)
        assert json.loads(item.ams_mapping) == [0]

    async def test_a_failing_mapping_check_does_not_break_start(self, async_client, db_session, pinned_setup):
        printer, archive = pinned_setup
        item = await _pinned(db_session, printer.id, archive.id)

        with patch.object(scheduler, "mapping_for_start", AsyncMock(side_effect=RuntimeError("boom"))):
            response = await _start(async_client, item.id, skip=True)

        assert response.status_code == 200, response.text
        await db_session.refresh(item)
        assert json.loads(item.ams_mapping) == [0]


class TestMappingForStart:
    """What the Start route asks about: the mapping dispatch reaches without the skip."""

    def _live(self, conflict, computed=None):
        return [
            patch(f"{SCHED}.printer_manager.get_status", MagicMock(return_value=object())),
            patch.object(scheduler, "_build_loaded_filaments", MagicMock(return_value=[{"x": 1}])),
            patch.object(scheduler, "_stored_mapping_conflict", AsyncMock(return_value=conflict)),
            patch.object(scheduler, "_fill_unresolved_slots", AsyncMock(return_value=None)),
            patch.object(scheduler, "_compute_ams_mapping_for_printer", AsyncMock(return_value=computed)),
        ]

    async def _ask(self, db_session, item, patches):
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            return await scheduler.mapping_for_start(db_session, item)

    async def test_a_stored_mapping_that_fits_is_kept(self, db_session, pinned_setup):
        printer, archive = pinned_setup
        item = await _pinned(db_session, printer.id, archive.id)

        assert await self._ask(db_session, item, self._live(None, [1])) == [0]

    async def test_a_stored_mapping_that_no_longer_fits_is_matched_again(self, db_session, pinned_setup):
        printer, archive = pinned_setup
        item = await _pinned(db_session, printer.id, archive.id)

        assert await self._ask(db_session, item, self._live("tray 0 holds PETG", [1])) == [1]

    async def test_a_job_released_with_print_anyway_keeps_its_mapping(self, db_session, pinned_setup):
        """A mapping may be a deliberate pick (a substituted material): not judged."""
        printer, archive = pinned_setup
        item = await _pinned(db_session, printer.id, archive.id, skip_filament_check=True)

        assert await self._ask(db_session, item, self._live("tray 0 holds PETG", [1])) is None


class TestJobWithVersions:
    async def test_each_versions_printers_are_asked(self, async_client, db_session, printer_factory):
        x1c = await printer_factory(name="X1C-1", model="X1C")
        p1s = await printer_factory(name="P1S-1", model="P1S")
        files = []
        for model in ("X1C", "P1S"):
            lib = LibraryFile(
                filename=f"job_{model}.gcode.3mf",
                file_path=f"/library/job_{model}.gcode.3mf",
                file_size=10,
                file_type="gcode.3mf",
                file_metadata={"sliced_for_model": model},
            )
            db_session.add(lib)
            await db_session.flush()
            files.append((model, lib.id))
        item = PrintQueueItem(
            printer_id=None,
            target_model=None,
            library_file_id=files[0][1],
            status="pending",
            position=1,
            waiting_reason=(
                "X1C: Waiting for filament: X1C-1: PLA in A1 (196 g left, needs 505 g); "
                "P1S: Waiting for filament: P1S-1: PLA in A1 (196 g left, needs 505 g)"
            ),
        )
        db_session.add(item)
        await db_session.flush()
        for position, (model, lib_id) in enumerate(files):
            db_session.add(
                PrintQueueVariant(queue_item_id=item.id, position=position, library_file_id=lib_id, target_model=model)
            )
        await db_session.commit()

        seen: list[tuple[int, str, int]] = []

        async def deficit(_db, checked, *, printer_id=None, ams_mapping=None, require_known=False):
            seen.append((printer_id, checked.target_model, checked.library_file_id))
            return _short(printer_id)

        scratch = async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False)
        with (
            patch(f"{SCHED}.async_session", scratch),
            patch(f"{SCHED}.compute_deficit_for_queue_item", side_effect=deficit),
            patch.object(scheduler, "_compute_ams_mapping_for_printer", AsyncMock(return_value=[0])),
            patch.object(scheduler, "_get_missing_filament_types", MagicMock(return_value=[])),
        ):
            response = await _start(async_client, item.id)

        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "insufficient_filament"
        assert [d["printer_name"] for d in detail["deficit"]] == ["X1C-1", "P1S-1"]
        # Each printer was asked with its own version's file folded on.
        assert seen == [(x1c.id, "X1C", files[0][1]), (p1s.id, "P1S", files[1][1])]
        # ...on a copy: the row itself is as it was.
        await db_session.refresh(item)
        assert item.target_model is None
        assert item.library_file_id == files[0][1]
        assert item.skip_filament_check is False
