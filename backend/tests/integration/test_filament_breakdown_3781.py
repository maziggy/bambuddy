"""Where each archive's filament goes, kept on the archive (#3781).

An archive's breakdown is read from its file once, in the background: never on
the path that makes the archive, since a large G-code takes seconds. Archives
made before it was kept are filled after startup, one file at a time. An
archive without G-code shows no breakdown rather than zeros, and Statistics
adds up completed prints only.
"""

from __future__ import annotations

import asyncio
import shutil
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.core.auth import get_password_hash
from backend.app.core.config import settings as app_settings
from backend.app.models.archive import PrintArchive
from backend.app.models.group import Group
from backend.app.models.print_log import PrintLogEntry
from backend.app.models.settings import Settings
from backend.app.models.user import User
from backend.app.services import archive_filament_breakdown
from backend.app.services.archive_filament_breakdown import NO_BREAKDOWN, breakdown_stats, fill_filament_breakdowns

pytestmark = pytest.mark.integration

FIXTURE = Path(__file__).parent.parent / "_fixtures" / "gcode_3781" / "p1s_bambu_studio.gcode"
DIR = "archives/breakdown"


def _three_mf(path: Path, plates: dict[int, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        for number, gcode in plates.items():
            zf.writestr(f"Metadata/plate_{number}.gcode", gcode)
    return path


def _stored(model: float, purges: float, plate: int | None = 1) -> dict:
    parts = {"model": model, "support": 0.0, "prime_tower": 0.0, "purges": purges, "brim_skirt": 0.0, "prime_line": 0.0}
    return {"parts": parts, "filaments": {"1": parts}, "plate": plate}


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(app_settings, "base_dir", tmp_path)
    monkeypatch.setattr(app_settings, "archive_dir", tmp_path / "archive")
    return tmp_path


@pytest.fixture
def sessions(test_engine):
    return async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)


class TestFill:
    async def test_archives_made_before_get_theirs_once(self, files, db_session, sessions):
        _three_mf(files / DIR / "a.gcode.3mf", {1: FIXTURE.read_text(encoding="utf-8")})
        shutil.copy(FIXTURE, files / DIR / "b.gcode")
        _three_mf(files / DIR / "project.3mf", {})
        sliced = PrintArchive(filename="a.gcode.3mf", file_path=f"{DIR}/a.gcode.3mf", file_size=1, plate_id=1)
        plain = PrintArchive(filename="b.gcode", file_path=f"{DIR}/b.gcode", file_size=1)
        project = PrintArchive(filename="project.3mf", file_path=f"{DIR}/project.3mf", file_size=1)
        gone = PrintArchive(filename="gone.3mf", file_path=f"{DIR}/gone.3mf", file_size=1)
        db_session.add_all([sliced, plain, project, gone])
        await db_session.commit()

        assert await fill_filament_breakdowns(sessions, pause=0, batch=1) == 4
        assert await fill_filament_breakdowns(sessions, pause=0) == 0

        for row in (sliced, plain, project, gone):
            await db_session.refresh(row)
        assert sliced.filament_breakdown["parts"]["purges"] == 3.22
        assert sliced.filament_breakdown["plate"] == 1
        assert plain.filament_breakdown["parts"] == sliced.filament_breakdown["parts"]
        # Read once, and no breakdown: not zeros.
        assert project.filament_breakdown == NO_BREAKDOWN
        assert gone.filament_breakdown == NO_BREAKDOWN

    async def test_it_reads_off_the_event_loop_and_pauses_between_files(self, files, db_session, sessions, monkeypatch):
        for name in ("a", "b"):
            _three_mf(files / DIR / f"{name}.gcode.3mf", {1: "M620 S0A\nM83\n; FEATURE: Outer wall\nG1 E10\n"})
            db_session.add(PrintArchive(filename=name, file_path=f"{DIR}/{name}.gcode.3mf", file_size=1))
        await db_session.commit()
        calls: list = []
        real_to_thread, real_sleep = asyncio.to_thread, asyncio.sleep

        async def to_thread(fn, *args):
            calls.append(fn.__name__)
            return await real_to_thread(fn, *args)

        async def sleep(seconds):
            calls.append(seconds)
            await real_sleep(0)

        monkeypatch.setattr(archive_filament_breakdown, "asyncio", SimpleNamespace(to_thread=to_thread, sleep=sleep))

        assert await fill_filament_breakdowns(sessions, pause=1.5) == 2
        assert calls == ["read_breakdown", 1.5, "read_breakdown", 1.5]

    async def test_an_archive_given_another_file_meanwhile_is_read_again(
        self, files, db_session, sessions, monkeypatch
    ):
        _three_mf(files / DIR / "old.gcode.3mf", {1: "M620 S0A\nM83\n; FEATURE: Outer wall\nG1 E10\n"})
        racing = PrintArchive(filename="old", file_path=f"{DIR}/old.gcode.3mf", file_size=1)
        db_session.add(racing)
        await db_session.commit()
        real = asyncio.to_thread

        async def meanwhile(fn, *args):
            async with sessions() as other:
                (await other.get(PrintArchive, racing.id)).file_path = f"{DIR}/new.gcode.3mf"
                await other.commit()
            return await real(fn, *args)

        monkeypatch.setattr(
            archive_filament_breakdown, "asyncio", SimpleNamespace(to_thread=meanwhile, sleep=asyncio.sleep)
        )

        assert await fill_filament_breakdowns(sessions, pause=0) == 0
        await db_session.refresh(racing)
        assert racing.filament_breakdown is None

    async def test_startup_does_not_wait_for_it(self, sessions, monkeypatch):
        started = asyncio.Event()

        async def fill(_sessions):
            started.set()
            return 0

        monkeypatch.setattr(archive_filament_breakdown, "fill_filament_breakdowns", fill)
        try:
            archive_filament_breakdown.start_fill(sessions, delay=0.05)
            # Returned at once; the fill runs later, in the background.
            assert not started.is_set()
            await asyncio.wait_for(started.wait(), 2)
        finally:
            archive_filament_breakdown.stop_fill()

    async def test_a_new_archive_is_read_in_the_background(self, files, db_session, printer_factory, sessions):
        from backend.app.services.archive import ArchiveService

        printer = await printer_factory()
        source = _three_mf(files / "upload" / "a.gcode.3mf", {1: FIXTURE.read_text(encoding="utf-8")})
        archive_filament_breakdown.start_fill(sessions, delay=3600)
        try:
            archive = await ArchiveService(db_session).archive_print(printer.id, source)
            # Not read on the way: a print is starting.
            assert archive.filament_breakdown is None
            for _ in range(200):
                await asyncio.sleep(0.05)
                await db_session.refresh(archive)
                if archive.filament_breakdown is not None:
                    break
            assert archive.filament_breakdown["parts"]["purges"] == 3.22
        finally:
            archive_filament_breakdown.stop_fill()

    async def test_nothing_runs_before_startup(self):
        archive_filament_breakdown.stop_fill()
        archive_filament_breakdown.request_fill()
        assert archive_filament_breakdown._task is None


class TestApi:
    async def test_the_archive_shows_its_breakdown(self, async_client, archive_factory, printer_factory):
        printer = await printer_factory()
        archive = await archive_factory(printer.id, filament_breakdown=_stored(model=60.0, purges=40.0))

        body = (await async_client.get(f"/api/v1/archives/{archive.id}")).json()

        assert body["filament_breakdown"]["parts"]["purges"] == 40.0
        assert body["filament_breakdown"]["total_grams"] == 100.0
        assert body["filament_breakdown"]["waste_grams"] == 40.0

    @pytest.mark.parametrize("stored", [None, NO_BREAKDOWN])
    async def test_without_one_it_shows_none_not_zeros(self, async_client, archive_factory, printer_factory, stored):
        printer = await printer_factory()
        archive = await archive_factory(printer.id, filament_breakdown=stored)

        body = (await async_client.get(f"/api/v1/archives/{archive.id}")).json()

        assert body["filament_breakdown"] is None


class TestStatistics:
    async def test_completed_prints_only(self, async_client, archive_factory, printer_factory, db_session):
        printer = await printer_factory()
        tree = await archive_factory(printer.id, print_name="Tree", filament_breakdown=_stored(100.0, 50.0))
        # Printed again: each completed print counts.
        db_session.add(PrintLogEntry(archive_id=tree.id, printer_id=printer.id, status="completed", plate_id=1))
        await archive_factory(printer.id, print_name="Failed", run_status="failed", filament_breakdown=_stored(5, 5))
        await archive_factory(printer.id, print_name="Stopped", run_status="stopped", filament_breakdown=_stored(5, 5))
        await archive_factory(printer.id, print_name="Unread")
        await db_session.commit()

        body = (await async_client.get("/api/v1/archives/stats")).json()["filament_breakdown"]

        assert body["prints"] == 2
        assert body["parts"]["model"] == 200.0
        assert body["parts"]["purges"] == 100.0
        assert (body["total_grams"], body["waste_grams"]) == (300.0, 100.0)
        assert body["top_waste"] == [
            {"archive_id": tree.id, "print_name": "Tree", "prints": 2, "total_grams": 300.0, "waste_grams": 100.0}
        ]

    async def test_a_deleted_archive_is_not_named(self, async_client, archive_factory, printer_factory):
        from datetime import datetime, timezone

        printer = await printer_factory()
        await archive_factory(
            printer.id, print_name="Gone", filament_breakdown=_stored(10, 90), deleted_at=datetime.now(timezone.utc)
        )

        body = (await async_client.get("/api/v1/archives/stats")).json()["filament_breakdown"]

        # Its print still counts, as in the other totals; its name is not shown.
        assert body["prints"] == 1
        assert body["top_waste"] == []

    async def test_only_archives_the_caller_may_see_are_named(
        self, async_client, archive_factory, printer_factory, db_session
    ):
        db_session.add_all(
            [Settings(key="auth_enabled", value="true"), Settings(key="advanced_auth_enabled", value="false")]
        )
        own_only = Group(name="own-readers", description="t", permissions=["stats:read", "archives:read_own"])
        stats_only = Group(name="stats-readers", description="t", permissions=["stats:read"])
        db_session.add_all([own_only, stats_only])
        await db_session.flush()
        password = "Ownerpass1!"
        mine = User(username="mine", password_hash=get_password_hash(password), is_active=True, groups=[own_only])
        counter = User(
            username="counter", password_hash=get_password_hash(password), is_active=True, groups=[stats_only]
        )
        db_session.add_all([mine, counter])
        await db_session.commit()
        printer = await printer_factory()
        own = await archive_factory(
            printer.id, print_name="Mine", created_by_id=mine.id, filament_breakdown=_stored(10, 5)
        )
        await archive_factory(printer.id, print_name="Theirs", filament_breakdown=_stored(10, 50))

        async def stats_as(username):
            login = await async_client.post("/api/v1/auth/login", json={"username": username, "password": password})
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            return (await async_client.get("/api/v1/archives/stats", headers=headers)).json()["filament_breakdown"]

        as_owner = await stats_as("mine")
        assert as_owner["prints"] == 2
        assert [entry["archive_id"] for entry in as_owner["top_waste"]] == [own.id]
        assert (await stats_as("counter"))["top_waste"] == []

    async def test_none_without_a_breakdown(self, async_client, archive_factory, printer_factory):
        printer = await printer_factory()
        await archive_factory(printer.id)

        assert (await async_client.get("/api/v1/archives/stats")).json()["filament_breakdown"] is None


class TestBreakdownStats:
    def test_a_print_of_another_plate_is_not_counted(self):
        row = SimpleNamespace(archive_id=1, print_name="Two plates", filament_breakdown=_stored(10, 10, plate=1))

        assert breakdown_stats([SimpleNamespace(**{**vars(row), "plate_id": 2})]) is None
        assert breakdown_stats([SimpleNamespace(**{**vars(row), "plate_id": 1})])["prints"] == 1
        # A print that names no plate is the file's.
        assert breakdown_stats([SimpleNamespace(**{**vars(row), "plate_id": None})])["prints"] == 1

    def test_only_named_archives_are_listed(self):
        rows = [
            SimpleNamespace(archive_id=i, plate_id=None, print_name=f"P{i}", filament_breakdown=_stored(10, 5))
            for i in (1, 2)
        ]

        result = breakdown_stats(rows, named={2})

        assert result["prints"] == 2
        assert [entry["archive_id"] for entry in result["top_waste"]] == [2]

    def test_the_most_waste_first(self):
        rows = [
            SimpleNamespace(archive_id=i, plate_id=None, print_name=f"P{i}", filament_breakdown=_stored(10, waste))
            for i, waste in enumerate([1, 9, 0, 5, 7, 3, 8], start=1)
        ]

        top = breakdown_stats(rows)["top_waste"]

        assert [entry["archive_id"] for entry in top] == [2, 7, 5, 4, 6]
