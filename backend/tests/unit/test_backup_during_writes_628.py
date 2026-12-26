"""A backup taken while the database is being written must stay readable (#628).

The backup is the one operation from which there is no way back, so the question
here is not whether the copy finishes but whether the copy is a *snapshot*: a
consistent point in time, with no half-written page and no missing row.

The live database runs in WAL mode ``(database.py: PRAGMA journal_mode = WAL)``,
which means the newest commits sit in ``printops.db-wal`` and not yet in
``printops.db``. A file copy of ``printops.db`` therefore loses them; the SQLite
online backup API (``Connection.backup``, used by ``copy_sqlite``) does not.

Both properties are pinned here against the real helper:
``backend/app/services/full_backup_files.py::copy_sqlite``.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from backend.app.services.full_backup_files import copy_sqlite

_SCHEMA = """
CREATE TABLE spool (
    id INTEGER PRIMARY KEY,
    grams REAL NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE usage (
    id INTEGER PRIMARY KEY,
    spool_id INTEGER NOT NULL REFERENCES spool(id) ON DELETE CASCADE,
    grams REAL NOT NULL
);
"""


class _LiveWriter:
    """A live WAL-mode writer, the way the application holds one open.

    The writing thread gets its own connection. A SQLite handle is not safe for
    concurrent use: a count from the test thread on the writer's handle makes the
    writer's ``with connection:`` commit a transaction the other thread already
    closed ("cannot commit - no transaction is active"). Readers here open their
    own read-only connection instead, which WAL allows while a writer runs.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        setup = sqlite3.connect(str(path))
        try:
            setup.execute("PRAGMA journal_mode = WAL")
            setup.executescript(_SCHEMA)
            setup.commit()
        finally:
            setup.close()
        # check_same_thread=False because the writing thread owns this handle;
        # nothing else may touch it (see the class docstring).
        self._connection = sqlite3.connect(str(path), check_same_thread=False)
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._stop = threading.Event()
        self._failure: BaseException | None = None
        self._thread: threading.Thread | None = None

    def _write_until_stopped(self) -> None:
        try:
            while not self._stop.is_set():
                with self._connection:
                    cursor = self._connection.execute("INSERT INTO spool (grams, note) VALUES (?, ?)", (1.5, "x" * 200))
                    self._connection.execute(
                        "INSERT INTO usage (spool_id, grams) VALUES (?, ?)", (cursor.lastrowid, 0.75)
                    )
                time.sleep(0.001)
        except BaseException as error:  # noqa: BLE001 - re-raised by stop()
            # A writer that died must not look like "the machine was just slow";
            # stop() hands the error to the test instead.
            self._failure = error

    @property
    def failure(self) -> BaseException | None:
        """What the writing thread died of, if it did."""
        return self._failure

    def start(self) -> _LiveWriter:
        self._thread = threading.Thread(target=self._write_until_stopped, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        if self._failure is not None:
            raise self._failure

    def insert(self, grams: float) -> None:
        with self._connection:
            cursor = self._connection.execute("INSERT INTO spool (grams) VALUES (?)", (grams,))
            self._connection.execute("INSERT INTO usage (spool_id, grams) VALUES (?, ?)", (cursor.lastrowid, grams / 2))

    def count(self, table: str) -> int:
        with closing(sqlite3.connect(f"{self._path.resolve().as_uri()}?mode=ro", uri=True)) as reader:
            return int(reader.execute(f"SELECT count(*) FROM {table}").fetchone()[0])

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        self._connection.close()


def _wait_for_rows(writer: _LiveWriter, table: str, rows: int, seconds: float = 15.0) -> int:
    """Wait until the writer produced ``rows`` rows, then return what it got."""
    deadline = time.monotonic() + seconds
    counted = writer.count(table)
    while counted < rows and time.monotonic() < deadline:
        if writer.failure is not None:
            # Fail with the writer's own error instead of "too few rows".
            raise writer.failure
        time.sleep(0.005)
        counted = writer.count(table)
    return counted


def test_backup_taken_while_the_database_is_written_stays_intact(tmp_path):
    """The snapshot is consistent: readable, no dangling reference, no torn row."""
    live = tmp_path / "printops.db"
    snapshot = tmp_path / "snapshot.db"
    writer = _LiveWriter(live).start()
    try:
        counted = _wait_for_rows(writer, "spool", 200)
        assert counted >= 200, f"the writer only produced {counted} rows, too few to exercise a real copy"

        # Committed rows are in the WAL, not in the main file: exactly the state a
        # file copy would silently drop.
        wal = live.with_name(f"{live.name}-wal")
        assert wal.exists() and wal.stat().st_size > 0

        before = writer.count("spool")
        copy_sqlite(live, snapshot)
        after = writer.count("spool")
    finally:
        writer.close()
    # Raises the writer's own error, if it hit one while the backup ran.
    writer.stop()

    with closing(sqlite3.connect(str(snapshot))) as check:
        integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
        dangling = check.execute("PRAGMA foreign_key_check").fetchall()
        orphans = check.execute("SELECT count(*) FROM usage WHERE spool_id NOT IN (SELECT id FROM spool)").fetchone()[0]
        spools = check.execute("SELECT count(*) FROM spool").fetchone()[0]
        usages = check.execute("SELECT count(*) FROM usage").fetchone()[0]

    assert integrity == "ok", f"the snapshot is not a readable database: {integrity}"
    assert dangling == [], f"a foreign key in the snapshot points at nothing: {dangling[:5]}"
    assert orphans == 0, f"{orphans} usage rows lost their spool in the snapshot"
    assert spools == usages, f"the snapshot is torn: {spools} spools against {usages} usage rows"
    # Writes only insert, so a consistent snapshot can only land between the two.
    assert before <= spools <= after, f"snapshot holds {spools} spools, outside the written range {before}..{after}"
    assert spools > 0


def test_backup_includes_rows_that_only_exist_in_the_write_ahead_log(tmp_path):
    """Rows still sitting in the WAL must be in the snapshot, not lost by a copy.

    Deterministic version of the case above: the writer commits and stays open,
    so nothing is checkpointed, and every one of its rows exists only in
    ``printops.db-wal``. A file copy of ``printops.db`` would carry none of them.
    """
    live = tmp_path / "printops.db"
    snapshot = tmp_path / "snapshot.db"
    writer = _LiveWriter(live)
    try:
        for grams in (10.0, 20.0, 30.0):
            writer.insert(grams)

        wal = live.with_name(f"{live.name}-wal")
        assert wal.exists() and wal.stat().st_size > 0, (
            "the rows were checkpointed into the main file, so this test would no longer "
            "distinguish the backup API from a file copy"
        )

        copy_sqlite(live, snapshot)
    finally:
        writer.close()

    with closing(sqlite3.connect(str(snapshot))) as check:
        grams = [row[0] for row in check.execute("SELECT grams FROM spool ORDER BY id")]
        usage = check.execute("SELECT count(*) FROM usage").fetchone()[0]

    assert grams == [10.0, 20.0, 30.0], f"the snapshot lost rows that were only in the WAL: {grams}"
    assert usage == 3
