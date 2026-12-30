"""Unit tests for the filament-deficit pre-dispatch check (#1496).

The check is the single source of truth that both ``POST /queue/{id}/start``
and the dispatch scheduler call before sending a print to the printer. Pin
the contract for the cases that matter:

* Internal-inventory mode: shortfall + sufficient + no assignment.
* AMS-mapping gating: a missing mapping means "not yet decided, skip".
* Disabled-warnings setting + missing printer (model-based item) + no
  source 3MF all short-circuit to "no deficit".
"""

from __future__ import annotations

import json
import logging
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.app.models.archive import PrintArchive
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.settings import Settings
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.services.filament_deficit import (
    FilamentDeficit,
    compute_deficit_for_queue_item,
)


def _write_3mf(file_path: Path, filaments: list[dict]) -> None:
    """Minimal 3MF that ``extract_filament_requirements`` can parse (flat shape)."""
    body = "".join(
        f'<filament id="{f["id"]}" type="{f["type"]}" color="{f["color"]}" '
        f'used_g="{f["used_g"]}" tray_info_idx="{f.get("tray_info_idx", "")}"/>'
        for f in filaments
    )
    config = f'<?xml version="1.0" encoding="utf-8"?><config>{body}</config>'
    with zipfile.ZipFile(file_path, "w") as zf:
        zf.writestr("Metadata/slice_info.config", config)


async def _setup_archive_3mf(db_session, tmp_path: Path, filaments: list[dict]) -> PrintArchive:
    """Create a 3MF on disk and a PrintArchive row pointing at it."""
    file_name = "model.3mf"
    file_path = tmp_path / file_name
    _write_3mf(file_path, filaments)
    archive = PrintArchive(
        filename=file_name,
        print_name="Test",
        # The helper resolves via app_settings.base_dir / file_path, but
        # storing the absolute path on the model also works because
        # ``Path / abs`` collapses to the absolute side.
        file_path=str(file_path),
        file_size=file_path.stat().st_size,
        status="completed",
    )
    db_session.add(archive)
    await db_session.commit()
    await db_session.refresh(archive)
    return archive


async def _setup_library_3mf(db_session, base_dir: Path, filaments: list[dict], *, absolute: bool = False):
    """Create a 3MF under ``base_dir`` and a LibraryFile row pointing at it.

    Mirrors production storage: the file lands in
    ``<base_dir>/archive/library/files/`` and the row stores the path
    *relative* to base_dir, exactly as ``library.py`` writes it (#2779).
    """
    from backend.app.models.library import LibraryFile

    rel_path = Path("archive/library/files/deficit_probe.gcode.3mf")
    abs_path = base_dir / rel_path
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    _write_3mf(abs_path, filaments)

    lib_file = LibraryFile(
        filename="deficit_probe.gcode.3mf",
        file_path=str(abs_path) if absolute else str(rel_path),
        file_type="3mf",
        file_size=abs_path.stat().st_size,
    )
    db_session.add(lib_file)
    await db_session.commit()
    await db_session.refresh(lib_file)
    return lib_file


async def _spool(
    db_session,
    *,
    label_weight: int,
    weight_used: float,
    color: str = "#000000",
    slicer_filament: str | None = None,
) -> Spool:
    spool = Spool(
        material="PLA",
        label_weight=label_weight,
        weight_used=weight_used,
        rgba=color,
        slicer_filament=slicer_filament,
    )
    db_session.add(spool)
    await db_session.commit()
    await db_session.refresh(spool)
    return spool


async def _assign(db_session, *, printer_id: int, spool_id: int, ams_id: int = 0, tray_id: int = 0) -> None:
    db_session.add(
        SpoolAssignment(
            spool_id=spool_id,
            printer_id=printer_id,
            ams_id=ams_id,
            tray_id=tray_id,
        )
    )
    await db_session.commit()


async def _queue_item(
    db_session,
    *,
    printer_id: int | None,
    archive: PrintArchive | None,
    ams_mapping: list[int] | None,
    plate_id: int | None = None,
    library_file=None,
) -> PrintQueueItem:
    item = PrintQueueItem(
        printer_id=printer_id,
        archive_id=archive.id if archive else None,
        library_file_id=library_file.id if library_file else None,
        ams_mapping=json.dumps(ams_mapping) if ams_mapping is not None else None,
        plate_id=plate_id,
        status="pending",
        manual_start=True,
    )
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item, ["archive", "library_file"])
    return item


class TestFilamentDeficit:
    @pytest.mark.asyncio
    async def test_returns_deficit_when_spool_too_light(self, db_session, printer_factory, tmp_path):
        """Spool with 30g remaining for a 100g print → one deficit row."""
        printer = await printer_factory()
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "100.0"}],
        )
        spool = await _spool(db_session, label_weight=1000, weight_used=970.0)  # 30g left
        await _assign(db_session, printer_id=printer.id, spool_id=spool.id, ams_id=0, tray_id=0)
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=[0])

        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            deficit = await compute_deficit_for_queue_item(db_session, item)

        assert len(deficit) == 1
        assert isinstance(deficit[0], FilamentDeficit)
        assert deficit[0].slot_id == 1
        assert deficit[0].required_grams == 100.0
        assert deficit[0].remaining_grams == 30.0
        assert deficit[0].filament_type == "PLA"

    @pytest.mark.asyncio
    async def test_returns_empty_when_spool_has_enough(self, db_session, printer_factory, tmp_path):
        printer = await printer_factory()
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "100.0"}],
        )
        spool = await _spool(db_session, label_weight=1000, weight_used=200.0)  # 800g left
        await _assign(db_session, printer_id=printer.id, spool_id=spool.id, ams_id=0, tray_id=0)
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=[0])

        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            deficit = await compute_deficit_for_queue_item(db_session, item)

        assert deficit == []

    @pytest.mark.asyncio
    async def test_returns_empty_when_ams_mapping_missing(self, db_session, printer_factory, tmp_path):
        """No mapping yet = scheduler hasn't decided which slot maps where."""
        printer = await printer_factory()
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "100.0"}],
        )
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=None)

        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            deficit = await compute_deficit_for_queue_item(db_session, item)

        assert deficit == []

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_printer_assigned(self, db_session, tmp_path):
        """Model-based queue items with no resolved printer_id can't be checked."""
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "100.0"}],
        )
        item = await _queue_item(db_session, printer_id=None, archive=archive, ams_mapping=[0])

        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            deficit = await compute_deficit_for_queue_item(db_session, item)

        assert deficit == []

    @pytest.mark.asyncio
    async def test_checks_a_printer_the_item_is_not_assigned_to(self, db_session, printer_factory, tmp_path):
        """The model-based matcher asks before assigning (#3137): the printer
        and mapping it passes are read, not the item's empty columns."""
        light = await printer_factory()
        full = await printer_factory()
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "100.0"}],
        )
        short_spool = await _spool(db_session, label_weight=1000, weight_used=970.0)  # 30g left
        await _assign(db_session, printer_id=light.id, spool_id=short_spool.id, ams_id=0, tray_id=1)
        full_spool = await _spool(db_session, label_weight=1000, weight_used=200.0)  # 800g left
        await _assign(db_session, printer_id=full.id, spool_id=full_spool.id, ams_id=0, tray_id=1)
        item = await _queue_item(db_session, printer_id=None, archive=archive, ams_mapping=None)

        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            on_light = await compute_deficit_for_queue_item(db_session, item, printer_id=light.id, ams_mapping=[1])
            on_full = await compute_deficit_for_queue_item(db_session, item, printer_id=full.id, ams_mapping=[1])

        assert [d.remaining_grams for d in on_light] == [30.0]
        assert on_full == []

    @pytest.mark.asyncio
    async def test_passed_mapping_wins_over_the_stored_one(self, db_session, printer_factory, tmp_path):
        printer = await printer_factory()
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "100.0"}],
        )
        short_spool = await _spool(db_session, label_weight=1000, weight_used=970.0)
        await _assign(db_session, printer_id=printer.id, spool_id=short_spool.id, ams_id=0, tray_id=0)
        full_spool = await _spool(db_session, label_weight=1000, weight_used=200.0)
        await _assign(db_session, printer_id=printer.id, spool_id=full_spool.id, ams_id=0, tray_id=1)
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=[0])

        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            stored = await compute_deficit_for_queue_item(db_session, item)
            passed = await compute_deficit_for_queue_item(db_session, item, ams_mapping=[1])

        assert len(stored) == 1
        assert passed == []

    @pytest.mark.asyncio
    async def test_require_known_reports_slots_it_cannot_measure(self, db_session, printer_factory, tmp_path):
        """Unknown amounts let a print through, except where the caller asks for
        them on record (#3137): a slot with no spool, and a slot with no tray."""
        printer = await printer_factory()
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [
                {"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "100.0"},
                {"id": "2", "type": "PLA", "color": "#000000", "used_g": "50.0"},
                {"id": "3", "type": "PLA", "color": "#FF0000", "used_g": "20.0"},
            ],
        )
        spool = await _spool(db_session, label_weight=1000, weight_used=200.0)
        await _assign(db_session, printer_id=printer.id, spool_id=spool.id, ams_id=0, tray_id=0)
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=None)

        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            lenient = await compute_deficit_for_queue_item(db_session, item, ams_mapping=[0, 1, -1])
            strict = await compute_deficit_for_queue_item(db_session, item, ams_mapping=[0, 1, -1], require_known=True)

        assert lenient == []
        assert sorted((d.slot_id, d.remaining_grams) for d in strict) == [(2, None), (3, None)]

    @pytest.mark.asyncio
    async def test_require_known_passes_a_printer_with_everything_on_record(
        self, db_session, printer_factory, tmp_path
    ):
        printer = await printer_factory()
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "100.0"}],
        )
        spool = await _spool(db_session, label_weight=1000, weight_used=200.0)
        await _assign(db_session, printer_id=printer.id, spool_id=spool.id, ams_id=0, tray_id=0)
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=[0])

        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            strict = await compute_deficit_for_queue_item(db_session, item, require_known=True)

        assert strict == []

    @pytest.mark.asyncio
    async def test_returns_empty_when_warnings_disabled(self, db_session, printer_factory, tmp_path):
        """Honour the disable_filament_warnings setting (#720 toggle)."""
        printer = await printer_factory()
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "100.0"}],
        )
        spool = await _spool(db_session, label_weight=1000, weight_used=970.0)
        await _assign(db_session, printer_id=printer.id, spool_id=spool.id)
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=[0])
        db_session.add(Settings(key="disable_filament_warnings", value="true"))
        await db_session.commit()

        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            deficit = await compute_deficit_for_queue_item(db_session, item)

        assert deficit == []

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_assignment(self, db_session, printer_factory, tmp_path):
        """Mapping points at a slot with no spool assigned → silent, not blocked."""
        printer = await printer_factory()
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "100.0"}],
        )
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=[0])

        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            deficit = await compute_deficit_for_queue_item(db_session, item)

        assert deficit == []

    @pytest.mark.asyncio
    async def test_library_file_with_relative_path_is_checked(self, db_session, printer_factory, tmp_path):
        """#2779: a Library-backed item stores its path relative to base_dir.

        Resolving it against the process working directory finds nothing, and
        "no source" is treated as "nothing to verify" — so the check returned
        no deficit and the scheduler dispatched onto a spool that could not
        finish the print. Every Slicer Pipeline item and everything queued via
        the Library's Add to queue is library-backed, so the guard was absent
        for all of them. Numbers are the reporter's: 20.5 g needed, 9 g left.
        """
        printer = await printer_factory()
        lib_file = await _setup_library_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "20.5"}],
        )
        assert not Path(lib_file.file_path).is_absolute()  # the shape that broke

        spool = await _spool(db_session, label_weight=1000, weight_used=991.0)  # 9g left
        await _assign(db_session, printer_id=printer.id, spool_id=spool.id, ams_id=0, tray_id=0)
        item = await _queue_item(
            db_session, printer_id=printer.id, archive=None, library_file=lib_file, ams_mapping=[0]
        )

        with patch("backend.app.services.filament_deficit.app_settings.base_dir", tmp_path):
            deficit = await compute_deficit_for_queue_item(db_session, item)

        assert len(deficit) == 1
        assert deficit[0].required_grams == 20.5
        assert deficit[0].remaining_grams == 9.0

    @pytest.mark.asyncio
    async def test_library_file_with_absolute_path_is_checked(self, db_session, printer_factory, tmp_path):
        """The other half of the resolver: a row that already holds an absolute
        path must not be joined onto base_dir a second time."""
        printer = await printer_factory()
        lib_file = await _setup_library_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "100.0"}],
            absolute=True,
        )
        spool = await _spool(db_session, label_weight=1000, weight_used=970.0)  # 30g left
        await _assign(db_session, printer_id=printer.id, spool_id=spool.id, ams_id=0, tray_id=0)
        item = await _queue_item(
            db_session, printer_id=printer.id, archive=None, library_file=lib_file, ams_mapping=[0]
        )

        # A base_dir the file is NOT under — joining it on would break the path.
        with patch("backend.app.services.filament_deficit.app_settings.base_dir", tmp_path / "elsewhere"):
            deficit = await compute_deficit_for_queue_item(db_session, item)

        assert len(deficit) == 1
        assert deficit[0].required_grams == 100.0

    @pytest.mark.asyncio
    async def test_missing_source_is_logged_not_just_skipped(self, db_session, printer_factory, caplog):
        """A source that is configured but absent still dispatches — the upload
        would fail seconds later anyway, and wedging the queue on a missing
        file is the worse trade. But it must not pass silently: skipping the
        check without a trace is what let #2779 go unnoticed for every
        library-backed item.
        """
        printer = await printer_factory()
        archive = PrintArchive(
            filename="ghost.3mf",
            file_path="/nonexistent/ghost.3mf",
            file_size=0,
            status="completed",
        )
        db_session.add(archive)
        await db_session.commit()
        await db_session.refresh(archive)
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=[0])

        with caplog.at_level(logging.WARNING, logger="backend.app.services.filament_deficit"):
            deficit = await compute_deficit_for_queue_item(db_session, item)

        assert deficit == []
        assert any("ghost.3mf" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_returns_empty_when_3mf_missing(self, db_session, printer_factory):
        printer = await printer_factory()
        archive = PrintArchive(
            filename="ghost.3mf",
            file_path="/nonexistent/ghost.3mf",
            file_size=0,
            status="completed",
        )
        db_session.add(archive)
        await db_session.commit()
        await db_session.refresh(archive)
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=[0])

        deficit = await compute_deficit_for_queue_item(db_session, item)

        assert deficit == []

    @pytest.mark.asyncio
    async def test_multi_slot_only_shorted_slot_returned(self, db_session, printer_factory, tmp_path):
        """One slot fine, one short — only the short slot is in the result."""
        printer = await printer_factory()
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [
                {"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "100.0"},
                {"id": "2", "type": "PETG", "color": "#000000", "used_g": "80.0"},
            ],
        )
        plenty = await _spool(db_session, label_weight=1000, weight_used=100.0)  # 900g
        shorted = await _spool(db_session, label_weight=1000, weight_used=950.0)  # 50g
        await _assign(db_session, printer_id=printer.id, spool_id=plenty.id, ams_id=0, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=shorted.id, ams_id=0, tray_id=1)
        item = await _queue_item(
            db_session,
            printer_id=printer.id,
            archive=archive,
            ams_mapping=[0, 1],  # slot 1 -> tray 0, slot 2 -> tray 1
        )

        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            deficit = await compute_deficit_for_queue_item(db_session, item)

        assert [d.slot_id for d in deficit] == [2]
        assert deficit[0].remaining_grams == 50.0
        assert deficit[0].required_grams == 80.0


class TestFilamentDeficitBackupAware:
    """#1762 — when AMS Filament Backup is ON, pool remaining grams across
    same-material spools on the printer (within the same extruder side on
    dual-nozzle models) before declaring a slot deficit.

    Reporter scenario: PLA Basic in AMS-1 slot 1 with 10 g left, same PLA
    Basic in AMS-2 slot 1 with 500 g left. Today's per-slot accounting
    blocks the print because slot 1 of AMS-1 is short. With backup ON,
    firmware switches mid-print, so the deficit shouldn't fire.
    """

    @staticmethod
    def _patch_status(
        *,
        printer_id: int,
        backup_on: bool,
        ams_extruder_map: dict | None = None,
        model: str | None = None,
        raw_data: dict | None = None,
    ):
        """Patch ``printer_manager.get_status`` + ``get_model`` for the test.

        ``raw_data`` is the printer's own tray report; without it every slot is
        keyed on its bound spool."""
        from types import SimpleNamespace
        from unittest.mock import patch as _patch

        fake_state = SimpleNamespace(
            ams_filament_backup=backup_on if backup_on is not None else None,
            ams_extruder_map=ams_extruder_map or {},
            raw_data=raw_data,
        )

        return [
            _patch(
                "backend.app.services.printer_manager.printer_manager.get_status",
                lambda pid: fake_state if pid == printer_id else None,
            ),
            _patch(
                "backend.app.services.printer_manager.printer_manager.get_model",
                lambda pid: model if pid == printer_id else None,
            ),
        ]

    @pytest.mark.asyncio
    async def test_backup_on_pool_covers_short_slot(self, db_session, printer_factory, tmp_path):
        """The reporter scenario: assigned slot is short, but the same
        material on a peer slot covers the print. With backup ON, no deficit."""
        printer = await printer_factory(model="X1C")
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#000000", "used_g": "200.0"}],
        )
        # Mapped slot: 10 g remaining, same Bambu preset as peer.
        short = await _spool(db_session, label_weight=1000, weight_used=990.0, slicer_filament="GFA00")
        # Peer slot on AMS-2: same preset, 500 g remaining.
        peer = await _spool(db_session, label_weight=1000, weight_used=500.0, slicer_filament="GFA00")
        await _assign(db_session, printer_id=printer.id, spool_id=short.id, ams_id=0, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=peer.id, ams_id=1, tray_id=0)
        item = await _queue_item(
            db_session,
            printer_id=printer.id,
            archive=archive,
            ams_mapping=[0],
        )

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=True, model="X1C")
        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            for p in patches:
                p.start()
            try:
                deficit = await compute_deficit_for_queue_item(db_session, item)
            finally:
                for p in patches:
                    p.stop()

        # Pool (10 + 500 = 510 g) covers the 200 g print → no deficit.
        assert deficit == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("external_only", [False, True])
    async def test_an_external_spool_only_job_has_no_backup(self, db_session, printer_factory, tmp_path, external_only):
        """The same material in the AMS is not there for such a job (#4128)."""
        printer = await printer_factory(model="X1C")
        archive = await _setup_archive_3mf(
            db_session, tmp_path, [{"id": "1", "type": "PLA", "color": "#000000", "used_g": "200.0"}]
        )
        short = await _spool(db_session, label_weight=1000, weight_used=990.0, slicer_filament="GFA00")
        peer = await _spool(db_session, label_weight=1000, weight_used=500.0, slicer_filament="GFA00")
        await _assign(db_session, printer_id=printer.id, spool_id=short.id, ams_id=0, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=peer.id, ams_id=1, tray_id=0)
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=[0])
        item.external_spool_only = external_only

        status, model = self._patch_status(printer_id=printer.id, backup_on=True, model="X1C")
        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")), status, model:
            deficit = await compute_deficit_for_queue_item(db_session, item)

        assert [d.remaining_grams for d in deficit] == ([10.0] if external_only else [])

    @pytest.mark.asyncio
    async def test_backup_on_pool_insufficient_emits_deficit(self, db_session, printer_factory, tmp_path):
        """Backup ON but the same-material pool across all slots is still
        too small for the print → deficit emitted (real shortfall)."""
        printer = await printer_factory(model="X1C")
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#000000", "used_g": "1500.0"}],
        )
        a = await _spool(db_session, label_weight=1000, weight_used=900.0, slicer_filament="GFA00")  # 100g
        b = await _spool(db_session, label_weight=1000, weight_used=700.0, slicer_filament="GFA00")  # 300g
        await _assign(db_session, printer_id=printer.id, spool_id=a.id, ams_id=0, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=b.id, ams_id=1, tray_id=0)
        item = await _queue_item(
            db_session,
            printer_id=printer.id,
            archive=archive,
            ams_mapping=[0],
        )

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=True, model="X1C")
        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            for p in patches:
                p.start()
            try:
                deficit = await compute_deficit_for_queue_item(db_session, item)
            finally:
                for p in patches:
                    p.stop()

        # Pool 400 g < required 1500 g → deficit fires.
        assert len(deficit) == 1
        assert deficit[0].slot_id == 1

    @pytest.mark.asyncio
    async def test_backup_on_different_materials_no_pool(self, db_session, printer_factory, tmp_path):
        """Backup ON, but the peer slot holds a DIFFERENT material — pool
        doesn't include it, deficit fires for the original short slot."""
        printer = await printer_factory(model="X1C")
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#FFFFFF", "used_g": "200.0"}],
        )
        # Assigned slot: PLA White preset GFA01, 10 g.
        short = await _spool(db_session, label_weight=1000, weight_used=990.0, color="#FFFFFF", slicer_filament="GFA01")
        # Peer: PLA Black, different preset (GFA00) — NOT a backup peer under the strict rule.
        peer = await _spool(db_session, label_weight=1000, weight_used=500.0, color="#000000", slicer_filament="GFA00")
        await _assign(db_session, printer_id=printer.id, spool_id=short.id, ams_id=0, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=peer.id, ams_id=1, tray_id=0)
        item = await _queue_item(
            db_session,
            printer_id=printer.id,
            archive=archive,
            ams_mapping=[0],
        )

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=True, model="X1C")
        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            for p in patches:
                p.start()
            try:
                deficit = await compute_deficit_for_queue_item(db_session, item)
            finally:
                for p in patches:
                    p.stop()

        # Pool for white = 10 g, required = 200 g → deficit.
        assert len(deficit) == 1
        assert deficit[0].slot_id == 1
        assert deficit[0].remaining_grams == 10.0

    @pytest.mark.asyncio
    async def test_backup_off_falls_back_to_per_slot_accounting(self, db_session, printer_factory, tmp_path):
        """When backup is OFF the new code path must be a strict no-op vs.
        the pre-#1762 per-slot accounting. Identical inputs to the
        ``pool_covers_short_slot`` case but with backup OFF — deficit fires."""
        printer = await printer_factory(model="X1C")
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#000000", "used_g": "200.0"}],
        )
        short = await _spool(db_session, label_weight=1000, weight_used=990.0, slicer_filament="GFA00")
        peer = await _spool(db_session, label_weight=1000, weight_used=500.0, slicer_filament="GFA00")
        await _assign(db_session, printer_id=printer.id, spool_id=short.id, ams_id=0, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=peer.id, ams_id=1, tray_id=0)
        item = await _queue_item(
            db_session,
            printer_id=printer.id,
            archive=archive,
            ams_mapping=[0],
        )

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=False, model="X1C")
        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            for p in patches:
                p.start()
            try:
                deficit = await compute_deficit_for_queue_item(db_session, item)
            finally:
                for p in patches:
                    p.stop()

        # Backup OFF → per-slot accounting → slot 1 has 10 g, needs 200 g.
        assert len(deficit) == 1
        assert deficit[0].remaining_grams == 10.0

    @pytest.mark.asyncio
    async def test_backup_on_dual_extruder_scopes_pool_per_side(self, db_session, printer_factory, tmp_path):
        """Dual-extruder printer (H2D): peer slot on the OPPOSITE extruder
        does NOT count toward the pool — firmware can't cross. Deficit fires."""
        printer = await printer_factory(model="O1D")  # H2D internal code
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#000000", "used_g": "200.0"}],
        )
        short = await _spool(db_session, label_weight=1000, weight_used=990.0, slicer_filament="GFA00")
        peer_other_side = await _spool(db_session, label_weight=1000, weight_used=500.0, slicer_filament="GFA00")
        # AMS 0 is on extruder 0 (right). AMS 1 is on extruder 1 (left).
        await _assign(db_session, printer_id=printer.id, spool_id=short.id, ams_id=0, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=peer_other_side.id, ams_id=1, tray_id=0)
        item = await _queue_item(
            db_session,
            printer_id=printer.id,
            archive=archive,
            ams_mapping=[0],
        )

        patches = TestFilamentDeficitBackupAware._patch_status(
            printer_id=printer.id,
            backup_on=True,
            ams_extruder_map={"0": 0, "1": 1},
            model="O1D",
        )
        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            for p in patches:
                p.start()
            try:
                deficit = await compute_deficit_for_queue_item(db_session, item)
            finally:
                for p in patches:
                    p.stop()

        # Pool for extruder 0 = 10 g (peer on extruder 1 is unreachable) <
        # required 200 g → deficit.
        assert len(deficit) == 1
        assert deficit[0].slot_id == 1

    @pytest.mark.asyncio
    async def test_backup_on_no_preset_never_pairs(self, db_session, printer_factory, tmp_path):
        """Strict rule: two user-tagged spools with no slicer_filament preset
        must NEVER pair, even when material + colour match. Mirrors Bambu
        firmware: the backup decision relies on the Bambu Lab preset ID, so
        generic spools without one can't be trusted to switch."""
        printer = await printer_factory(model="X1C")
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#000000", "used_g": "200.0"}],
        )
        # Both spools: material PLA, colour black, NO preset → unique keys.
        short = await _spool(db_session, label_weight=1000, weight_used=990.0)
        peer_no_preset = await _spool(db_session, label_weight=1000, weight_used=500.0)
        await _assign(db_session, printer_id=printer.id, spool_id=short.id, ams_id=0, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=peer_no_preset.id, ams_id=1, tray_id=0)
        item = await _queue_item(
            db_session,
            printer_id=printer.id,
            archive=archive,
            ams_mapping=[0],
        )

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=True, model="X1C")
        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            for p in patches:
                p.start()
            try:
                deficit = await compute_deficit_for_queue_item(db_session, item)
            finally:
                for p in patches:
                    p.stop()

        # No preset means no pool — slot 1's 10 g vs 200 g required → deficit.
        assert len(deficit) == 1
        assert deficit[0].slot_id == 1
        assert deficit[0].remaining_grams == 10.0

    @pytest.mark.asyncio
    async def test_backup_on_same_preset_different_colors_does_not_pair(self, db_session, printer_factory, tmp_path):
        """STRICT colour rule: two spools sharing the same Bambu preset ID
        but DIFFERENT colours must NOT pool. Three PETG HF spools in
        different colours can't back each other up — the firmware would
        switch material correctly but the print would change colour
        mid-run. Pool is per-(preset, colour)."""
        printer = await printer_factory(model="X1C")
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#000000", "used_g": "200.0"}],
        )
        # Assigned slot: PLA Basic + GFA00 + BLACK, only 10 g left.
        short = await _spool(db_session, label_weight=1000, weight_used=990.0, color="#000000", slicer_filament="GFA00")
        # Peer slot: same GFA00 profile but WHITE — must not pool.
        peer_diff_color = await _spool(
            db_session, label_weight=1000, weight_used=500.0, color="#FFFFFF", slicer_filament="GFA00"
        )
        await _assign(db_session, printer_id=printer.id, spool_id=short.id, ams_id=0, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=peer_diff_color.id, ams_id=1, tray_id=0)
        item = await _queue_item(
            db_session,
            printer_id=printer.id,
            archive=archive,
            ams_mapping=[0],
        )

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=True, model="X1C")
        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            for p in patches:
                p.start()
            try:
                deficit = await compute_deficit_for_queue_item(db_session, item)
            finally:
                for p in patches:
                    p.stop()

        # Pool for (GFA00, black) = 10 g; required = 200 g → deficit.
        assert len(deficit) == 1
        assert deficit[0].slot_id == 1
        assert deficit[0].remaining_grams == 10.0

    @pytest.mark.asyncio
    async def test_backup_on_color_alpha_normalized(self, db_session, printer_factory, tmp_path):
        """Colour normalisation: 6-char hex matches 8-char hex of the same
        RGB. ``000000`` and ``000000FF`` should both resolve to BLACK."""
        printer = await printer_factory(model="X1C")
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#000000", "used_g": "200.0"}],
        )
        short = await _spool(db_session, label_weight=1000, weight_used=990.0, color="#000000", slicer_filament="GFA00")
        # Same colour but expressed with explicit alpha.
        peer = await _spool(db_session, label_weight=1000, weight_used=500.0, color="000000FF", slicer_filament="GFA00")
        await _assign(db_session, printer_id=printer.id, spool_id=short.id, ams_id=0, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=peer.id, ams_id=1, tray_id=0)
        item = await _queue_item(
            db_session,
            printer_id=printer.id,
            archive=archive,
            ams_mapping=[0],
        )

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=True, model="X1C")
        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            for p in patches:
                p.start()
            try:
                deficit = await compute_deficit_for_queue_item(db_session, item)
            finally:
                for p in patches:
                    p.stop()

        # Pool (10 + 500 = 510 g) covers 200 g → no deficit.
        assert deficit == []


class TestBuildSlotMaterials:
    """``build_slot_materials`` is the pool the backup accounting draws on, and
    the payload ``GET /printers/{id}/inventory-remain`` hands the PrintModal.

    The modal used to resolve spools itself and knew nothing about AMS Filament
    Backup, so it blocked prints the dispatcher would have run — two full eSUN
    spools in A3/A4, 1441 g needed, "A3: needs 1441g, remaining 1000g". Both
    sides now group on the keys this builder emits, so the modal's warning and
    the dispatcher's 409 cannot disagree about what backs what up.
    """

    @pytest.mark.asyncio
    async def test_internal_mode_emits_shared_key_for_same_preset_and_colour(self, db_session, printer_factory):
        """The reporter's slots: same preset, same colour, adjacent trays."""
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="H2D")
        a3 = await _spool(db_session, label_weight=1000, weight_used=0.0, color="616777FF", slicer_filament="PFUS6488")
        a4 = await _spool(db_session, label_weight=1000, weight_used=0.0, color="#616777", slicer_filament="PFUS6488")
        await _assign(db_session, printer_id=printer.id, spool_id=a3.id, ams_id=0, tray_id=2)
        await _assign(db_session, printer_id=printer.id, spool_id=a4.id, ams_id=0, tray_id=3)

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=True, model="H2D")
        for p in patches:
            p.start()
        try:
            slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        by_tray = {s.global_tray_id: s for s in slots}
        assert set(by_tray) == {2, 3}
        assert by_tray[2].material_key == by_tray[3].material_key
        assert by_tray[2].remaining_grams == 1000.0
        # Pooled, the two cover the 1441 g the modal refused to start.
        assert sum(s.remaining_grams for s in slots) == 2000.0

    @pytest.mark.asyncio
    async def test_internal_mode_separates_colours_and_presetless_spools(self, db_session, printer_factory):
        """Different colour, and no preset at all, must never share a key."""
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="X1C")
        black = await _spool(db_session, label_weight=1000, weight_used=0.0, color="#000000", slicer_filament="GFA00")
        white = await _spool(db_session, label_weight=1000, weight_used=0.0, color="#FFFFFF", slicer_filament="GFA00")
        untagged_a = await _spool(db_session, label_weight=1000, weight_used=0.0, color="#000000")
        untagged_b = await _spool(db_session, label_weight=1000, weight_used=0.0, color="#000000")
        for idx, spool in enumerate((black, white, untagged_a, untagged_b)):
            await _assign(db_session, printer_id=printer.id, spool_id=spool.id, ams_id=0, tray_id=idx)

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=True, model="X1C")
        for p in patches:
            p.start()
        try:
            slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        keys = [s.material_key for s in sorted(slots, key=lambda s: s.global_tray_id)]
        assert len(set(keys)) == 4, keys

    @pytest.mark.asyncio
    async def test_internal_mode_scopes_extruder_on_dual_nozzle(self, db_session, printer_factory):
        """Same material on opposite sides of an H2D can't back each other up."""
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="H2D")
        right = await _spool(db_session, label_weight=1000, weight_used=0.0, slicer_filament="GFA00")
        left = await _spool(db_session, label_weight=1000, weight_used=0.0, slicer_filament="GFA00")
        await _assign(db_session, printer_id=printer.id, spool_id=right.id, ams_id=0, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=left.id, ams_id=1, tray_id=0)

        patches = TestFilamentDeficitBackupAware._patch_status(
            printer_id=printer.id, backup_on=True, ams_extruder_map={"0": 0, "1": 1}, model="H2D"
        )
        for p in patches:
            p.start()
        try:
            slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        by_tray = {s.global_tray_id: s for s in slots}
        assert by_tray[0].material_key == by_tray[4].material_key  # same material...
        assert {by_tray[0].extruder, by_tray[4].extruder} == {0, 1}  # ...different side

    @pytest.mark.asyncio
    async def test_internal_mode_omits_slots_with_no_usable_weight(self, db_session, printer_factory):
        """A binding with no label weight is unknown, not empty — omit it so the
        client can't read a missing slot as a zero-gram one."""
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="X1C")
        unweighed = await _spool(db_session, label_weight=0, weight_used=0.0, slicer_filament="GFA00")
        ok = await _spool(db_session, label_weight=1000, weight_used=250.0, slicer_filament="GFA00")
        await _assign(db_session, printer_id=printer.id, spool_id=unweighed.id, ams_id=0, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=ok.id, ams_id=0, tray_id=1)

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=True, model="X1C")
        for p in patches:
            p.start()
        try:
            slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        assert [(s.global_tray_id, s.remaining_grams) for s in slots] == [(1, 750.0)]

    @pytest.mark.asyncio
    async def test_external_and_ht_slots_get_the_frontend_tray_numbering(self, db_session, printer_factory):
        """``global_tray_id`` must match the client's ``getGlobalTrayId`` or the
        modal looks up the wrong slot: 254+ for external, unit id for AMS-HT."""
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="X1C")
        ht = await _spool(db_session, label_weight=1000, weight_used=0.0, slicer_filament="GFA00")
        ext = await _spool(db_session, label_weight=1000, weight_used=0.0, slicer_filament="GFA01")
        await _assign(db_session, printer_id=printer.id, spool_id=ht.id, ams_id=128, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=ext.id, ams_id=255, tray_id=0)

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=True, model="X1C")
        for p in patches:
            p.start()
        try:
            slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        assert sorted(s.global_tray_id for s in slots) == [128, 254]

    @pytest.mark.asyncio
    async def test_spoolman_mode_pools_on_filament_id_and_colour(self, db_session, printer_factory):
        """Spoolman parity: same catalog filament + colour → one pool key."""
        from unittest.mock import AsyncMock

        from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="H2D")
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        for tray_id, spool_id in ((2, 68), (3, 69)):
            db_session.add(
                SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=tray_id, spoolman_spool_id=spool_id)
            )
        await db_session.commit()

        spools = {
            68: {"id": 68, "remaining_weight": 1000.0, "filament": {"id": 7, "color_hex": "616777"}},
            # Same catalog entry, colour spelled with alpha, weight via used_weight.
            69: {"id": 69, "used_weight": 0.0, "filament": {"id": 7, "weight": 1000.0, "color_hex": "616777FF"}},
        }
        client = AsyncMock()
        client.get_spool = AsyncMock(side_effect=lambda sid: spools[sid])

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=True, model="H2D")
        for p in patches:
            p.start()
        try:
            with patch(
                "backend.app.services.spoolman.get_spoolman_client",
                AsyncMock(return_value=client),
            ):
                slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        assert len({s.material_key for s in slots}) == 1
        assert sum(s.remaining_grams for s in slots) == 2000.0

    @pytest.mark.asyncio
    async def test_spoolman_unreachable_returns_no_slots(self, db_session, printer_factory):
        """A Spoolman blip must read as "nothing to verify", never as an empty
        AMS — the modal would otherwise warn on every slot while it's down."""
        from unittest.mock import AsyncMock

        from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="X1C")
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        db_session.add(SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=0, spoolman_spool_id=1))
        await db_session.commit()

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=True, model="X1C")
        for p in patches:
            p.start()
        try:
            with patch(
                "backend.app.services.spoolman.get_spoolman_client",
                AsyncMock(return_value=None),
            ):
                slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        assert slots == []


class TestSlotSpoolIdentity:
    """The display half of ``build_slot_materials``.

    A tray record has no brand field, and ``tray_sub_brands`` stays empty for
    anything that isn't a Bambu spool, so a client naming a slot from telemetry
    alone has only the type and a colour hex — which it resolves against
    Bambu's own colour catalogue. The reporter's Devil Design PLA Basic Orange
    therefore read as "PLA (Sunflower Yellow)" in the print dialog while the
    printer card, which reads the assignment, named it correctly.

    Descriptive only: nothing here takes part in matching, which stays on the
    printer's telemetry so the dialog and the dispatcher cannot disagree.
    """

    @pytest.mark.asyncio
    async def test_internal_mode_carries_what_the_printer_cannot_say(self, db_session, printer_factory):
        """Brand and subtype exist nowhere in the telemetry for a third-party spool."""
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="H2C")
        spool = Spool(
            brand="Devil Design",
            material="PLA",
            subtype="Basic",
            color_name="Orange",
            rgba="FEC600FF",
            label_weight=1000,
            weight_used=0.0,
        )
        db_session.add(spool)
        await db_session.commit()
        await db_session.refresh(spool)
        await _assign(db_session, printer_id=printer.id, spool_id=spool.id, ams_id=2, tray_id=0)

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=False, model="H2C")
        for p in patches:
            p.start()
        try:
            slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        assert len(slots) == 1
        identity = slots[0].spool
        assert identity is not None
        assert identity.to_dict() == {
            "brand": "Devil Design",
            "material": "PLA",
            "subtype": "Basic",
            # The hex is FEC600, which is also Bambu's "Sunflower Yellow" —
            # naming this slot from the hex is exactly the bug.
            "color_name": "Orange",
            "rgba": "FEC600FF",
            # A plain single-colour spool: nothing extra to draw (#3159).
            "extra_colors": None,
            "effect_type": None,
        }

    @pytest.mark.asyncio
    async def test_internal_mode_carries_the_rest_of_the_colour(self, db_session, printer_factory):
        """A tray record holds one hex, so the binding is the only source for the rest.

        Without this the Print dialog's slot picker (#3159) draws a two-tone or
        glittery spool as its base colour -- the one comparison the picker
        exists to make, made against the wrong swatch.
        """
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="H2C")
        spool = Spool(
            brand="eSUN",
            material="PLA",
            subtype="Multicolor",
            color_name="Rainbow",
            rgba="FF0000FF",
            extra_colors="00FF00,0000FF",
            effect_type="Glitter",
            label_weight=1000,
            weight_used=0.0,
        )
        db_session.add(spool)
        await db_session.commit()
        await db_session.refresh(spool)
        await _assign(db_session, printer_id=printer.id, spool_id=spool.id, ams_id=2, tray_id=0)

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=False, model="H2C")
        for p in patches:
            p.start()
        try:
            slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        identity = slots[0].spool
        assert identity is not None
        assert identity.extra_colors == "00FF00,0000FF"
        assert identity.effect_type == "Glitter"

    @pytest.mark.asyncio
    async def test_blank_fields_become_null_so_the_client_can_fall_back(self, db_session, printer_factory):
        """Per-field, not all-or-nothing: an unnamed colour still falls back to
        the catalogue lookup while the brand and subtype come from the spool."""
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="H2C")
        spool = Spool(
            brand="  ",
            material="PLA",
            subtype="Silk+",
            color_name=None,
            rgba="5F6367FF",
            label_weight=1000,
            weight_used=0.0,
        )
        db_session.add(spool)
        await db_session.commit()
        await db_session.refresh(spool)
        await _assign(db_session, printer_id=printer.id, spool_id=spool.id, ams_id=0, tray_id=2)

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=False, model="H2C")
        for p in patches:
            p.start()
        try:
            slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        identity = slots[0].spool
        assert identity is not None
        assert identity.brand is None
        assert identity.color_name is None
        assert identity.subtype == "Silk+"

    @pytest.mark.asyncio
    async def test_spoolman_mode_reaches_the_same_shape(self, db_session, printer_factory):
        """Parity (#1390): brand off the nested vendor, subtype from the
        filament name with its material prefix stripped. Derived through
        ``_map_spoolman_spool`` rather than re-read here, which is what stops
        the two inventory modes drifting apart."""
        from unittest.mock import AsyncMock

        from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="H2C")
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        db_session.add(SpoolmanSlotAssignment(printer_id=printer.id, ams_id=2, tray_id=0, spoolman_spool_id=42))
        await db_session.commit()

        client = AsyncMock()
        client.get_spool = AsyncMock(
            return_value={
                "id": 42,
                "remaining_weight": 800.0,
                "extra": {"bambu_color_name": '"Orange"'},
                "filament": {
                    "id": 7,
                    "name": "PLA Basic",
                    "material": "PLA",
                    "color_hex": "FEC600",
                    "weight": 1000,
                    "vendor": {"id": 3, "name": "Devil Design"},
                },
            }
        )

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=False, model="H2C")
        for p in patches:
            p.start()
        try:
            with patch(
                "backend.app.services.spoolman.get_spoolman_client",
                AsyncMock(return_value=client),
            ):
                slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        identity = slots[0].spool
        assert identity is not None
        assert identity.brand == "Devil Design"
        assert identity.material == "PLA"
        assert identity.subtype == "Basic"
        assert identity.color_name == "Orange"
        assert identity.rgba == "FEC600FF"

    @pytest.mark.asyncio
    async def test_spoolman_synthesised_colour_name_is_dropped(self, db_session, printer_factory):
        """Spoolman has no colour-name field, so `_map_spoolman_spool` falls
        back to the subtype when nothing is stored. That reads fine in an
        inventory list and badly as a colour — "Devil Design PLA Basic
        (Basic)". Withheld, so the client names the hex as it did before."""
        from unittest.mock import AsyncMock

        from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="H2C")
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        db_session.add(SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=0, spoolman_spool_id=9))
        await db_session.commit()

        client = AsyncMock()
        # No extra.bambu_color_name and no filament.color_name — the two places
        # a real one can come from.
        client.get_spool = AsyncMock(
            return_value={
                "id": 9,
                "remaining_weight": 500.0,
                "filament": {
                    "id": 2,
                    "name": "PLA Basic",
                    "material": "PLA",
                    "color_hex": "FEC600",
                    "vendor": {"id": 1, "name": "Devil Design"},
                },
            }
        )

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=False, model="H2C")
        for p in patches:
            p.start()
        try:
            with patch(
                "backend.app.services.spoolman.get_spoolman_client",
                AsyncMock(return_value=client),
            ):
                slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        identity = slots[0].spool
        assert identity is not None
        assert identity.subtype == "Basic"
        assert identity.color_name is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            {"id": 1, "remaining_weight": 500.0, "filament": "PLA"},
            {"id": 1, "remaining_weight": 500.0, "filament": {"id": 2}, "extra": "nope"},
            {"id": 1, "remaining_weight": 500.0, "filament": {"id": 2}, "extra": {"tag": 12345}},
            {"id": 1, "remaining_weight": 500.0, "filament": {"id": 2, "color_hex": 255}},
            {"id": 1, "remaining_weight": 500.0, "filament": {"id": 2, "vendor": ["x"]}},
        ],
        ids=["filament-not-a-dict", "extra-not-a-dict", "tag-not-a-str", "hex-not-a-str", "vendor-not-a-dict"],
    )
    async def test_malformed_spoolman_payload_cannot_break_a_dispatch(self, db_session, printer_factory, payload):
        """Naming a slot must never cost a queue start.

        ``build_slot_materials`` is on the dispatch path — every queue start
        runs it through ``compute_deficit_for_queue_item``. The mapper walks a
        dozen nested wire fields, and each of these arrives as the wrong type
        and raises AttributeError, not ValueError.
        """
        from unittest.mock import AsyncMock

        from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="X1C")
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        db_session.add(SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=0, spoolman_spool_id=1))
        await db_session.commit()

        client = AsyncMock()
        client.get_spool = AsyncMock(return_value=payload)

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=False, model="X1C")
        for p in patches:
            p.start()
        try:
            with patch(
                "backend.app.services.spoolman.get_spoolman_client",
                AsyncMock(return_value=client),
            ):
                slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        # The slot keeps its grams — only the name is lost.
        assert len(slots) == 1
        assert slots[0].remaining_grams == 500.0
        assert slots[0].spool is None

    @pytest.mark.asyncio
    async def test_unreadable_spoolman_spool_keeps_the_slot_but_drops_the_name(self, db_session, printer_factory):
        """A spool we cannot describe must not cost the slot its place in the
        pool — the backup accounting still needs its grams. The client falls
        back to telemetry for the name, exactly as before this existed."""
        from unittest.mock import AsyncMock

        from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="X1C")
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        db_session.add(SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=0, spoolman_spool_id=5))
        await db_session.commit()

        client = AsyncMock()
        # No id — `_map_spoolman_spool` raises, and only the naming is lost.
        client.get_spool = AsyncMock(return_value={"remaining_weight": 500.0, "filament": {"id": 1}})

        patches = TestFilamentDeficitBackupAware._patch_status(printer_id=printer.id, backup_on=False, model="X1C")
        for p in patches:
            p.start()
        try:
            with patch(
                "backend.app.services.spoolman.get_spoolman_client",
                AsyncMock(return_value=client),
            ):
                slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        assert len(slots) == 1
        assert slots[0].remaining_grams == 500.0
        assert slots[0].spool is None
        assert slots[0].to_dict()["spool"] is None


def _tray(tray_id: int, *, preset: str = "GFA10", color: str = "AFB1AEFF", tray_type: str = "PLA") -> dict:
    return {"id": str(tray_id), "tray_type": tray_type, "tray_info_idx": preset, "tray_color": color}


class TestBackupPoolKeys:
    """#1824: two PLA Tough+ Gray spools, B3 with 142 g and A4 with 1000 g, a
    194 g print, AMS Filament Backup ON — and Start refused with "Insufficient
    filament for the assigned spool" while the printer itself listed both for
    Auto Refill. A4 was created from its RFID tag ("GFA10"); B3 had been set up
    another way, and the pool compared the two spool rows' preset text."""

    REPORTER_RAW = {"ams": [{"id": "0", "tray": [_tray(3)]}, {"id": "1", "tray": [_tray(2)]}]}

    async def _reporter_setup(self, db_session, printer_factory, tmp_path, *, b3_preset: str):
        printer = await printer_factory(model="X1C")
        archive = await _setup_archive_3mf(
            db_session,
            tmp_path,
            [{"id": "1", "type": "PLA", "color": "#AFB1AE", "used_g": "194.0"}],
        )
        b3 = await _spool(db_session, label_weight=1000, weight_used=857.52, color="#AFB1AE", slicer_filament=b3_preset)
        a4 = await _spool(db_session, label_weight=1000, weight_used=0.0, color="AFB1AEFF", slicer_filament="GFA10")
        await _assign(db_session, printer_id=printer.id, spool_id=b3.id, ams_id=1, tray_id=2)
        await _assign(db_session, printer_id=printer.id, spool_id=a4.id, ams_id=0, tray_id=3)
        # Prefer-lowest picked B3 (global tray 6), as in the reporter's log.
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=[6])
        return printer, item

    async def _deficit(self, db_session, printer, item, raw_data):
        patches = TestFilamentDeficitBackupAware._patch_status(
            printer_id=printer.id, backup_on=True, model="X1C", raw_data=raw_data
        )
        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            for p in patches:
                p.start()
            try:
                return await compute_deficit_for_queue_item(db_session, item)
            finally:
                for p in patches:
                    p.stop()

    async def _slots(self, db_session, printer, raw_data, model="X1C"):
        from backend.app.services.filament_deficit import build_slot_materials

        patches = TestFilamentDeficitBackupAware._patch_status(
            printer_id=printer.id, backup_on=True, model=model, raw_data=raw_data
        )
        for p in patches:
            p.start()
        try:
            return {s.global_tray_id: s for s in await build_slot_materials(db_session, printer.id)}
        finally:
            for p in patches:
                p.stop()

    @pytest.mark.asyncio
    async def test_pools_on_what_the_printer_reports(self, db_session, printer_factory, tmp_path):
        """B3 bound to a user preset, A4 to the RFID id: the printer reports both
        trays as GFA10 in the same grey, so they pool and 1142 g covers 194 g."""
        printer, item = await self._reporter_setup(
            db_session, printer_factory, tmp_path, b3_preset="PFUSaae244ee3ae94c"
        )
        assert await self._deficit(db_session, printer, item, self.REPORTER_RAW) == []

    @pytest.mark.asyncio
    async def test_picker_and_rfid_presets_pool_without_a_report(self, db_session, printer_factory, tmp_path):
        """Where the printer reports no trays, the bound spools decide: the picker's
        setting_id and the tag's filament_id name the same filament."""
        printer, item = await self._reporter_setup(db_session, printer_factory, tmp_path, b3_preset="GFSA10_02")
        assert await self._deficit(db_session, printer, item, None) == []

    @pytest.mark.asyncio
    async def test_reported_colours_that_differ_do_not_pool(self, db_session, printer_factory, tmp_path):
        """The printer is the judge both ways: spool rows that agree do not pool
        trays it reports in different colours."""
        printer, item = await self._reporter_setup(db_session, printer_factory, tmp_path, b3_preset="GFA10")
        raw = {"ams": [{"id": "0", "tray": [_tray(3, color="000000FF")]}, {"id": "1", "tray": [_tray(2)]}]}
        deficit = await self._deficit(db_session, printer, item, raw)
        assert [(d.ams_id, d.tray_id) for d in deficit] == [(1, 2)]

    @pytest.mark.asyncio
    async def test_reported_tray_without_a_preset_does_not_pool(self, db_session, printer_factory, tmp_path):
        printer, item = await self._reporter_setup(db_session, printer_factory, tmp_path, b3_preset="GFA10")
        raw = {"ams": [{"id": "0", "tray": [_tray(3, preset="")]}, {"id": "1", "tray": [_tray(2, preset="")]}]}
        deficit = await self._deficit(db_session, printer, item, raw)
        assert [(d.ams_id, d.tray_id) for d in deficit] == [(1, 2)]

    @pytest.mark.asyncio
    async def test_reported_empty_tray_does_not_pool(self, db_session, printer_factory, tmp_path):
        """A spool still bound to a slot the printer reports empty is not loaded."""
        printer, item = await self._reporter_setup(db_session, printer_factory, tmp_path, b3_preset="GFA10")
        raw = {"ams": [{"id": "0", "tray": [_tray(3, tray_type="")]}, {"id": "1", "tray": [_tray(2)]}]}
        deficit = await self._deficit(db_session, printer, item, raw)
        assert [(d.ams_id, d.tray_id) for d in deficit] == [(1, 2)]

    @pytest.mark.asyncio
    async def test_print_dialog_pool_uses_the_same_keys(self, db_session, printer_factory, tmp_path):
        """``inventory-remain`` hands the Print dialog these keys; they must pool
        the same two slots the dispatcher does."""
        printer, _ = await self._reporter_setup(db_session, printer_factory, tmp_path, b3_preset="PFUSaae244ee3ae94c")
        slots = await self._slots(db_session, printer, self.REPORTER_RAW)
        assert slots[3].material_key == slots[6].material_key

    @pytest.mark.asyncio
    async def test_external_tray_reported_as_a_dict(self, db_session, printer_factory):
        """Some firmware sends ``vt_tray`` as one object rather than a list."""
        printer = await printer_factory(model="X1C")
        ext = await _spool(db_session, label_weight=1000, weight_used=0.0, color="#AFB1AE", slicer_filament="PFUS1")
        ams = await _spool(db_session, label_weight=1000, weight_used=0.0, color="#AFB1AE", slicer_filament="GFA10")
        await _assign(db_session, printer_id=printer.id, spool_id=ext.id, ams_id=255, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=ams.id, ams_id=0, tray_id=0)
        raw = {"ams": [{"id": "0", "tray": [_tray(0)]}], "vt_tray": {"id": "254", **_tray(254)}}
        slots = await self._slots(db_session, printer, raw)
        assert slots[254].material_key == slots[0].material_key

    @pytest.mark.asyncio
    async def test_malformed_report_falls_back_to_the_spools(self, db_session, printer_factory):
        printer = await printer_factory(model="X1C")
        # A colour no tray reports, so a key read off the report would show.
        a = await _spool(db_session, label_weight=1000, weight_used=0.0, color="#123456", slicer_filament="GFA10")
        b = await _spool(db_session, label_weight=1000, weight_used=0.0, color="#123456", slicer_filament="PFUS1")
        await _assign(db_session, printer_id=printer.id, spool_id=a.id, ams_id=0, tray_id=0)
        await _assign(db_session, printer_id=printer.id, spool_id=b.id, ams_id=0, tray_id=1)
        # Each unusable entry would key tray 0 or 1 alike if it were read.
        raw = {
            "ams": [
                "junk",
                {"id": None, "tray": [_tray(0), _tray(1)]},
                {"id": "0", "tray": [None, {**_tray(0), "id": "x"}]},
            ]
        }
        slots = await self._slots(db_session, printer, raw)
        assert slots[0].material_key == "preset:GFA10|color:123456"
        assert slots[1].material_key == "preset:PFUS1|color:123456"

    @pytest.mark.asyncio
    async def test_spoolman_mode_pools_on_what_the_printer_reports(self, db_session, printer_factory):
        """Parity: two Spoolman catalogue entries for the same filament pool when
        the printer reports the trays alike."""
        from unittest.mock import AsyncMock

        from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment

        printer = await printer_factory(model="X1C")
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        for (ams_id, tray_id), spool_id in (((1, 2), 68), ((0, 3), 69)):
            db_session.add(
                SpoolmanSlotAssignment(
                    printer_id=printer.id, ams_id=ams_id, tray_id=tray_id, spoolman_spool_id=spool_id
                )
            )
        await db_session.commit()
        spools = {
            68: {"id": 68, "remaining_weight": 142.0, "filament": {"id": 7, "color_hex": "AFB1AE"}},
            69: {"id": 69, "remaining_weight": 1000.0, "filament": {"id": 8, "color_hex": "AFB1AE"}},
        }
        client = AsyncMock()
        client.get_spool = AsyncMock(side_effect=lambda sid: spools[sid])
        with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=client)):
            slots = await self._slots(db_session, printer, self.REPORTER_RAW)
            without_report = await self._slots(db_session, printer, None)
        assert slots[3].material_key == slots[6].material_key
        # Without a report the catalogue entries decide, as before.
        assert without_report[3].material_key != without_report[6].material_key

    @pytest.mark.asyncio
    async def test_demand_and_pool_share_one_read_of_the_report(self, db_session, printer_factory, tmp_path):
        """A status push between keying the demand and building the pool must not
        put a slot's demand in a pool its own grams are missing from."""
        printer, item = await self._reporter_setup(db_session, printer_factory, tmp_path, b3_preset="GFA10")
        reads = iter([{6: "first", 3: "first"}, {6: "second", 3: "second"}])
        with patch("backend.app.services.filament_deficit._live_tray_keys", lambda pid: next(reads)):
            assert await self._deficit(db_session, printer, item, None) == []

    @pytest.mark.asyncio
    async def test_report_stored_as_the_push_wrapper(self, db_session, printer_factory, tmp_path):
        """``raw_data["ams"]`` may also hold the push's ``{"ams": [...]}``."""
        printer, item = await self._reporter_setup(
            db_session, printer_factory, tmp_path, b3_preset="PFUSaae244ee3ae94c"
        )
        wrapped = {"ams": {"ams": self.REPORTER_RAW["ams"]}}
        assert await self._deficit(db_session, printer, item, wrapped) == []


class TestInventoryEmptyAmsMeasuresFilament:
    """#3738: an inventory spool at 0 g in a slot the AMS still reads filament on.

    The printer card shows the AMS reading over an inventory at 0% (#676), but
    only an RFID spool is measured: without a tag ``remain`` is a placeholder.
    The queue applies the same rule, so card and queue call the spool the same.
    """

    UUID = "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4"
    NO_UUID = "00000000000000000000000000000000"

    @staticmethod
    def _raw(tray_uuid: str, remain: int) -> dict:
        tray = {"id": "0", "tray_type": "PLA", "remain": remain, "tray_uuid": tray_uuid, "tag_uid": "0000000000000000"}
        return {"ams": [{"id": "0", "tray": [tray]}]}

    async def _setup(self, db_session, printer_factory, tmp_path):
        printer = await printer_factory(model="A1")
        archive = await _setup_archive_3mf(
            db_session, tmp_path, [{"id": "1", "type": "PLA", "color": "#000000", "used_g": "21.0"}]
        )
        # The reporter's spool: more recorded usage than its label weight.
        spool = await _spool(db_session, label_weight=1000, weight_used=1046.0)
        await _assign(db_session, printer_id=printer.id, spool_id=spool.id, ams_id=0, tray_id=0)
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=[0])
        return printer, item

    async def _check(self, db_session, printer, item, raw, *, backup_on=False, require_known=False):
        patches = TestFilamentDeficitBackupAware._patch_status(
            printer_id=printer.id, backup_on=backup_on, model="A1", raw_data=raw
        )
        for p in patches:
            p.start()
        try:
            with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
                return await compute_deficit_for_queue_item(db_session, item, require_known=require_known)
        finally:
            for p in patches:
                p.stop()

    @pytest.mark.asyncio
    async def test_a_spool_without_rfid_stays_empty(self, db_session, printer_factory, tmp_path):
        printer, item = await self._setup(db_session, printer_factory, tmp_path)

        deficit = await self._check(db_session, printer, item, self._raw(self.NO_UUID, 100))

        assert [(d.slot_id, d.remaining_grams) for d in deficit] == [(1, 0.0)]

    @pytest.mark.asyncio
    async def test_an_rfid_spool_the_ams_reads_filament_on_is_unknown(self, db_session, printer_factory, tmp_path):
        printer, item = await self._setup(db_session, printer_factory, tmp_path)
        raw = self._raw(self.UUID, 40)

        assert await self._check(db_session, printer, item, raw) == []
        assert await self._check(db_session, printer, item, raw, backup_on=True) == []
        strict = await self._check(db_session, printer, item, raw, require_known=True)
        assert [(d.slot_id, d.remaining_grams) for d in strict] == [(1, None)]

    @pytest.mark.asyncio
    async def test_an_rfid_spool_the_ams_reads_empty_stays_empty(self, db_session, printer_factory, tmp_path):
        printer, item = await self._setup(db_session, printer_factory, tmp_path)

        deficit = await self._check(db_session, printer, item, self._raw(self.UUID, 0))

        assert [(d.slot_id, d.remaining_grams) for d in deficit] == [(1, 0.0)]

    @pytest.mark.asyncio
    async def test_the_pool_leaves_out_only_the_measured_spool(self, db_session, printer_factory):
        from backend.app.services.filament_deficit import build_slot_materials

        printer = await printer_factory(model="A1")
        for tray_id in (0, 1):
            spool = await _spool(db_session, label_weight=1000, weight_used=1046.0)
            await _assign(db_session, printer_id=printer.id, spool_id=spool.id, ams_id=0, tray_id=tray_id)
        raw = self._raw(self.UUID, 40)
        raw["ams"][0]["tray"].append(
            {"id": "1", "tray_type": "PLA", "remain": 100, "tray_uuid": self.NO_UUID, "tag_uid": ""}
        )

        patches = TestFilamentDeficitBackupAware._patch_status(
            printer_id=printer.id, backup_on=True, model="A1", raw_data=raw
        )
        for p in patches:
            p.start()
        try:
            slots = await build_slot_materials(db_session, printer.id)
        finally:
            for p in patches:
                p.stop()

        assert [(s.tray_id, s.remaining_grams) for s in slots] == [(1, 0.0)]
