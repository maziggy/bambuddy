import asyncio
import functools
import logging
import re

from sqlalchemy import event
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from backend.app.core.config import settings
from backend.app.core.db_dialect import is_sqlite, upsert_setting

logger = logging.getLogger(__name__)


def _make_aiosqlite_stop_idempotent() -> None:
    """Make aiosqlite's ``Connection.stop()`` safe to call twice (#3515).

    aiosqlite 0.22.1 queues a stop request for the connection's worker thread
    on every call, and the thread exits at the first. A second call's future
    is then never resolved, and whoever awaits it waits forever. SQLAlchemy
    reaches this on a cancelled read: it discards the connection, and when
    that close is cancelled in turn it calls ``stop()`` while the close is
    still running. The close never ends, its session's exit waits on it, a
    pooled connection is lost, and in a camera stream the cancelled wait spun
    one CPU core at 100%.

    Upstream: omnilib/aiosqlite#403, fix in #404. Once a release has it, this
    stays harmless (a second call returns the first call's future either way)
    and can go.

    aiosqlite before 0.22.1 has no ``stop()``, and SQLAlchemy then never calls
    one, so there is nothing to fix. requirements.txt still allows those
    versions, and the in-app update keeps an installed one.
    """
    try:
        from aiosqlite.core import Connection
    except ImportError:  # PostgreSQL-only environment
        return
    original = getattr(Connection, "stop", None)
    if original is None or getattr(original, "_bambuddy_idempotent", False):
        return

    @functools.wraps(original)
    def stop(self):
        try:
            return self.__dict__["_bambuddy_stop_future"]
        except KeyError:
            future = original(self)
            self.__dict__["_bambuddy_stop_future"] = future
            return future

    stop._bambuddy_idempotent = True  # type: ignore[attr-defined]
    Connection.stop = stop


_make_aiosqlite_stop_idempotent()


def _set_sqlite_pragmas(dbapi_conn, connection_record):
    """Set SQLite pragmas on each new connection for concurrency and performance."""
    cursor = dbapi_conn.cursor()
    # WAL mode allows concurrent readers + one writer (vs default DELETE mode which locks entirely)
    cursor.execute("PRAGMA journal_mode = WAL")
    # Wait up to 15 seconds when the database is locked instead of failing immediately
    cursor.execute("PRAGMA busy_timeout = 15000")
    cursor.execute("PRAGMA synchronous = NORMAL")
    cursor.close()


# Resolved connection-pool configuration, captured at engine creation so
# /system/db-pool can report it without re-deriving the dialect defaults.
_pool_config: dict = {}

# What the PostgreSQL server itself will allow, read once at startup. None on
# SQLite, or when the probe could not run. Reported by get_pool_status() so a
# support bundle carries both sides of the comparison.
_server_connection_limits: dict | None = None


def _resolve_pool_kwargs() -> dict:
    """Build the pool kwargs for ``create_async_engine`` (issue #2572).

    Dialect-aware defaults, each overridable via env (``DB_POOL_SIZE`` etc.):
      - PostgreSQL: pool_size 20 + max_overflow 60, ``pool_pre_ping`` (recover
        server-dropped connections instead of erroring the request;
        ``DB_POOL_PRE_PING=false`` turns it off) and
        ``pool_recycle`` 1800s. The old hard-coded 10 + 20 exhausted on large
        farms while printer callbacks held connections. The 80-connection
        ceiling fits a stock server (max_connections 100, 3 reserved for
        superusers); 20 + 80 did not, and tripped the startup pool check.
      - SQLite: pool_size 10 + max_overflow 90 (lowered from 20 + 200, #2883 —
        see the comment below); no pre-ping / recycle — the connection is a
        local file, not a server socket.
    """
    if is_sqlite():
        # SQLite + WAL parks one main-db file descriptor per *closed* overflow
        # connection: as long as any pooled connection stays open (it always
        # does), SQLite's unix VFS moves the fd of every closing connection to
        # its per-inode "unused fd" list instead of close(2)-ing it, to avoid
        # the POSIX close-drops-advisory-locks trap. Those fds are reused by
        # later connections but only released when the LAST connection to the
        # file closes, which in a running server is effectively never. So the
        # pool's database fds stay at the PEAK concurrency it ever reached.
        #
        # An open connection holds two fds (db and -wal; the -shm fd is shared
        # per file), a parked one holds one. At the old 20 + 200 that is up to
        # ~441 fds with every connection open and ~221 parked once they close.
        # That alone does not reach Docker's default 1024 soft nofile; in
        # #2883 other descriptors made up the rest. But it is the largest
        # single share, and once the process hits EMFILE every new connection
        # fails with "disk I/O error" (the WAL/shm open in the connect-time
        # PRAGMAs), which in #2883 ran for 44h and ended in "database disk
        # image is malformed". 10 + 90 halves the pool's share (~201 / ~101).
        # The startup RLIMIT_NOFILE raise in main.py is the other half of the
        # fix: it lifts the 1024 ceiling itself on every install.
        #
        # 20 + 200 came in with b8fa2df36 (March 2026) for QueuePool exhaustion
        # on a 100+ printer SQLite farm, before PostgreSQL was supported. Since
        # then #2572 made an authenticated request use one checkout instead of
        # several, which is why 10 + 90 should cover a farm that size. A large
        # SQLite farm that still exhausts the pool can raise DB_MAX_OVERFLOW,
        # but is better served by moving to PostgreSQL.
        pool_size = settings.db_pool_size if settings.db_pool_size is not None else 10
        max_overflow = settings.db_max_overflow if settings.db_max_overflow is not None else 90
        kwargs = {"pool_size": pool_size, "max_overflow": max_overflow}
    else:
        pool_size = settings.db_pool_size if settings.db_pool_size is not None else 20
        max_overflow = settings.db_max_overflow if settings.db_max_overflow is not None else 60
        kwargs = {
            "pool_size": pool_size,
            "max_overflow": max_overflow,
            "pool_pre_ping": settings.db_pool_pre_ping if settings.db_pool_pre_ping is not None else True,
            "pool_recycle": settings.db_pool_recycle if settings.db_pool_recycle is not None else 1800,
            # LIFO checkout keeps a bursty farm on a small hot connection set and
            # lets overflow connections recycle out during quiet spells (#2572).
            "pool_use_lifo": settings.db_pool_use_lifo if settings.db_pool_use_lifo is not None else True,
        }
    if settings.db_pool_timeout is not None:
        kwargs["pool_timeout"] = settings.db_pool_timeout
    return kwargs


def _resolve_connect_args() -> dict:
    """Connect args that pin a PostgreSQL session to UTC (issue #2855).

    Bambuddy's ``DateTime`` columns are naive and hold UTC, and the frontend's
    ``parseUTCDate()`` reads a timestamp with no offset as UTC. Python-side
    writes honour that (``utcnow_naive()``), but ~96 columns take their value
    from ``server_default=func.now()`` and the migration DDL has ~49 more on
    ``DEFAULT CURRENT_TIMESTAMP`` — those are filled by the database, not by us.

    On PostgreSQL ``now()`` is a ``timestamptz``, so storing it into a
    ``timestamp without time zone`` column casts it through the session
    ``TimeZone``. A Postgres container started with ``TZ=Europe/Istanbul`` bakes
    that zone into ``postgresql.conf`` at initdb, and every defaulted timestamp
    is then written as local wall-clock and rendered three hours in the future.
    Pinning the session makes the cast a no-op regardless of the server's own
    setting.

    SQLite needs nothing: its ``CURRENT_TIMESTAMP`` is UTC by definition and has
    no session timezone to get wrong. This makes Postgres match SQLite rather
    than introducing a third convention.
    """
    if is_sqlite():
        return {}
    # asyncpg is the documented driver and sends these in the startup packet;
    # anything else Postgres goes through libpq, which takes the same setting
    # as a command-line option.
    if "+asyncpg" in settings.database_url:
        return {"server_settings": {"timezone": "UTC"}}
    return {"options": "-c timezone=UTC"}


def _create_engine(url: str | None = None):
    """Create the async engine with dialect-appropriate settings.

    *url* defaults to the configured database; the test suite passes its own
    database of the same dialect.
    """
    kwargs = _resolve_pool_kwargs()
    connect_args = _resolve_connect_args()
    if connect_args:
        kwargs["connect_args"] = connect_args

    if url is None:
        global _pool_config
        _pool_config = {
            "pool_size": kwargs["pool_size"],
            "max_overflow": kwargs["max_overflow"],
            # SQLAlchemy's own defaults when we don't pass the kwarg.
            "pool_timeout": kwargs.get("pool_timeout", 30),
            "pool_recycle": kwargs.get("pool_recycle", -1),
            "pool_pre_ping": kwargs.get("pool_pre_ping", False),
            "pool_use_lifo": kwargs.get("pool_use_lifo", False),
        }

    eng = create_async_engine(
        url or settings.database_url,
        echo=settings.debug,
        # The debug SQL echo shows statements, never their values: those
        # include every secret saved and every password hash.
        hide_parameters=True,
        **kwargs,
    )
    if is_sqlite():
        event.listen(eng.sync_engine, "connect", _set_sqlite_pragmas)
    else:
        # Make aware datetimes naive UTC before they reach asyncpg.
        # asyncpg rejects timezone-aware values for TIMESTAMP WITHOUT TIME ZONE columns.
        # The codebase uses datetime.now(timezone.utc) in many places. A value
        # with another offset is converted, not stripped; SQLite drops offsets,
        # so request schemas convert on the way in (NaiveUTCDatetime).
        @event.listens_for(eng.sync_engine, "before_cursor_execute", retval=True)
        def _strip_tz_from_params(conn, cursor, statement, parameters, context, executemany):
            import datetime

            if parameters is None:
                return statement, parameters

            # Recursive strip that walks any nesting of dict/list/tuple. Needed
            # because SQLAlchemy passes parameters in several shapes depending
            # on the path: a dict for named binds, a tuple for positional, a
            # list of dicts/tuples for executemany, and for insertmanyvalues
            # sometimes a list of tuples inside an outer list. The simplest
            # correct answer is "strip datetimes at any depth".
            def _strip(val):
                if isinstance(val, datetime.datetime) and val.tzinfo is not None:
                    # Naive columns hold UTC: convert, so an offset is not lost.
                    return val.astimezone(datetime.timezone.utc).replace(tzinfo=None)
                if isinstance(val, dict):
                    return {k: _strip(v) for k, v in val.items()}
                if isinstance(val, list):
                    return [_strip(v) for v in val]
                if isinstance(val, tuple):
                    return tuple(_strip(v) for v in val)
                return val

            return statement, _strip(parameters)

    return eng


engine = _create_engine()

async_session = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


def get_pool_status() -> dict:
    """Snapshot the DB connection pool for diagnostics (issue #2572).

    Returns the resolved configuration plus live gauges (checked-out /
    checked-in / overflow). Reads the pool's own counters — it does NOT
    check out a connection, so it stays truthful even when the pool is
    exhausted. Gauges a given pool implementation doesn't expose come back
    as ``None`` rather than raising.
    """
    pool = engine.sync_engine.pool
    gauges: dict = {}
    for key, method_name in (
        ("current_size", "size"),
        ("checked_out", "checkedout"),
        ("checked_in", "checkedin"),
        ("overflow", "overflow"),
    ):
        method = getattr(pool, method_name, None)
        try:
            gauges[key] = method() if callable(method) else None
        except Exception:
            # A gauge should never take down the diagnostics endpoint.
            gauges[key] = None
    return {
        "dialect": "sqlite" if is_sqlite() else "postgresql",
        "config": dict(_pool_config),
        # Both sides of the ceiling-vs-server comparison, so a support bundle
        # shows whether a TooManyConnectionsError was a misconfiguration or a
        # genuine leak. None on SQLite or if the startup probe couldn't run.
        "server_limits": dict(_server_connection_limits) if _server_connection_limits else None,
        **gauges,
    }


async def run_with_retry(fn, *, max_attempts: int = 3, label: str = ""):
    """Run an async DB operation with retry for SQLite 'database is locked' errors.

    ``fn`` is an async callable that receives an ``AsyncSession`` and performs
    the full query-mutate-commit cycle.  On each retry a fresh session is used
    so there are no stale-object / expired-attribute issues after rollback.

    On PostgreSQL this calls ``fn`` once with no retry (Postgres uses row-level
    locking and doesn't suffer from single-writer contention).
    """
    if not is_sqlite():
        async with async_session() as db:
            return await fn(db)

    last_exc: OperationalError | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            async with async_session() as db:
                return await fn(db)
        except OperationalError as exc:
            last_exc = exc
            if "database is locked" not in str(exc) or attempt == max_attempts:
                raise
            delay = 0.5 * attempt  # 0.5s, 1.0s
            logger.warning(
                "SQLite locked%s (attempt %d/%d), retrying in %.1fs: %s",
                f" ({label})" if label else "",
                attempt,
                max_attempts,
                delay,
                exc,
            )
            await asyncio.sleep(delay)
    raise last_exc  # unreachable, but keeps type checkers happy


async def close_all_connections():
    """Close all database connections for backup/restore operations."""
    global engine
    await engine.dispose()


async def reinitialize_database():
    """Reinitialize database connection after restore."""
    global engine, async_session
    engine = _create_engine()
    async_session = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncSession:
    async with async_session() as session:
        try:
            yield session
            await session.commit()
        except BaseException:
            # Catch BaseException (not just Exception) so CancelledError —
            # raised when Starlette's BaseHTTPMiddleware cancels the inner
            # task scope on client disconnect — also triggers rollback.
            # `asyncio.shield` keeps the rollback running to completion
            # even when the await itself gets cancelled, so the SQLite
            # write lock is released promptly instead of being held until
            # the connection is GC'd ages later (which was producing the
            # "database is locked" cascade in #1112's support package).
            try:
                await asyncio.shield(session.rollback())
            except BaseException:  # noqa: BLE001 — rollback failure must not mask the original
                pass
            raise
        finally:
            try:
                await asyncio.shield(session.close())
            except BaseException:  # noqa: BLE001 — close failure must not mask the original
                pass


@functools.cache
def load_all_models():
    """Import every model module and return Base.metadata.

    The models package __init__ doesn't import them all, so code that walks the
    metadata (every table, every foreign key) needs this to see the whole
    schema, whatever has happened to be imported before. Cached: it is called
    per request (schemas/not_null.py) and the models don't change at runtime.
    """
    import importlib
    import pkgutil

    import backend.app.models

    for module in pkgutil.iter_modules(backend.app.models.__path__):
        importlib.import_module(f"backend.app.models.{module.name}")
    return Base.metadata


# Tables SQLite must never give a freed id to a new row: whatever still points at
# a deleted row (a token, a socket, in-memory state, files, a row inserted while
# the delete committed) would point at the new one. PostgreSQL uses sequences.
AUTOINCREMENT_TABLES = ("users", "api_keys", "printers", "print_archives", "long_lived_tokens", "spool")

# Columns that keep one of their ids without a foreign key, so the seed below
# cannot find them in the metadata: a deleted printer's print log is kept as
# history, Notify tiles until the remote delete, ephemeral tokens until expiry.
# (test_sqlite_autoincrement fails if a new such column is not listed.)
NON_FK_ID_REFERENCES: dict[str, tuple[tuple[str, str], ...]] = {
    "printers": (
        ("print_log_entries", "printer_id"),
        ("notification_live_activities", "printer_id"),
        ("notification_lock_screen_widgets", "printer_id"),
    ),
    "api_keys": (("auth_ephemeral_tokens", "api_key_id"),),
    # A merged archive's id keeps finding the archive it went into after its
    # soft-deleted row is purged (archive redesign P2).
    "print_archives": (("archive_aliases", "merged_archive_id"),),
}


async def highest_referenced_id(conn, table: str) -> int:
    """The highest id of `table` in use: its own, or kept by a foreign key or
    a column in NON_FK_ID_REFERENCES. A new row must get a higher one."""
    from sqlalchemy import text

    metadata = load_all_models()
    referenced = (
        [(table, "id")]
        + [
            (fk.parent.table.name, fk.parent.name)
            for other in metadata.tables.values()
            for fk in other.foreign_keys
            if fk.column.table.name == table and fk.column.name == "id"
        ]
        + list(NON_FK_ID_REFERENCES.get(table, ()))
    )
    highest = 0
    for ref_table, ref_column in referenced:
        try:
            async with conn.begin_nested():
                value = (await conn.execute(text(f"SELECT max({ref_column}) FROM {ref_table}"))).scalar()  # noqa: S608  # nosec B608
        except (OperationalError, ProgrammingError):
            continue  # a table or column this database does not have yet
        if isinstance(value, int) and value > highest:
            highest = value
    return highest


async def _migrate_sqlite_autoincrement(conn) -> None:
    """Rebuild AUTOINCREMENT_TABLES with AUTOINCREMENT on existing SQLite databases.

    SQLite's own procedure: a copy made from the table's stored CREATE statement
    (so every column an earlier migration added is kept) with the id made
    ``INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT``, the rows copied and counted,
    the old table dropped, the copy renamed, its indexes and triggers recreated.
    Foreign keys are off on SQLite, so the tables pointing here keep their
    references by name. The counter then starts above highest_referenced_id,
    so an id freed earlier that something still points at is not given out
    either. A table already rebuilt (or restored from a PostgreSQL backup,
    whose counter stands at the highest id left) only has its counter raised.
    """
    from sqlalchemy import text

    if not is_sqlite():
        return
    for table in AUTOINCREMENT_TABLES:
        row = (
            await conn.execute(text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :t"), {"t": table})
        ).first()
        if row is None:
            continue
        sql = row[0] or ""
        if "AUTOINCREMENT" in sql.upper():
            highest = await highest_referenced_id(conn, table)
            current = (
                await conn.execute(text("SELECT seq FROM sqlite_sequence WHERE name = :t"), {"t": table})
            ).scalar()
            if highest > (current or 0):
                async with conn.begin_nested():
                    await conn.execute(text("DELETE FROM sqlite_sequence WHERE name = :t"), {"t": table})
                    await conn.execute(
                        text("INSERT INTO sqlite_sequence (name, seq) VALUES (:t, :s)"), {"t": table, "s": highest}
                    )
                logger.info("SQLite: %s ids now continue after %s, still referred to", table, highest)
            continue
        column = re.search(r"\bid INTEGER NOT NULL\s*,", sql)
        primary_key = re.search(r",\s*PRIMARY KEY \(id\)", sql)
        if column is None or primary_key is None:
            logger.warning("SQLite AUTOINCREMENT rebuild skipped for %s: unexpected table definition", table)
            continue
        copy = f"{table}__autoinc"
        new_sql = sql[: primary_key.start()] + sql[primary_key.end() :]
        new_sql = new_sql.replace(column.group(0), "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,", 1)
        new_sql = re.sub(r"^CREATE TABLE\s+\"?" + re.escape(table) + r"\"?", f"CREATE TABLE {copy}", new_sql, count=1)
        extras = [
            r[0]
            for r in await conn.execute(
                text(
                    "SELECT sql FROM sqlite_master WHERE type IN ('index', 'trigger') AND tbl_name = :t AND sql IS NOT NULL"
                ),
                {"t": table},
            )
        ]
        async with conn.begin_nested():
            await conn.execute(text(f"DROP TABLE IF EXISTS {copy}"))
            await conn.execute(text(new_sql))
            names = ", ".join(f'"{r[1]}"' for r in await conn.execute(text(f"PRAGMA table_info({table})")))
            await conn.execute(text(f"INSERT INTO {copy} ({names}) SELECT {names} FROM {table}"))  # nosec B608  # table from AUTOINCREMENT_TABLES, columns from its own PRAGMA
            original = (await conn.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()  # nosec B608  # table from AUTOINCREMENT_TABLES, columns from its own PRAGMA
            copied = (await conn.execute(text(f"SELECT count(*) FROM {copy}"))).scalar_one()  # nosec B608  # table from AUTOINCREMENT_TABLES, columns from its own PRAGMA
            if copied != original:
                raise RuntimeError(f"{table} AUTOINCREMENT rebuild: {original} rows, {copied} copied")
            await conn.execute(text(f"DROP TABLE {table}"))
            await conn.execute(text(f"ALTER TABLE {copy} RENAME TO {table}"))
            for statement in extras:
                await conn.execute(text(statement))
            highest = await highest_referenced_id(conn, table)
            await conn.execute(text("DELETE FROM sqlite_sequence WHERE name = :t"), {"t": table})
            await conn.execute(
                text("INSERT INTO sqlite_sequence (name, seq) VALUES (:t, :s)"), {"t": table, "s": highest}
            )
        logger.info("SQLite: %s now never reuses an id (next id after %s)", table, highest)


async def _raise_postgres_id_sequences(conn) -> None:
    """Start AUTOINCREMENT_TABLES' sequences above every id still referred to (PostgreSQL).

    PostgreSQL itself never reuses an id, but a SQLite backup imported before
    the import did this set each sequence to the highest id left, below ids a
    print log, a Notify tile or a token may still keep. Only ever raised.
    """
    from sqlalchemy import text

    if is_sqlite():
        return
    for table in AUTOINCREMENT_TABLES:
        sequence = (await conn.execute(text("SELECT pg_get_serial_sequence(:t, 'id')"), {"t": table})).scalar()
        if not sequence:
            continue
        last_value, is_called = (await conn.execute(text(f"SELECT last_value, is_called FROM {sequence}"))).first()  # noqa: S608  # nosec B608
        given_out = last_value if is_called else last_value - 1
        highest = await highest_referenced_id(conn, table)
        if highest > given_out:
            await conn.execute(text("SELECT setval(:s, :v)"), {"s": sequence, "v": highest})
            logger.info("PostgreSQL: %s ids now continue after %s, still referred to", table, highest)


async def _drop_deleted_printers_from_limits(conn) -> None:
    """Take printers deleted before deletes did so out of API keys, Obico and virtual printers (both databases).

    SQLite gives a deleted printer's id to the next printer created. So does
    PostgreSQL after a SQLite backup is imported: the sequence starts after the
    highest id left. And a stale id would make every save of the list it is in
    fail the check for unknown printers.
    """
    from sqlalchemy import exists, select

    from backend.app.api.routes.virtual_printers import drop_virtual_printer
    from backend.app.core.printer_scope import drop_printers_from_api_keys, drop_printers_from_obico
    from backend.app.models.printer import Printer
    from backend.app.models.virtual_printer import VirtualPrinter

    await drop_printers_from_api_keys(conn)
    await drop_printers_from_obico(conn)

    aimed_at_nothing = (
        await conn.execute(
            select(VirtualPrinter.id).where(
                VirtualPrinter.target_printer_id.is_not(None),
                ~exists().where(Printer.id == VirtualPrinter.target_printer_id),
            )
        )
    ).scalars()
    for vp_id in aimed_at_nothing.all():
        # Not running yet at start. Its upload directory stays, as after a
        # crash between a delete's commit and the directory's removal.
        await drop_virtual_printer(conn, vp_id)


async def _drop_ephemeral_tokens_of_missing_owners(conn) -> None:
    """Delete one-time tokens of a user or API key that is gone (both databases).

    User deletes left them (reset links, 2FA and OIDC steps, camera, WebSocket
    and slicer tokens), and they are looked up by username: whoever is given the
    name next would take them over. The logout list (revoked_jti) is kept, and
    tokens of no user (an API key's, or auth off) are left alone here. An API
    key's camera and WebSocket tokens name the key by id, which SQLite
    gives to the next key created: those of a deleted key go too.
    """
    from sqlalchemy import delete, func, select

    from backend.app.models.api_key import APIKey
    from backend.app.models.auth_ephemeral import AuthEphemeralToken
    from backend.app.models.user import User

    await conn.execute(
        delete(AuthEphemeralToken).where(
            AuthEphemeralToken.api_key_id.is_not(None),
            AuthEphemeralToken.api_key_id.not_in(select(APIKey.id)),
        )
    )

    await conn.execute(
        delete(AuthEphemeralToken).where(
            AuthEphemeralToken.token_type != "revoked_jti",
            AuthEphemeralToken.username.is_not(None),
            AuthEphemeralToken.username != "",
            func.lower(AuthEphemeralToken.username).not_in(select(func.lower(User.username))),
        )
    )


async def _repair_sqlite_orphans(conn) -> None:
    """Repair rows that earlier deletes left pointing at a row that is gone (SQLite only).

    SQLite runs with foreign keys off, so before core/sqlite_fk applied the ON
    DELETE rules at every delete, none were applied. This applies them now to
    what was left (sweep_orphans), after the one domain rule that deviates from
    the model's. PostgreSQL enforces the rules itself.
    """
    from sqlalchemy import delete, exists, select

    from backend.app.core.sqlite_fk import sweep_orphans
    from backend.app.models.library import LibraryFile
    from backend.app.models.print_queue import PrintQueueItem
    from backend.app.models.settings import Settings
    from backend.app.models.user import User
    from backend.app.services.library_trash import release_queue_references

    if not is_sqlite():
        return
    # print_queue.library_file_id is ON DELETE CASCADE in the model, but a library
    # delete keeps the rows (release_queue_references): finished plates count
    # towards a batch, a printing job stays, a waiting one is cancelled. Rows the
    # old external rescan and pre-#2819 deletes left behind get the same.
    vanished = (
        (
            await conn.execute(
                select(PrintQueueItem.library_file_id)
                .where(PrintQueueItem.library_file_id.is_not(None))
                .where(~exists().where(LibraryFile.id == PrintQueueItem.library_file_id))
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    if vanished:
        await release_queue_references(conn, list(vanished))
    await sweep_orphans(conn)

    # Email 2FA is a settings key named after the user id, which no foreign key
    # covers; the next user given a deleted user's id would be asked for a code.
    keys = (
        await conn.execute(
            select(Settings.key).where(Settings.key.like("user\\_%\\_email\\_2fa\\_enabled", escape="\\"))
        )
    ).scalars()
    user_ids = set((await conn.execute(select(User.id))).scalars().all())
    gone = [
        key for key in keys if (m := re.fullmatch(r"user_(\d+)_email_2fa_enabled", key)) and int(m[1]) not in user_ids
    ]
    if gone:
        await conn.execute(delete(Settings).where(Settings.key.in_(gone)))


async def init_db():
    # Import models to register them with SQLAlchemy
    from backend.app.models import (  # noqa: F401
        active_print_session,
        active_print_spoolman,
        ams_history,
        ams_label,
        announcement,
        api_key,
        archive,
        auth_ephemeral,
        bug_report,
        color_catalog,
        connected_app,
        external_link,
        external_slot,
        filament,
        filament_low_notified,
        filament_profile_default,
        filament_sku_settings,
        finance,
        github_backup,
        group,
        hms_notified_fault,
        kprofile_note,
        library,
        local_preset,
        location,
        location_ha_sensor,
        long_lived_token,
        maintenance,
        notification,
        notification_live_activity,
        notification_lock_screen_widget,
        notification_template,
        oidc_provider,
        orca_base_cache,
        pending_upload,
        pipeline_run,
        print_batch,
        print_log,
        print_queue,
        printer,
        printer_ha_sensor,
        printer_location,
        printer_reservation,
        printer_sensor_history,
        project,
        project_bom,
        scheduled_drying,
        settings,
        shopping_list,
        slicer_pipeline,
        slicer_preset_resolution,
        slot_preset,
        smart_plug,
        smart_plug_energy_snapshot,
        spool,
        spool_assignment,
        spool_catalog,
        spool_filament_preset,
        spool_k_profile,
        spool_usage_history,
        spoolbuddy_device,
        spoolman_k_profile,
        spoolman_slot_assignment,
        user,
        user_email_pref,
        user_otp_code,
        user_totp,
        virtual_printer,
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

        # Run migrations for new columns (SQLite doesn't auto-add columns)
        await run_migrations(conn)
        # Before the orphan repair, so ids its rows still point at count.
        await _migrate_sqlite_autoincrement(conn)
        await _raise_postgres_id_sequences(conn)

        # SQLite applies no ON DELETE rules (foreign keys off): repair rows that
        # earlier deletes left pointing at nothing. Not a migration.
        await _repair_sqlite_orphans(conn)
        await _drop_deleted_printers_from_limits(conn)
        await _drop_ephemeral_tokens_of_missing_owners(conn)

    # Re-encrypt any legacy plaintext OIDC client_secret / TOTP secret rows
    # that exist from before the encryption key was configured.
    # Runs on a fresh AsyncSession (NOT the run_migrations() connection) so it
    # doesn't share a transaction with the schema-DDL block above — required to
    # avoid SQLite "database is locked" contention on the WAL writer.
    await _migrate_encrypt_legacy_secrets()

    # Seed default notification templates
    await seed_notification_templates()

    # Seed default groups and migrate existing users
    await seed_default_groups()

    # Seed default catalog entries
    await seed_spool_catalog()
    await seed_color_catalog()

    await check_pool_fits_server()


async def check_pool_fits_server() -> None:
    """Warn when the pool may ask PostgreSQL for more connections than it allows.

    ``pool_size + max_overflow`` is the most connections one worker process will
    ever open. If that exceeds what the server permits, the pool never reaches
    its own limit and so never queues: it goes straight to the server, which
    refuses with ``TooManyConnectionsError``. That surfaces wherever the next
    connection happened to be needed — in the reported case, halfway through a
    queue dispatch, which then left an expected-print registration and a dispatch
    claim behind (#2702 follow-up).

    The distinction is worth knowing when reading a log: SQLAlchemy's own
    ``QueuePool limit ... timed out`` means the pool is the bottleneck (too much
    concurrency, or connections held too long), whereas asyncpg's
    ``TooManyConnectionsError`` means the pool's ceiling is above the server's.

    Not clamped, deliberately. Pool sizes are fixed when the engine is created,
    which happens at import — before any connection exists to ask the server
    with — and ``engine`` / ``async_session`` are imported by name in ~150 places,
    so swapping the engine afterwards would leave stale references. The correct
    ceiling also depends on the worker count and on anything else sharing the
    server, neither of which Bambuddy can see. So this reports the mismatch with
    both numbers and the knobs to fix it, and leaves the choice to the operator.
    """
    global _server_connection_limits
    if is_sqlite():
        return

    from sqlalchemy import text

    in_use: int | None = None
    try:
        async with engine.connect() as conn:
            max_conn = int((await conn.execute(text("SHOW max_connections"))).scalar_one())
            reserved = int((await conn.execute(text("SHOW superuser_reserved_connections"))).scalar_one())
            try:
                in_use = int(
                    (
                        await conn.execute(
                            text("SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'")
                        )
                    ).scalar_one()
                )
            except Exception as exc:
                # `pg_stat_activity.backend_type` is PostgreSQL 10+, and a
                # restricted role sees fewer rows. The count is a nice-to-have
                # for spotting other clients; the warning itself only needs the
                # two settings above, so losing it must not cost the warning.
                # Done last on purpose: a failed statement can abort the
                # transaction, and nothing else uses this connection after it.
                logger.debug("Could not count client backends: %s", exc)
    except Exception as exc:
        # A diagnostic must never be the reason startup fails. An older server
        # or a restricted role may refuse these.
        logger.debug("Could not read PostgreSQL connection limits: %s", exc)
        return

    available = max_conn - reserved
    ceiling = _pool_config.get("pool_size", 0) + _pool_config.get("max_overflow", 0)
    _server_connection_limits = {
        "max_connections": max_conn,
        "superuser_reserved_connections": reserved,
        "available_to_bambuddy": available,
        "client_backends_at_startup": in_use,
        "pool_ceiling_per_worker": ceiling,
    }

    if ceiling > available:
        in_use_note = (
            f" {in_use} client connection(s) are open on the server right now, including "
            "this one — a count well above 1 means something else shares it."
            if in_use is not None
            else ""
        )
        logger.warning(
            "DB pool may exceed what PostgreSQL allows: this worker can open up to %d "
            "connections (pool_size %d + max_overflow %d) but the server permits %d "
            "(max_connections %d minus %d reserved for superusers).%s Exhaustion surfaces "
            "as TooManyConnectionsError at whatever ran next, not as a pool timeout. "
            "Lower DB_POOL_SIZE / DB_MAX_OVERFLOW, or raise the server's "
            "max_connections — and account for every worker process and any other "
            "client sharing this server.",
            ceiling,
            _pool_config.get("pool_size", 0),
            _pool_config.get("max_overflow", 0),
            available,
            max_conn,
            reserved,
            in_use_note,
        )
    else:
        logger.info(
            "DB pool fits the server: up to %d connection(s) per worker, %d available (max_connections %d).",
            ceiling,
            available,
            max_conn,
        )


# B2: Module-level counter exposing the number of rows skipped during the last
# _migrate_encrypt_legacy_secrets() invocation. Surfaced via /encryption-status
# (migration_error_count) so operators can spot poison rows that need attention.
_migration_error_count: int = 0


def get_migration_error_count() -> int:
    """Return the number of rows that failed to re-encrypt during the last
    _migrate_encrypt_legacy_secrets() run."""
    return _migration_error_count


async def _migrate_encrypt_legacy_secrets() -> None:
    """Re-encrypt OIDC ``client_secret`` and TOTP ``secret`` rows that are still
    stored as plaintext (no ``fernet:`` prefix).

    Called from :func:`init_db` after :func:`run_migrations` finishes. No-ops
    when no encryption key is configured (so plaintext storage stays the
    legacy behaviour for installs without a key).

    B2: per-row strategy — each row is committed in its own AsyncSession so a
    single corrupt row does NOT block other successful re-encryptions on every
    startup forever. The skipped-row count is exposed via
    :func:`get_migration_error_count` and surfaced on /encryption-status.

    B3: unexpected (non-row) failures during the read phase are re-raised so
    operators see the problem instead of silent data corruption — startup
    fails loudly rather than running with half-migrated rows.

    Idempotent: rows that already start with ``fernet:`` are skipped, and the
    write-phase re-checks the prefix before encrypting (guards against double
    encryption from concurrent workers).
    """
    from sqlalchemy import not_, select

    from backend.app.core.encryption import is_encryption_active
    from backend.app.models.oidc_provider import OIDCProvider
    from backend.app.models.user_totp import UserTOTP

    global _migration_error_count

    if not is_encryption_active():
        # Reset stale counter from a previous active-key run — we no longer
        # have any rows to migrate, so the count must not leak across runs.
        _migration_error_count = 0
        return

    # Phase 1 (read): collect (id, stored_value) tuples for plaintext rows.
    # Read phase failures are startup-fatal — re-raise (B3).
    try:
        async with async_session() as ro:
            oidc_rows = await ro.execute(
                select(OIDCProvider.id, OIDCProvider._client_secret_enc).where(
                    not_(OIDCProvider._client_secret_enc.like("fernet:%"))
                )
            )
            oidc_candidates = [(r[0], r[1]) for r in oidc_rows.all()]
            totp_rows = await ro.execute(
                select(UserTOTP.id, UserTOTP._secret_enc).where(not_(UserTOTP._secret_enc.like("fernet:%")))
            )
            totp_candidates = [(r[0], r[1]) for r in totp_rows.all()]
    except Exception:
        logger.error("_migrate_encrypt_legacy_secrets: phase 1 read failed", exc_info=True)
        raise  # B3

    oidc_count = totp_count = error_count = 0

    # Phase 2 (write): each row in its own AsyncSession + transaction.
    # Failure of one row does NOT block the others.
    for oidc_id, stored in oidc_candidates:
        if not stored:
            continue  # defensive: skip empty strings
        try:
            async with async_session() as wr:
                provider = await wr.get(OIDCProvider, oidc_id)
                if provider is None:
                    continue  # row deleted between phase 1 and phase 2
                # Idempotent guard: re-check inside the write session in case a
                # concurrent worker beat us to it.
                if not provider._client_secret_enc.startswith("fernet:"):
                    provider.client_secret = stored  # setter -> mfa_encrypt
                    await wr.commit()
                    oidc_count += 1
        except Exception:
            logger.error(
                "Failed to re-encrypt OIDCProvider id=%s — skipping",
                oidc_id,
                exc_info=True,
            )
            error_count += 1

    for totp_id, stored in totp_candidates:
        if not stored:
            continue
        try:
            async with async_session() as wr:
                totp = await wr.get(UserTOTP, totp_id)
                if totp is None:
                    continue
                if not totp._secret_enc.startswith("fernet:"):
                    totp.secret = stored
                    await wr.commit()
                    totp_count += 1
        except Exception:
            logger.error(
                "Failed to re-encrypt UserTOTP id=%s — skipping",
                totp_id,
                exc_info=True,
            )
            error_count += 1

    _migration_error_count = error_count
    if oidc_count or totp_count:
        logger.info(
            "Re-encrypted legacy plaintext secrets: %d OIDC client_secret(s), %d TOTP secret(s)",
            oidc_count,
            totp_count,
        )
    elif error_count == 0:
        logger.debug("_migrate_encrypt_legacy_secrets: no rows needed re-encryption")
    if error_count:
        logger.error(
            "_migrate_encrypt_legacy_secrets: %d row(s) skipped due to errors. "
            "See /api/v1/auth/encryption-status (migration_error_count).",
            error_count,
        )


# PostgreSQL SQLSTATE codes meaning "this DDL statement has already been applied".
# We classify on these rather than on the error text because the server renders
# messages in its own ``lc_messages`` locale: a Russian-locale server answers a
# duplicate ADD COLUMN with "уже существует", which no English substring check can
# recognise. That made Bambuddy unstartable on every non-English PostgreSQL server,
# fresh or existing — create_all() runs before run_migrations(), so on a new database
# essentially every ADD COLUMN below is expected to come back as a duplicate (#2949).
_PG_ALREADY_APPLIED = frozenset(
    {
        "42701",  # duplicate_column — ALTER TABLE ADD COLUMN
        "42P07",  # duplicate_table — CREATE TABLE, CREATE INDEX
        "42710",  # duplicate_object — ADD CONSTRAINT, CREATE TRIGGER
        "23505",  # unique_violation — duplicate key
    }
)

# undefined_column. Idempotency only for RENAME COLUMN (the rename already ran);
# on any other statement a missing column means a broken schema, not a re-run.
_PG_UNDEFINED_COLUMN = "42703"


def _sqlstate(exc) -> str | None:
    """Return the PostgreSQL SQLSTATE behind a SQLAlchemy error, or None.

    None on SQLite, whose DBAPI exceptions carry no such code — and which never
    localises its messages, so the text match below stays correct there.
    """
    orig = getattr(exc, "orig", None)
    for attr in ("sqlstate", "pgcode"):
        code = getattr(orig, attr, None)
        if code:
            return str(code)
    return None


def _is_already_applied(exc, sql: str) -> bool:
    """Return True if a failed DDL statement had simply already been applied."""
    is_rename = "rename column" in sql.lower()

    state = _sqlstate(exc)
    if state is not None:
        return state in _PG_ALREADY_APPLIED or (state == _PG_UNDEFINED_COLUMN and is_rename)

    msg = str(exc).lower()
    if any(k in msg for k in ("already exists", "duplicate key", "duplicate column name", "no such column")):
        return True
    return is_rename and "column" in msg and "does not exist" in msg


# On PostgreSQL every statement that fails is written to the SERVER's log as an
# ERROR, with its text, before _safe_execute gets to swallow it. Since nearly every
# ADD COLUMN below is a re-run on every start, that was ~320 ERROR + STATEMENT
# pairs per start on every PostgreSQL install -- harmless, but it buried real
# errors and alarmed anyone who read the log. These rewrites let the server skip
# what is already there with a NOTICE (not logged by default) instead.
_PG_ADD_COLUMN = re.compile(r"^(\s*ALTER\s+TABLE\s+\S+\s+ADD\s+COLUMN\s+)(?!IF\s+NOT\s+EXISTS\b)", re.I)
_PG_CREATE = re.compile(
    r"^(\s*CREATE\s+(?:UNIQUE\s+)?(?:INDEX|TABLE)\s+)(?!IF\s+NOT\s+EXISTS\b)(?!CONCURRENTLY\b)", re.I
)
# No IF NOT EXISTS exists for these two, so the catalog is asked first.
_PG_ADD_CONSTRAINT = re.compile(r"^\s*ALTER\s+TABLE\s+(\S+)\s+ADD\s+CONSTRAINT\s+(\S+)", re.I)
_PG_RENAME_COLUMN = re.compile(r"^\s*ALTER\s+TABLE\s+(\S+)\s+RENAME\s+COLUMN\s+(\S+)\s+TO\s+", re.I)


def _is_pg_conn(conn) -> bool:
    """The connection's own dialect, so the rewrites never touch anything else."""
    return getattr(getattr(conn, "dialect", None), "name", None) == "postgresql"


def _pg_if_not_exists(sql: str) -> str:
    """ADD COLUMN / CREATE INDEX / CREATE TABLE made a no-op when already applied."""
    sql = _PG_ADD_COLUMN.sub(r"\1IF NOT EXISTS ", sql, count=1)
    return _PG_CREATE.sub(r"\1IF NOT EXISTS ", sql, count=1)


async def _pg_already_applied(conn, sql: str) -> bool:
    """Whether a constraint or a rename has already run, asked of the catalog."""
    from sqlalchemy import text

    m = _PG_ADD_CONSTRAINT.match(sql)
    if m:
        found = await conn.scalar(
            text("SELECT 1 FROM pg_constraint WHERE conname = :name AND conrelid = to_regclass(:table)"),
            {"name": m.group(2).strip('"'), "table": m.group(1)},
        )
        return found is not None
    m = _PG_RENAME_COLUMN.match(sql)
    if m:
        # The old column gone means the rename already ran -- the same reading
        # _is_already_applied gives an undefined_column on a RENAME.
        found = await conn.scalar(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = :table AND column_name = :column"
            ),
            {"table": m.group(1).strip('"'), "column": m.group(2).strip('"')},
        )
        return found is None
    return False


async def _safe_execute(conn, sql):
    """Execute a DDL migration statement, silently ignoring idempotency errors.

    Statements that had already been applied are swallowed so that re-running DDL
    migrations is safe — see :func:`_is_already_applied` for how that is decided
    (SQLSTATE on PostgreSQL, message text on SQLite). Idempotency for a missing
    column is narrowed to RENAME COLUMN, so a missing column on ADD COLUMN or
    CREATE INDEX — which would indicate schema corruption, not a re-run — is never
    silently swallowed.
    Any other error is logged and re-raised — callers must not assume silent
    recovery, as a failure will abort the migration sequence and prevent
    application startup.

    Only use for DDL statements (ALTER TABLE, CREATE INDEX, etc.).
    For DML backfills (UPDATE, DELETE) use conn.execute() directly inside
    async with conn.begin_nested() so failures are never silently swallowed.

    Uses a savepoint so that a failed statement doesn't poison the surrounding
    transaction (required for PostgreSQL).
    """
    from sqlalchemy import text

    if _is_pg_conn(conn):
        if await _pg_already_applied(conn, sql):
            return
        sql = _pg_if_not_exists(sql)

    try:
        async with conn.begin_nested():
            await conn.execute(text(sql))
    except (OperationalError, ProgrammingError) as exc:
        if not _is_already_applied(exc, sql):
            logger.error("Migration statement failed: %s | SQL: %.200s", exc, sql)
            raise


async def _table_column_exists(conn, table: str, column_name: str) -> bool:
    """Return True if ``column_name`` exists on ``table`` (table is a trusted literal)."""
    from sqlalchemy import text

    if is_sqlite():
        result = await conn.execute(text(f"PRAGMA table_info({table})"))
        return any(row[1] == column_name for row in result)
    result = await conn.execute(
        text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :tbl AND column_name = :col"
        ),
        {"tbl": table, "col": column_name},
    )
    return result.scalar_one_or_none() is not None


async def _api_keys_column_exists(conn, column_name: str) -> bool:
    """Return True if the named column exists on ``api_keys``.

    Used to gate one-shot data backfills that must run only on the migration
    that adds a column — without this, repeating the UPDATE on every startup
    would silently overwrite values the user later edited in the UI.
    Dialect-specific because SQLite has no information_schema.
    """
    return await _table_column_exists(conn, "api_keys", column_name)


async def _migrate_scope_force_color_overrides_to_plate(conn) -> None:
    """Re-scope queue items that carry another plate's filament overrides (#2551).

    Queueing several plates of one 3MF used to store the union of every selected
    plate's overrides on each item, so a ``force_color_match`` plate printing one
    colour sat at Waiting until a printer had the whole batch's palette loaded.
    The write paths now narrow to the plate, but items queued before the fix would
    stay stuck until the user deleted and re-added them by hand — with a waiting
    reason that gives no hint as to why. Repair them here instead.

    Only pending items are touched: a printing or finished item's overrides are a
    record of what it dispatched with, not an instruction. An item whose plate we
    cannot read keeps every override, per ``overrides_for_plate``. Idempotent —
    an already-scoped item narrows to itself and is not rewritten.
    """
    import json
    from pathlib import Path

    from sqlalchemy import text

    from backend.app.services.filament_requirements import overrides_for_plate

    rows = (
        await conn.execute(
            text(
                "SELECT q.id, q.plate_id, q.filament_overrides, "
                "a.file_path AS archive_path, l.file_path AS library_path "
                "FROM print_queue q "
                "LEFT JOIN print_archives a ON a.id = q.archive_id "
                "LEFT JOIN library_files l ON l.id = q.library_file_id "
                "WHERE q.status = 'pending' "
                "AND q.plate_id IS NOT NULL "
                "AND q.filament_overrides IS NOT NULL"
            )
        )
    ).fetchall()

    repaired = 0
    for row in rows:
        try:
            overrides = json.loads(row.filament_overrides)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(overrides, list) or not overrides:
            continue

        stored_path = row.archive_path or row.library_path
        if not stored_path:
            continue
        path = Path(stored_path)
        if not path.is_absolute():
            path = settings.base_dir / stored_path

        scoped = overrides_for_plate(overrides, path, row.plate_id)
        if len(scoped) == len(overrides):
            continue

        async with conn.begin_nested():
            await conn.execute(
                text("UPDATE print_queue SET filament_overrides = :overrides WHERE id = :id"),
                {"overrides": json.dumps(scoped) if scoped else None, "id": row.id},
            )
        repaired += 1

    if repaired:
        logger.info(
            "Re-scoped the filament overrides of %d queued item(s) to the plate they print (#2551)",
            repaired,
        )


async def _migrate_scope_run_filament_to_plate(conn) -> None:
    """Repair completed print-log rows that stored a multi-plate 3MF's whole-file
    filament (and cost) instead of the printed plate's (#2614).

    When the AMS tracker measured nothing for a completed run, the per-run filament
    fell back to ``PrintArchive.filament_used_grams`` — the sum over EVERY plate of
    the source 3MF (right for the archive card / project rollup, wrong for one
    printed plate). So each printed plate of a 22-plate file logged the full ~12 kg,
    inflating lifetime / user / project / filament stats by the plate count. The
    forward fix scopes new rows; this repairs the rows already written.

    Only completed rows whose stored grams EXACTLY equal the archive's whole-file
    value are touched — that is the mis-copy signature. Tracker-measured rows (a
    rounded spool-delta sum) and partial-progress rows (scaled to progress) never
    match, so they are never clobbered. Cost is scaled by the plate's share of the
    whole so it stays consistent with the corrected grams. Runs AFTER the #2603
    archive plate_id backfill so ``print_archives.plate_id`` is populated.

    Gated to run **exactly once** via a settings flag. This is not merely for
    idempotency: a genuine single-plate print carries a ``plate_id`` too (the UI
    always sends one), and for it the plate estimate legitimately equals the
    whole-file value — so those rows match the signature on every boot. Without
    the one-shot gate we would re-parse every single-plate 3MF on the print log at
    each startup, a cost that grows without bound with print history. One pass is
    enough: the forward fix keeps all new rows correct.
    """
    from pathlib import Path

    from sqlalchemy import text

    from backend.app.utils.threemf_tools import extract_plate_metadata_from_3mf

    flag = "_backfill_2614_plate_filament_done"

    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already:
            return

        rows = (
            await conn.execute(
                text(
                    "SELECT ple.id AS entry_id, ple.filament_used_grams AS grams, ple.cost AS cost, "
                    "a.plate_id AS plate_id, a.filament_used_grams AS whole_grams, a.file_path AS file_path "
                    "FROM print_log_entries ple "
                    "JOIN print_archives a ON a.id = ple.archive_id "
                    "WHERE ple.status = 'completed' "
                    "AND a.plate_id IS NOT NULL "
                    "AND a.file_path IS NOT NULL "
                    "AND a.filament_used_grams IS NOT NULL "
                    "AND ple.filament_used_grams IS NOT NULL "
                    "AND ple.filament_used_grams = a.filament_used_grams"
                )
            )
        ).fetchall()

        corrected = 0
        grams_removed = 0.0
        for row in rows:
            path = Path(row.file_path)
            if not path.is_absolute():
                path = settings.base_dir / row.file_path
            if not path.exists():
                continue
            try:
                plate_grams = extract_plate_metadata_from_3mf(path, row.plate_id).filament_used_grams
            except Exception as exc:
                logger.warning(
                    "[#2614] could not read plate %s of %s for log entry %s: %s",
                    row.plate_id,
                    row.file_path,
                    row.entry_id,
                    exc,
                )
                continue
            if not plate_grams or plate_grams <= 0:
                continue
            new_grams = round(plate_grams, 2)
            if abs(new_grams - (row.grams or 0)) < 0.01:
                continue  # nothing to change (e.g. a genuine single-plate file)
            new_cost = row.cost
            whole = row.whole_grams or 0
            if row.cost and whole > 0:
                new_cost = round(row.cost * (plate_grams / whole), 2)
            await conn.execute(
                text("UPDATE print_log_entries SET filament_used_grams = :g, cost = :c WHERE id = :id"),
                {"g": new_grams, "c": new_cost, "id": row.entry_id},
            )
            corrected += 1
            grams_removed += (row.grams or 0) - new_grams

        if corrected:
            logger.info(
                "[#2614] Re-scoped %d completed print-log row(s) from whole-file to plate filament "
                "(removed %.0f g of over-counted usage from statistics)",
                corrected,
                grams_removed,
            )

        # Mark done unconditionally (even when nothing matched) so this one-shot
        # never re-scans the print log on subsequent boots. id/timestamps come
        # from the table's own defaults; "key" is quoted as it's a keyword.
        await conn.execute(
            text('INSERT INTO settings ("key", value) VALUES (:k, :v)'),
            {"k": flag, "v": "true"},
        )


async def _reclassify_sliced_3mf_library_files(conn) -> None:
    """Re-type library rows holding a sliced 3MF that does not say so (#2993).

    ``file_type`` was decided from the filename alone, so a sliced 3MF whose
    name lacks the ``.gcode`` infix landed as a source-only project. That is
    not a rare shape: a plate exported from Studio, or a print dispatched
    through the cloud, reaches the archive as ``Foo.3mf`` with its G-code
    intact, and downloading one and re-importing it produced a library file
    Bambuddy refused to offer a Print button for. The forward fix classifies on
    content; this pass reaches the rows already stored.

    One-shot, for the same reason the #2614 backfill is: a genuine source 3MF
    keeps matching ``file_type = '3mf'`` forever, so without the gate every
    boot would re-open every model file in the library.

    External rows are deliberately skipped. They point at a mount that may be
    slow, unmounted, or enormous, and startup is the worst possible place to
    find that out -- the folder's own scan re-types them with no such risk.
    """
    from pathlib import Path

    from sqlalchemy import text

    from backend.app.utils.threemf_tools import carries_gcode

    flag = "_backfill_2993_sliced_3mf_type_done"

    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already:
            return

        rows = (
            await conn.execute(
                text(
                    "SELECT id, file_path FROM library_files "
                    "WHERE file_type = '3mf' AND deleted_at IS NULL "
                    "AND file_path IS NOT NULL AND file_path <> '' "
                    "AND (is_external IS NULL OR is_external = :false_val)"
                ),
                {"false_val": False},
            )
        ).fetchall()

        reclassified = 0
        for row in rows:
            path = Path(row.file_path)
            if not path.is_absolute():
                path = settings.base_dir / row.file_path
            # carries_gcode swallows a missing or unreadable file, so a library
            # with holes in it still finishes the pass.
            if not carries_gcode(path):
                continue
            await conn.execute(
                text("UPDATE library_files SET file_type = 'gcode.3mf' WHERE id = :id"),
                {"id": row.id},
            )
            reclassified += 1

        if reclassified:
            logger.info(
                "[#2993] Re-typed %d library file(s) from source 3MF to sliced -- they carry G-code",
                reclassified,
            )

        # Marked done even when nothing matched, so the scan never repeats.
        await conn.execute(
            text('INSERT INTO settings ("key", value) VALUES (:k, :v)'),
            {"k": flag, "v": "true"},
        )


async def _reclassify_unsliced_gcode_3mf_library_files(conn) -> None:
    """Re-type library rows named ``.gcode.3mf`` that hold no G-code (#3435).

    The reverse of #2993's pass: ``file_type`` trusted a ``.gcode.3mf`` name,
    and Studio saves an unsliced project under whatever name it is given. Such
    a file was offered Print and then refused at the queue, with a cost centre
    as "Estimated cost is required for cost center prints". The forward fix
    classifies on content; this pass reaches the rows already stored.

    One-shot and local files only, for the same reasons as #2993's pass. Only
    a zip that opens and holds no G-code is re-typed: a missing file is left
    as it is.
    """
    from pathlib import Path

    from sqlalchemy import text

    from backend.app.utils.threemf_tools import is_unsliced_3mf

    flag = "_backfill_3435_unsliced_gcode_3mf_type_done"

    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already:
            return

        rows = (
            await conn.execute(
                text(
                    "SELECT id, file_path FROM library_files "
                    "WHERE file_type = 'gcode.3mf' AND deleted_at IS NULL "
                    "AND file_path IS NOT NULL AND file_path <> '' "
                    "AND (is_external IS NULL OR is_external = :false_val)"
                ),
                {"false_val": False},
            )
        ).fetchall()

        reclassified = 0
        for row in rows:
            path = Path(row.file_path)
            if not path.is_absolute():
                path = settings.base_dir / row.file_path
            if not is_unsliced_3mf(path):
                continue
            await conn.execute(
                text("UPDATE library_files SET file_type = '3mf' WHERE id = :id"),
                {"id": row.id},
            )
            reclassified += 1

        if reclassified:
            logger.info(
                "[#3435] Re-typed %d library file(s) named .gcode.3mf to source 3MF -- they hold no G-code",
                reclassified,
            )

        # Marked done even when nothing matched, so the scan never repeats.
        await conn.execute(
            text('INSERT INTO settings ("key", value) VALUES (:k, :v)'),
            {"k": flag, "v": "true"},
        )


def _hash_hex_colors(value: str) -> str:
    """``FF8800FF,#00AE42`` -> ``#FF8800,#00AE42``: bare 6- or 8-digit hex
    tokens get the ``#`` and lose the alpha byte; everything else is kept."""
    tokens = []
    for token in value.split(","):
        bare = token.strip()
        if re.fullmatch(r"[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?", bare):
            token = f"#{bare[:6].upper()}"
        tokens.append(token)
    return ",".join(tokens)


async def _repair_bare_hex_filament_colors(conn) -> None:
    """Give the colours of archives made without their 3MF a ``#``.

    Such archives took their colours from the printer's AMS report and stored
    them as it sends them (``FF8800FF``), so their swatches stayed blank and the
    colour filter listed them apart from the same colour elsewhere. New ones are
    written as ``#FF8800``; this brings the existing archives, and the print log
    entries copied from them, in line.

    Repeatable rather than flagged, like the failure-reason repair: the query
    only picks values with a token lacking ``#``, and a repaired value has
    none, so a second run changes nothing, while a restored older database is
    still repaired.
    """
    from sqlalchemy import text

    async with conn.begin_nested():
        # nosec B608  # ``table`` comes from the literal tuple below.
        for table in ("print_archives", "print_log_entries"):
            rows = (
                await conn.execute(
                    text(
                        f"SELECT id, filament_color FROM {table} "  # nosec B608
                        "WHERE filament_color IS NOT NULL AND filament_color != '' "
                        "AND (filament_color NOT LIKE '#%' OR REPLACE(filament_color, ',#', '') LIKE '%,%')"
                    )
                )
            ).fetchall()
            for row_id, color in rows:
                repaired = _hash_hex_colors(color)
                if repaired != color:
                    await conn.execute(
                        text(f"UPDATE {table} SET filament_color = :c WHERE id = :i"),  # nosec B608
                        {"c": repaired, "i": row_id},
                    )


async def _backfill_archive_bed_temperature(conn) -> None:
    """Fill in ``print_archives.bed_temperature`` for archives written before #2989.

    Bed temperature was read by looking for a ``bed_temperature`` key, which
    BambuStudio does not write -- it stores a per-filament array per plate type
    and names the fitted plate in ``curr_bed_type``. Every archive from a Bambu
    slice therefore stored NULL: 0 of 455 real 3MFs resolved on the install this
    was measured on. The forward fix reads the right array; without this, every
    archive made before it stays blank, and preheat keeps falling back to the
    keep-warm bed temperature when those jobs are reprinted from the queue.

    Only rows that are still NULL are touched, and only from the 3MF already on
    disk -- nothing is invented and nothing already recorded is overwritten. An
    archive whose file is gone (a no-3MF fallback, or one whose 3MF has been
    cleaned up) is skipped and stays NULL, which is the honest answer.

    Gated to run exactly once via a settings flag, like #2614's repair. The
    work itself is repeatable -- it only fills NULLs -- but the rows it cannot
    fill are exactly the ones it would re-open on every boot, and that set grows
    with print history.
    """
    from pathlib import Path

    from sqlalchemy import text

    from backend.app.utils.threemf_tools import extract_bed_temperature_from_3mf

    flag = "_backfill_2989_bed_temperature_done"

    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already is not None:
            # Presence, not truthiness. A flag row that somehow holds an empty
            # string would otherwise re-run and then fail the unique key on the
            # INSERT below -- which, at startup, is a boot loop.
            return

        rows = (
            await conn.execute(
                text(
                    "SELECT id, file_path FROM print_archives "
                    "WHERE bed_temperature IS NULL "
                    "AND file_path IS NOT NULL AND file_path != ''"
                )
            )
        ).fetchall()

        filled = 0
        for row in rows:
            # Per row, and broad, for the reason in the extractor's docstring:
            # nothing above this has a handler, so one unreadable archive must
            # not cost the user their boot. #2614's repair guards its rows the
            # same way.
            try:
                path = Path(row.file_path)
                if not path.is_absolute():
                    path = settings.base_dir / row.file_path
                if not path.exists():
                    continue
                temperature = extract_bed_temperature_from_3mf(path)
            except Exception as exc:
                logger.warning("[#2989] could not read %s for archive %s: %s", row.file_path, row.id, exc)
                continue
            if not temperature:
                continue
            await conn.execute(
                text("UPDATE print_archives SET bed_temperature = :t WHERE id = :id"),
                {"t": temperature, "id": row.id},
            )
            filled += 1

        if filled:
            logger.info(
                "[#2989] Read the bed temperature from the 3MF for %d archive(s) that had none",
                filled,
            )

        # Marked done even when nothing matched, so the rows it could not fill --
        # which are exactly the ones it would re-open every boot -- are not
        # rescanned forever. Same shape as #2614's one-shot.
        await conn.execute(
            text('INSERT INTO settings ("key", value) VALUES (:k, :v)'),
            {"k": flag, "v": "true"},
        )


async def _migrate_drop_library_print_name(conn) -> None:
    """Strip the embedded 3MF Title (``print_name``) from library file metadata (#1489).

    Library files stored the 3MF's ``<metadata name="Title">`` as
    ``file_metadata.print_name`` — generic ("Exported 3D Model") for Bambu
    Studio exports, a marketing title for MakerWorld downloads — and the
    FileManager wrongly preferred it over the filename for the card label,
    search and sort. New imports no longer store it; this clears it from rows
    imported before the fix so existing libraries don't need a rename
    round-trip. Idempotent — rows without the key are untouched.
    """
    from sqlalchemy import text

    async with conn.begin_nested():
        if is_sqlite():
            await conn.execute(
                text(
                    "UPDATE library_files SET file_metadata = json_remove(file_metadata, '$.print_name') "
                    "WHERE json_extract(file_metadata, '$.print_name') IS NOT NULL"
                )
            )
        else:
            # file_metadata is a JSON (not JSONB) column — cast to jsonb for the
            # key-exists test (jsonb_exists, avoiding the `?` operator which
            # clashes with driver parameter syntax) and the `- key` removal.
            await conn.execute(
                text(
                    "UPDATE library_files SET file_metadata = (file_metadata::jsonb - 'print_name')::json "
                    "WHERE jsonb_exists(file_metadata::jsonb, 'print_name')"
                )
            )


async def _migrate_update_auto_link_constraint(conn) -> None:
    """Update the auto_link CHECK constraint to allow Fall C (custom email claim).

    Old formula: auto_link = FALSE OR (require_ev = TRUE AND email_claim = 'email')
    New formula: auto_link = FALSE OR email_claim != 'email' OR require_ev = TRUE

    Only Fall B (email_claim='email' + require_ev=False) remains blocked.
    Fall C (custom claim, e.g. Azure preferred_username/upn) is now allowed.

    PostgreSQL: DROP CONSTRAINT IF EXISTS + ADD new formula via _safe_execute (idempotent).
    SQLite: table recreation when old formula is detected in sqlite_master (idempotent).
    """
    from sqlalchemy import text

    _NEW_FORMULA = "auto_link_existing_accounts = FALSE OR email_claim != 'email' OR require_email_verified = TRUE"
    _CONSTRAINT_NAME = "ck_auto_link_requires_verified_email_claim"

    if not is_sqlite():
        await _safe_execute(conn, f"ALTER TABLE oidc_providers DROP CONSTRAINT IF EXISTS {_CONSTRAINT_NAME}")
        await _safe_execute(
            conn,
            f"ALTER TABLE oidc_providers ADD CONSTRAINT {_CONSTRAINT_NAME} CHECK ({_NEW_FORMULA})",
        )
    else:
        row = (
            await conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='oidc_providers'"))
        ).fetchone()
        # Only recreate if the old (more restrictive) formula is still present.
        # Fresh installs created with the new __table_args__ already have the correct formula.
        # Installs without any constraint (pre-SEC-1 upgrades) are skipped — app-level guards suffice.
        if row and "require_email_verified = TRUE AND email_claim = 'email'" in row[0]:
            try:
                async with conn.begin_nested():
                    await conn.execute(text("DROP TABLE IF EXISTS oidc_providers_v2"))
                    await conn.execute(
                        text(
                            "CREATE TABLE oidc_providers_v2 ("
                            "id INTEGER NOT NULL, "
                            "name VARCHAR(100) NOT NULL, "
                            "issuer_url VARCHAR(500) NOT NULL, "
                            "client_id VARCHAR(255) NOT NULL, "
                            "client_secret VARCHAR(512) NOT NULL, "
                            "scopes VARCHAR(500), "
                            "is_enabled BOOLEAN, "
                            "auto_create_users BOOLEAN, "
                            "auto_link_existing_accounts BOOLEAN DEFAULT 0, "
                            "email_claim VARCHAR(64) DEFAULT 'email', "
                            "require_email_verified BOOLEAN DEFAULT 1, "
                            "icon_url TEXT, "
                            "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                            "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                            "PRIMARY KEY (id), "
                            f"UNIQUE (name), "
                            f"CONSTRAINT {_CONSTRAINT_NAME} CHECK ({_NEW_FORMULA})"
                            ")"
                        )
                    )
                    await conn.execute(
                        text(
                            "INSERT INTO oidc_providers_v2 "
                            "(id, name, issuer_url, client_id, client_secret, scopes, is_enabled, "
                            "auto_create_users, auto_link_existing_accounts, email_claim, "
                            "require_email_verified, icon_url, created_at, updated_at) "
                            "SELECT id, name, issuer_url, client_id, client_secret, scopes, is_enabled, "
                            "auto_create_users, auto_link_existing_accounts, email_claim, "
                            "require_email_verified, icon_url, created_at, updated_at "
                            "FROM oidc_providers"
                        )
                    )
                    original = (await conn.execute(text("SELECT count(*) FROM oidc_providers"))).scalar_one()
                    copied = (await conn.execute(text("SELECT count(*) FROM oidc_providers_v2"))).scalar_one()
                    if copied != original:
                        raise RuntimeError(
                            f"auto_link constraint migration: row count mismatch after copy "
                            f"({original} in source, {copied} in copy)"
                        )
                    await conn.execute(text("DROP TABLE oidc_providers"))
                    await conn.execute(text("ALTER TABLE oidc_providers_v2 RENAME TO oidc_providers"))
            except Exception as exc:
                logger.error(
                    "auto_link constraint update (SQLite table recreation) FAILED: %s",
                    exc,
                    exc_info=True,
                )
                raise


async def _migrate_widen_spoolman_slot_ams_id_range(conn) -> None:
    """Bring spoolman_slot_assignments' CHECKs up to the model's (AMS-HT #1274, the H3C's AMS 3H, the P3C's AMS 3P).

    ck_ams_id_range, oldest formula: (ams_id >= 0 AND ams_id <= 7) OR ams_id = 255
    #1274 added AMS-HT:  ... OR (ams_id >= 128 AND ams_id <= 191) OR ams_id = 255
    Then the AMS 3H:     ... OR ams_id = 32 OR ...
    Now also the AMS 3P: ... OR ams_id IN (32, 33) OR ...
    ck_tray_id_range:    tray_id 0-3, and 4-8 for ams_id 32 / 33 / 255 (models.spoolman_slot_assignment)

    The H2C/H2D AMS-HT reports ams_id 128+. The H3C's AMS 3H is unit 32 with
    nine slots, the P3C's AMS 3P unit 33 with seven (#3737), and their
    per-hotend external inputs are stored as (255, 2-8).
    The old constraints rejected every such slot link with
    `IntegrityError: CHECK constraint failed`. A table whose tray check is a
    plain ``tray_id <= 8`` gets the final form too, without any row on slot 4-8
    of another unit (no AMS has such a slot).

    PostgreSQL: DROP CONSTRAINT IF EXISTS + ADD new formula via _safe_execute.
    SQLite: table recreation when an older formula is detected in
    sqlite_master. Fresh installs get the model's constraints from create_all.
    """
    from sqlalchemy import text

    from backend.app.models.spoolman_slot_assignment import AMS_ID_CHECK, TRAY_ID_CHECK

    if not is_sqlite():
        await _safe_execute(conn, "ALTER TABLE spoolman_slot_assignments DROP CONSTRAINT IF EXISTS ck_ams_id_range")
        await _safe_execute(
            conn, f"ALTER TABLE spoolman_slot_assignments ADD CONSTRAINT ck_ams_id_range CHECK ({AMS_ID_CHECK})"
        )
        await _safe_execute(conn, "ALTER TABLE spoolman_slot_assignments DROP CONSTRAINT IF EXISTS ck_tray_id_range")
        dropped = await conn.execute(
            text(f"DELETE FROM spoolman_slot_assignments WHERE NOT ({TRAY_ID_CHECK})")  # nosec B608  # the model's constant CHECK text
        )
        if dropped.rowcount:
            logger.warning("Dropped %d Spoolman slot assignment(s) naming a slot no AMS has", dropped.rowcount)
        await _safe_execute(
            conn, f"ALTER TABLE spoolman_slot_assignments ADD CONSTRAINT ck_tray_id_range CHECK ({TRAY_ID_CHECK})"
        )
        return

    row = (
        await conn.execute(
            text("SELECT sql FROM sqlite_master WHERE type='table' AND name='spoolman_slot_assignments'")
        )
    ).fetchone()
    if not row:
        return
    sql = row[0] or ""
    # Already in the final form (a previous start, or create_all on a fresh install).
    if AMS_ID_CHECK in sql and TRAY_ID_CHECK in sql:
        return
    # Pre-migration table without any CHECK constraint at all → leave alone;
    # the app-level validation handles correctness and we don't risk a
    # destructive table rebuild for a constraint that isn't blocking anyone.
    if "ck_ams_id_range" not in sql and "ams_id <= 7" not in sql:
        return

    try:
        async with conn.begin_nested():
            await conn.execute(text("DROP TABLE IF EXISTS spoolman_slot_assignments_v2"))
            await conn.execute(
                text(
                    "CREATE TABLE spoolman_slot_assignments_v2 ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "printer_id INTEGER NOT NULL REFERENCES printers(id) ON DELETE CASCADE, "
                    "ams_id INTEGER NOT NULL, "
                    "tray_id INTEGER NOT NULL, "
                    "spoolman_spool_id INTEGER NOT NULL, "
                    "assigned_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                    "CONSTRAINT uq_slot_assignment UNIQUE(printer_id, ams_id, tray_id), "
                    f"CONSTRAINT ck_ams_id_range CHECK ({AMS_ID_CHECK}), "
                    f"CONSTRAINT ck_tray_id_range CHECK ({TRAY_ID_CHECK})"
                    ")"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO spoolman_slot_assignments_v2 "  # nosec B608  # the model's constant CHECK text
                    "(id, printer_id, ams_id, tray_id, spoolman_spool_id, assigned_at) "
                    "SELECT id, printer_id, ams_id, tray_id, spoolman_spool_id, assigned_at "
                    f"FROM spoolman_slot_assignments WHERE {TRAY_ID_CHECK}"
                )
            )
            original = (await conn.execute(text("SELECT count(*) FROM spoolman_slot_assignments"))).scalar_one()
            kept = (
                await conn.execute(
                    text(f"SELECT count(*) FROM spoolman_slot_assignments WHERE {TRAY_ID_CHECK}")  # nosec B608  # the model's constant CHECK text
                )
            ).scalar_one()
            copied = (await conn.execute(text("SELECT count(*) FROM spoolman_slot_assignments_v2"))).scalar_one()
            if copied != kept:
                raise RuntimeError(
                    f"spoolman_slot_assignments migration: row count mismatch after copy "
                    f"({kept} to keep in source, {copied} in copy)"
                )
            if original != kept:
                logger.warning("Dropped %d Spoolman slot assignment(s) naming a slot no AMS has", original - kept)
            await conn.execute(text("DROP TABLE spoolman_slot_assignments"))
            await conn.execute(text("ALTER TABLE spoolman_slot_assignments_v2 RENAME TO spoolman_slot_assignments"))
            # The index sits on the renamed table; recreate it idempotently
            # to handle older sqlite versions that don't auto-rename indexes.
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_slot_assignment_spool "
                    "ON spoolman_slot_assignments (spoolman_spool_id)"
                )
            )
    except Exception as exc:
        logger.error(
            "spoolman_slot_assignments ck_ams_id_range widening (SQLite table recreation) FAILED: %s",
            exc,
            exc_info=True,
        )
        raise


async def _migrate_create_finance_tables(conn) -> None:
    """Create finance tables missing from databases that predate billing.

    ``Base.metadata.create_all()`` covers fresh installs, but upgrade and
    restore paths can run the handwritten migrations against an existing
    PostgreSQL schema.  The finance column migrations below must therefore not
    assume these tables already exist.

    ``UserWallet`` is mapped to ``user_wallets``.
    """
    if is_sqlite():
        statements = [
            """
            CREATE TABLE IF NOT EXISTS cost_centers (
                id INTEGER PRIMARY KEY,
                code VARCHAR(32) NOT NULL UNIQUE,
                name VARCHAR(150) NOT NULL,
                is_active BOOLEAN NOT NULL DEFAULT 1,
                is_private BOOLEAN NOT NULL DEFAULT 0,
                owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                total_budget NUMERIC(14,2),
                monthly_budget NUMERIC(14,2),
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS user_wallets (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
                balance NUMERIC(14,2) NOT NULL DEFAULT 0.0,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS cost_center_members (
                id INTEGER PRIMARY KEY,
                cost_center_id INTEGER NOT NULL REFERENCES cost_centers(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                can_print BOOLEAN NOT NULL DEFAULT 1,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_cost_center_members_cc_user UNIQUE (cost_center_id, user_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS wallet_transactions (
                id INTEGER PRIMARY KEY,
                user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                cost_center_id INTEGER REFERENCES cost_centers(id) ON DELETE SET NULL,
                transaction_type VARCHAR(40) NOT NULL,
                amount NUMERIC(14,2) NOT NULL,
                balance_after NUMERIC(14,2),
                description TEXT,
                created_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                print_run_id VARCHAR(100),
                print_archive_id INTEGER REFERENCES print_archives(id) ON DELETE SET NULL,
                print_queue_id INTEGER REFERENCES print_queue(id) ON DELETE SET NULL,
                is_voided BOOLEAN NOT NULL DEFAULT 0,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT ck_wallet_transactions_transaction_type CHECK (
                    transaction_type IN ('print_charge', 'deposit', 'withdraw', 'manual_adjustment')
                )
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS budget_reservations (
                id INTEGER PRIMARY KEY,
                cost_center_id INTEGER NOT NULL REFERENCES cost_centers(id) ON DELETE CASCADE,
                amount NUMERIC(14,2) NOT NULL,
                status VARCHAR(20) NOT NULL,
                source_type VARCHAR(50) NOT NULL,
                source_id INTEGER,
                print_archive_id INTEGER REFERENCES print_archives(id) ON DELETE SET NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                released_at DATETIME
            )
            """,
        ]
    else:
        statements = [
            """
            CREATE TABLE IF NOT EXISTS cost_centers (
                id SERIAL PRIMARY KEY,
                code VARCHAR(32) NOT NULL UNIQUE,
                name VARCHAR(150) NOT NULL,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                is_private BOOLEAN NOT NULL DEFAULT FALSE,
                owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                total_budget NUMERIC(14,2),
                monthly_budget NUMERIC(14,2),
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS user_wallets (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
                balance NUMERIC(14,2) NOT NULL DEFAULT 0.0,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS cost_center_members (
                id SERIAL PRIMARY KEY,
                cost_center_id INTEGER NOT NULL REFERENCES cost_centers(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                can_print BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_cost_center_members_cc_user UNIQUE (cost_center_id, user_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS wallet_transactions (
                id SERIAL PRIMARY KEY,
                user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                cost_center_id INTEGER REFERENCES cost_centers(id) ON DELETE SET NULL,
                transaction_type VARCHAR(40) NOT NULL,
                amount NUMERIC(14,2) NOT NULL,
                balance_after NUMERIC(14,2),
                description TEXT,
                created_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                print_run_id VARCHAR(100),
                print_archive_id INTEGER REFERENCES print_archives(id) ON DELETE SET NULL,
                print_queue_id INTEGER REFERENCES print_queue(id) ON DELETE SET NULL,
                is_voided BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT ck_wallet_transactions_transaction_type CHECK (
                    transaction_type IN ('print_charge', 'deposit', 'withdraw', 'manual_adjustment')
                )
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS budget_reservations (
                id SERIAL PRIMARY KEY,
                cost_center_id INTEGER NOT NULL REFERENCES cost_centers(id) ON DELETE CASCADE,
                amount NUMERIC(14,2) NOT NULL,
                status VARCHAR(20) NOT NULL,
                source_type VARCHAR(50) NOT NULL,
                source_id INTEGER,
                print_archive_id INTEGER REFERENCES print_archives(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                released_at TIMESTAMP
            )
            """,
        ]

    for statement in statements:
        await _safe_execute(conn, statement)


async def _migrate_create_finance_indexes(conn) -> None:
    """Create finance indexes after legacy tables have received new columns."""
    # Older billing migrations created this as a non-unique index. Recreate it
    # so upgraded databases enforce the same constraint as the ORM model.
    await _safe_execute(conn, "DROP INDEX IF EXISTS ix_cost_centers_code")
    indexes = [
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_cost_centers_code ON cost_centers (code)",
        "CREATE INDEX IF NOT EXISTS ix_cost_centers_name ON cost_centers (name)",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_user_wallets_user_id ON user_wallets (user_id)",
        "CREATE INDEX IF NOT EXISTS ix_cost_center_members_cost_center_id ON cost_center_members (cost_center_id)",
        "CREATE INDEX IF NOT EXISTS ix_cost_center_members_user_id ON cost_center_members (user_id)",
        "CREATE INDEX IF NOT EXISTS ix_wallet_transactions_user_id ON wallet_transactions (user_id)",
        "CREATE INDEX IF NOT EXISTS ix_wallet_transactions_cost_center_id ON wallet_transactions (cost_center_id)",
        "CREATE INDEX IF NOT EXISTS ix_wallet_transactions_transaction_type ON wallet_transactions (transaction_type)",
        "CREATE INDEX IF NOT EXISTS ix_wallet_transactions_created_by_user_id "
        "ON wallet_transactions (created_by_user_id)",
        "CREATE INDEX IF NOT EXISTS ix_wallet_transactions_print_run_id ON wallet_transactions (print_run_id)",
        "CREATE INDEX IF NOT EXISTS ix_wallet_transactions_print_archive_id ON wallet_transactions (print_archive_id)",
        "CREATE INDEX IF NOT EXISTS ix_wallet_transactions_print_queue_id ON wallet_transactions (print_queue_id)",
        "CREATE INDEX IF NOT EXISTS ix_wallet_transactions_created_at ON wallet_transactions (created_at)",
        "CREATE INDEX IF NOT EXISTS ix_budget_reservations_cost_center_id ON budget_reservations (cost_center_id)",
        "CREATE INDEX IF NOT EXISTS ix_budget_reservations_status ON budget_reservations (status)",
        "CREATE INDEX IF NOT EXISTS ix_budget_reservations_source_type ON budget_reservations (source_type)",
        "CREATE INDEX IF NOT EXISTS ix_budget_reservations_source_id ON budget_reservations (source_id)",
        "CREATE INDEX IF NOT EXISTS ix_budget_reservations_print_archive_id ON budget_reservations (print_archive_id)",
    ]
    for statement in indexes:
        await _safe_execute(conn, statement)


async def _migrate_finance_money_to_numeric(conn) -> None:
    """Convert persisted finance money columns on PostgreSQL upgrades."""
    if is_sqlite():
        # SQLite uses dynamic type affinity. New tables declare NUMERIC, while
        # existing values remain protected by cent-rounding at write/rebuild.
        return

    columns = {
        "cost_centers": ("total_budget", "monthly_budget"),
        "user_wallets": ("balance",),
        "wallet_transactions": ("amount", "balance_after"),
        "budget_reservations": ("amount",),
    }
    for table_name, column_names in columns.items():
        for column_name in column_names:
            await _safe_execute(
                conn,
                f"ALTER TABLE {table_name} ALTER COLUMN {column_name} "
                f"TYPE NUMERIC(14,2) USING ROUND({column_name}::numeric, 2)",
            )


async def _migrate_drop_wallet_currency(conn) -> None:
    """Remove ``user_wallets.currency`` (#3123).

    An install has one currency, held in the ``currency`` app setting. The
    column stored whatever was configured when a wallet row happened to be
    created -- and three of its four writers hardcoded "EUR" -- so it could
    only ever disagree with the setting. Everything reads the setting now, so
    the column would otherwise sit here unread -- a trap for the next person
    who finds it and assumes it means something.

    Skipped on SQLite older than 3.35, which has no DROP COLUMN. Leaving the
    column in place there costs nothing: no code references it and it carries
    a DEFAULT, so inserts that omit it still succeed.
    """
    if is_sqlite():
        import sqlite3

        if sqlite3.sqlite_version_info < (3, 35, 0):
            logger.info(
                "SQLite %s has no ALTER TABLE DROP COLUMN; leaving the unused user_wallets.currency in place",
                sqlite3.sqlite_version,
            )
            return
        await _safe_execute(conn, "ALTER TABLE user_wallets DROP COLUMN currency")
        return

    await _safe_execute(conn, "ALTER TABLE user_wallets DROP COLUMN IF EXISTS currency")


async def _migrate_add_print_archive_cost_center(conn) -> None:
    """Add the nullable cost-center link missing from pre-billing archives."""
    await _safe_execute(
        conn,
        "ALTER TABLE print_archives ADD COLUMN cost_center_id INTEGER REFERENCES cost_centers(id) ON DELETE SET NULL",
    )


# Historical failure-reason labels, mapped to the canonical key that replaced
# them (issue #2974).
#
# Three writers used to put three different spellings of one cause into
# ``failure_reason``: the backend wrote English display labels, older versions
# of the archive editor wrote the *translated* label in whatever locale that
# user was running, and two stale-archive paths wrote English prose sentences.
# The Failure Analysis widget groups on the raw column, so one real cause could
# occupy several buckets -- measured on a live install before this landed: 91
# rows reading "User cancelled" beside 1 reading "userCancelled", which in an
# English UI rendered as the same words twice with different counts.
#
# This is deliberately a FROZEN SNAPSHOT rather than something derived from the
# locale files at run time. It maps values as they were written historically; if
# a translation is reworded tomorrow, the old string is still what sits in the
# database and still has to map. Regenerating it from ``en.ts`` and friends
# would silently stop recognising the very rows it exists to convert.
#
# Every label here resolves to exactly one key -- verified across all 14 locales
# with no collisions -- so the conversion is exact rather than a best guess. A
# value that is NOT in this map (free text from an older build, a translation
# since edited) is deliberately left alone: it already renders through the
# ``defaultValue`` fallback in both the editor and the Statistics breakdown, and
# guessing at it would be worse than leaving one honest string in its own bucket.
_LEGACY_FAILURE_REASON_LABELS: dict[str, str] = {
    # Written by the offline queue stop before it stored the key (PC-C4).
    "Stopped by user (printer was offline)": "userCancelled",
    "Adhesion failure": "adhesionFailure",
    "Agotamiento del filamento": "filamentRunout",
    "Alabeo": "warping",
    "Altro": "other",
    "Annullato dall'utente": "userCancelled",
    "Annulé par l'utilisateur": "userCancelled",
    "Aucune mise à jour d'état reçue": "noStatusUpdate",
    "Autre": "other",
    "Az ekstrüzyon": "underExtrusion",
    "Bico entupido": "cloggedNozzle",
    "Boquilla obstruida": "cloggedNozzle",
    "Buse bouchée": "cloggedNozzle",
    "Bükülme": "warping",
    "Cancelada por el usuario": "userCancelled",
    "Cancelado pelo usuário": "userCancelled",
    "Clogged nozzle": "cloggedNozzle",
    "Corte de corriente": "powerFailure",
    "Coupure courant": "powerFailure",
    "Deformazione": "warping",
    "Deslocamento de camada": "layerShift",
    "Desplazamiento de capa": "layerShift",
    "Diğer": "other",
    "Door gebruiker geannuleerd": "userCancelled",
    "Draadvorming": "stringing",
    "Durum güncellemesi alınmadı": "noStatusUpdate",
    "Décalage de couche": "layerShift",
    "Défaut d'adhésion": "adhesionFailure",
    "Empenamento": "warping",
    "Espagueti / Desprendido": "spaghettiDetached",
    "Fadenziehen": "stringing",
    "Falha de adesão": "adhesionFailure",
    "Falha de energia": "powerFailure",
    "Fallimento adesione": "adhesionFailure",
    "Fallo de adhesión": "adhesionFailure",
    "Filament aufgebraucht": "filamentRunout",
    "Filament bitti": "filamentRunout",
    "Filament fini": "filamentRunout",
    "Filament op": "filamentRunout",
    "Filament runout": "filamentRunout",
    "Filamento": "stringing",
    "Filamento esaurito": "filamentRunout",
    "Fim do filamento": "filamentRunout",
    "Fios": "stringing",
    "Geen statusupdate ontvangen": "noStatusUpdate",
    "Güç kesintisi": "powerFailure",
    "Haftungsfehler": "adhesionFailure",
    "Hechtingsprobleem": "adhesionFailure",
    "Hilos": "stringing",
    "Katman kayması": "layerShift",
    "Kein Statusupdate empfangen": "noStatusUpdate",
    "Kromtrekken": "warping",
    "Kullanıcı iptal etti": "userCancelled",
    "Laagverschuiving": "layerShift",
    "Layer shift": "layerShift",
    "Mancanza corrente": "powerFailure",
    "Nenhuma atualização de status recebida": "noStatusUpdate",
    "Nessun aggiornamento di stato ricevuto": "noStatusUpdate",
    "No se recibió actualización de estado": "noStatusUpdate",
    "No status update received": "noStatusUpdate",
    "Onderextrusie": "underExtrusion",
    "Other": "other",
    "Otro": "other",
    "Outro": "other",
    "Overig": "other",
    "Power failure": "powerFailure",
    "Schichtversatz": "layerShift",
    "Sonstiges": "other",
    "Sotto-estrusione": "underExtrusion",
    "Sous-extrusion": "underExtrusion",
    "Spagetti / Ayrılmış": "spaghettiDetached",
    "Spaghetti / Abgelöst": "spaghettiDetached",
    "Spaghetti / Destacado": "spaghettiDetached",
    "Spaghetti / Detached": "spaghettiDetached",
    "Spaghetti / Détaché": "spaghettiDetached",
    "Spaghetti / losgeraakt": "spaghettiDetached",
    "Spaghetti / staccato": "spaghettiDetached",
    "Spostamento layer": "layerShift",
    "Stale - print likely cancelled or failed without status update": "noStatusUpdate",
    "Stale - reconciled after reconnect, end time unknown": "noStatusUpdate",
    "Stringing": "stringing",
    "Stringing (Cheveux d'ange)": "stringing",
    "Stromausfall": "powerFailure",
    "Stroomuitval": "powerFailure",
    "Subextrusión": "underExtrusion",
    "Subextrusão": "underExtrusion",
    "Tıkalı nozul": "cloggedNozzle",
    "Ugello intasato": "cloggedNozzle",
    "Under-extrusion": "underExtrusion",
    "Unterextrusion": "underExtrusion",
    "User cancelled": "userCancelled",
    "Verformung": "warping",
    "Verstopfte Düse": "cloggedNozzle",
    "Verstopte nozzle": "cloggedNozzle",
    "Vom Benutzer abgebrochen": "userCancelled",
    "Warping": "warping",
    "Warping (Déformation)": "warping",
    "Yapışma başarısız": "adhesionFailure",
    "İplik oluşumu": "stringing",
    "Биття філаменту": "filamentRunout",
    "Викривлення": "warping",
    "Другое": "other",
    "Закончился филамент": "filamentRunout",
    "Засмічене сопло": "cloggedNozzle",
    "Засор сопла": "cloggedNozzle",
    "Збій живлення": "powerFailure",
    "Зсув шару": "layerShift",
    "Користувач скасовано": "userCancelled",
    "Коробление": "warping",
    "Нанизування": "stringing",
    "Недоэкструзия": "underExtrusion",
    "Обновление статуса не получено": "noStatusUpdate",
    "Оновлення статусу не отримано": "noStatusUpdate",
    "Отменено пользователем": "userCancelled",
    "Плохая адгезия к столу": "adhesionFailure",
    "Порушення адгезії": "adhesionFailure",
    "Підвидавлювання": "underExtrusion",
    "Сбой питания": "powerFailure",
    "Сдвиг слоёв": "layerShift",
    "Спагетти / отрыв детали": "spaghettiDetached",
    "Спагетті / Відр": "spaghettiDetached",
    "Стрингинг": "stringing",
    "інше": "other",
    "その他": "other",
    "ステータス更新を受信できませんでした": "noStatusUpdate",
    "スパゲッティ / 剥離": "spaghettiDetached",
    "ノズル詰まり": "cloggedNozzle",
    "フィラメント切れ": "filamentRunout",
    "ユーザーによるキャンセル": "userCancelled",
    "レイヤーシフト": "layerShift",
    "使用者取消": "userCancelled",
    "其他": "other",
    "反り": "warping",
    "喷嘴堵塞": "cloggedNozzle",
    "噴嘴堵塞": "cloggedNozzle",
    "定着不良": "adhesionFailure",
    "层偏移": "layerShift",
    "層偏移": "layerShift",
    "押出不足": "underExtrusion",
    "拉丝": "stringing",
    "拉丝 / 脱落": "spaghettiDetached",
    "拉絲": "stringing",
    "拉絲 / 脫落": "spaghettiDetached",
    "挤出不足": "underExtrusion",
    "擠出不足": "underExtrusion",
    "断电": "powerFailure",
    "斷電": "powerFailure",
    "未收到状态更新": "noStatusUpdate",
    "未收到狀態更新": "noStatusUpdate",
    "用户取消": "userCancelled",
    "糸引き": "stringing",
    "翘曲": "warping",
    "翹曲": "warping",
    "耗材用完": "filamentRunout",
    "附着力失败": "adhesionFailure",
    "附著力失敗": "adhesionFailure",
    "電源障害": "powerFailure",
    "기타": "other",
    "노즐 막힘": "cloggedNozzle",
    "레이어 시프트": "layerShift",
    "사용자 취소": "userCancelled",
    "상태 업데이트를 받지 못함": "noStatusUpdate",
    "스트링": "stringing",
    "스파게티 / 분리": "spaghettiDetached",
    "압출 부족": "underExtrusion",
    "전원 실패": "powerFailure",
    "접착 실패": "adhesionFailure",
    "필라멘트 소진": "filamentRunout",
    "휨": "warping",
}


async def _table_has_column(conn, table: str, column: str) -> bool:
    """Whether ``table`` has ``column``, on either dialect.

    ``table`` is interpolated into the SQLite PRAGMA (it cannot be bound), so
    callers pass literals only.
    """
    from sqlalchemy import text

    if is_sqlite():
        result = await conn.execute(text(f"PRAGMA table_info({table})"))
        return any(row[1] == column for row in result)
    result = await conn.execute(
        text("SELECT 1 FROM information_schema.columns WHERE table_name = :table AND column_name = :col"),
        {"table": table, "col": column},
    )
    return result.first() is not None


async def _sqlite_table_exists(conn, name: str) -> bool:
    from sqlalchemy import text

    result = await conn.execute(text("SELECT 1 FROM sqlite_master WHERE name = :name"), {"name": name})
    return result.first() is not None


async def _migrate_failure_reason_vocabulary(conn):
    """Fold historical failure-reason labels onto the canonical keys (#2974).

    ``print_archives.failure_reason`` and ``print_log_entries.failure_reason``
    accumulated three spellings of the same cause -- see
    ``_LEGACY_FAILURE_REASON_LABELS`` for who wrote what. The PATCH route in
    ``api/routes/print_log.py`` has enforced the key vocabulary for a while and
    ``derive_failure_reason`` now produces it too, so this is the one-time pass
    that brings existing rows in line.

    Deliberately NOT gated behind a settings flag, unlike the #2614 backfill.
    The statement is self-terminating -- it only matches values in the map, and
    a key is never a label, so a second run updates nothing -- which makes the
    flag pure overhead. It would also be actively wrong: a user who restores an
    older database, or upgrades through this version twice, would carry the flag
    with none of the conversion, and their legacy rows would never be touched
    again. Cheap and repeatable beats one-shot here.
    """
    from collections import defaultdict

    from sqlalchemy import bindparam, text

    # Invert the map before issuing anything: 168 labels collapse onto 12 keys,
    # so one UPDATE per key with an IN list is 24 statements rather than 336
    # single-value ones on every boot. Identity rows (an en.ts label that is
    # spelled the same as its own key) are dropped -- they would match and
    # rewrite themselves to the value they already hold.
    by_key: dict[str, list[str]] = defaultdict(list)
    for label, key in _LEGACY_FAILURE_REASON_LABELS.items():
        if label != key:
            by_key[key].append(label)

    all_labels = [label for labels in by_key.values() for label in labels]

    total = 0
    async with conn.begin_nested():
        # nosec B608  # the only interpolated fragment is `table`, which the loop
        # below draws from a literal tuple; no caller value reaches the string.
        # Both the key and the label list are bound parameters. A table name
        # cannot be expressed as one, which is why it is interpolated at all.
        for table in ("print_archives", "print_log_entries"):
            # A database older than #1378 has no print_log_entries.failure_reason
            # yet (a later ALTER in run_migrations adds it). Such a table cannot
            # hold a legacy label, and querying it crashed startup with "no such
            # column: failure_reason".
            if not await _table_has_column(conn, table, "failure_reason"):
                continue
            has_work = (
                await conn.execute(
                    text(
                        f"SELECT 1 FROM {table} WHERE failure_reason IN :labels LIMIT 1"  # noqa: S608  # nosec B608
                    ).bindparams(bindparam("labels", expanding=True)),
                    {"labels": all_labels},
                )
            ).first() is not None
            if not has_work:
                continue
            if table == "print_archives" and is_sqlite() and await _sqlite_table_exists(conn, "archive_fts"):
                # Same trap as the plate_id backfill further down: archives
                # created before the external-content FTS index existed were
                # never indexed, and the AFTER UPDATE trigger's FTS 'delete' on
                # such a row fails with "database disk image is malformed".
                # Rebuild first so every row is present. Only when there is
                # work, since a rebuild re-reads every archive.
                await conn.execute(text("INSERT INTO archive_fts(archive_fts) VALUES('rebuild')"))
            for key, labels in by_key.items():
                result = await conn.execute(
                    text(
                        f"UPDATE {table} SET failure_reason = :key "  # noqa: S608  # nosec B608
                        "WHERE failure_reason IN :labels"
                    ).bindparams(bindparam("key"), bindparam("labels", expanding=True)),
                    {"key": key, "labels": labels},
                )
                total += result.rowcount or 0

    if total:
        logger.info("[#2974] converted %d failure_reason value(s) to the canonical vocabulary", total)


async def _migrate_project_priority_status(conn) -> None:
    """Give projects stored with an unknown priority or status a valid one.

    Older builds stored what they were given: a file import without a priority
    wrote ``0`` (SQLite), create accepted any priority and both imports any
    status. The project editor sends both back on every save and refuses such
    values, so the project could no longer be edited at all. An unknown
    priority becomes ``normal``, an unknown status ``active`` -- the same
    fallbacks the imports use now.

    Not gated behind a flag, like the failure_reason vocabulary: it only matches
    values nothing accepts, so a second run changes nothing, and a restored
    older database is repaired on its next start.
    """
    from sqlalchemy import bindparam, text

    from backend.app.models.project import PROJECT_PRIORITIES, PROJECT_STATUSES

    repaired: dict[str, int] = {}
    async with conn.begin_nested():
        # nosec B608  # `column` and `fallback` come from the literal tuple below;
        # the accepted values are bound parameters.
        for column, accepted, fallback in (
            ("priority", PROJECT_PRIORITIES, "normal"),
            ("status", PROJECT_STATUSES, "active"),
        ):
            result = await conn.execute(
                text(
                    f"UPDATE projects SET {column} = :fallback "  # noqa: S608  # nosec B608
                    f"WHERE {column} IS NULL OR {column} NOT IN :accepted"
                ).bindparams(bindparam("fallback"), bindparam("accepted", expanding=True)),
                {"fallback": fallback, "accepted": list(accepted)},
            )
            repaired[column] = result.rowcount or 0

    if any(repaired.values()):
        logger.info(
            "Repaired projects: %d unknown priority -> normal, %d unknown status -> active",
            repaired["priority"],
            repaired["status"],
        )


def _pg_ddl_if_not_exists(conn, cursor, statement, parameters, context, executemany):
    """before_cursor_execute hook: the _pg_if_not_exists rewrite for every statement.

    About 40 older migrations run their DDL through conn.execute() in a
    try/except of their own rather than through _safe_execute, so rewriting there
    alone would leave their server-side errors in the log.
    """
    return _pg_if_not_exists(statement), parameters


async def _widen_postgres_columns(conn) -> None:
    """Widen columns PostgreSQL enforces and SQLite never did (PostgreSQL only).

    A run copies its archive's colour list, so both columns must take the
    same length: at 50 a print with seven colours lost its Print Log run on
    PostgreSQL, and with it its project totals (#3972).
    """
    await _safe_execute(conn, "ALTER TABLE api_keys ALTER COLUMN key_hash TYPE VARCHAR(255)")
    await _safe_execute(conn, "ALTER TABLE api_keys ALTER COLUMN key_prefix TYPE VARCHAR(20)")
    await _safe_execute(conn, "ALTER TABLE print_archives ALTER COLUMN filament_color TYPE VARCHAR(200)")
    await _safe_execute(conn, "ALTER TABLE print_log_entries ALTER COLUMN filament_color TYPE VARCHAR(200)")


async def run_migrations(conn):
    """Run _run_migrations; on PostgreSQL, with the IF NOT EXISTS rewrite in place.

    The hook lives only on this connection and only for the migration run, so no
    statement issued at runtime is ever rewritten.
    """
    if not _is_pg_conn(conn):
        await _run_migrations(conn)
        return
    sync_conn = conn.sync_connection
    event.listen(sync_conn, "before_cursor_execute", _pg_ddl_if_not_exists, retval=True)
    try:
        await _run_migrations(conn)
    finally:
        event.remove(sync_conn, "before_cursor_execute", _pg_ddl_if_not_exists)


async def _run_migrations(conn):
    """Run all schema migrations and data backfills on startup.

    Includes ALTER TABLE (add columns, rename columns, add constraints),
    CREATE INDEX, CREATE TRIGGER, data UPDATE backfills, and table recreations
    for complex SQLite schema changes that ALTER TABLE cannot handle.

    DDL statements are wrapped in _safe_execute for idempotency.
    DML backfills (UPDATE/DELETE) are executed directly via conn.execute()
    inside begin_nested() so any failure is always fatal and never silently
    swallowed.
    """
    from sqlalchemy import text

    # Existing PostgreSQL databases predate the finance ORM tables. These must
    # exist before any ALTER TABLE / CREATE INDEX statements below reference
    # them. Fresh installs remain idempotent because create_all() runs first.
    await _migrate_create_finance_tables(conn)

    # Data migration: one vocabulary for failure_reason (#2974). Runs early so
    # the Failure Analysis widget and the archive editor never observe a
    # half-converted column.
    await _migrate_failure_reason_vocabulary(conn)

    # Migration: Add parent_run_id column to pipeline_runs (#1425 PR C).
    # Links a retry-failed run back to its parent so the dashboard can show
    # "Retry of run #N" inline. Idempotent on both SQLite and Postgres.
    await _safe_execute(
        conn,
        "ALTER TABLE pipeline_runs ADD COLUMN parent_run_id INTEGER REFERENCES pipeline_runs(id) ON DELETE SET NULL",
    )

    # Migration: Add source_archive_id column to pipeline_runs (#1425 PR B follow-up).
    # Allows a pipeline run to source from an archive's source 3MF in addition
    # to a library file. Idempotent — _safe_execute swallows an already-applied
    # statement on both SQLite and Postgres.
    await _safe_execute(
        conn,
        "ALTER TABLE pipeline_runs ADD COLUMN source_archive_id INTEGER REFERENCES print_archives(id) ON DELETE SET NULL",
    )

    # Migration: Add is_favorite column to print_archives
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN is_favorite BOOLEAN DEFAULT 0")

    # Migration: Add OIDC group sync columns (#3107). group_claim defaults to
    # 'groups'; group_mapping defaults to '{}' (empty JSON object = sync off,
    # the pre-#3107 behaviour). NOT NULL DEFAULT explicitly so an upgraded
    # database matches what create_all builds on a fresh install (the model
    # columns are non-nullable with server defaults) — a bare DEFAULT would
    # leave the column nullable on the ALTER path and the two installs would
    # disagree on the schema. Existing rows backfill the default on both
    # SQLite and PostgreSQL.
    await _safe_execute(conn, "ALTER TABLE oidc_providers ADD COLUMN group_claim VARCHAR(64) NOT NULL DEFAULT 'groups'")
    await _safe_execute(conn, "ALTER TABLE oidc_providers ADD COLUMN group_mapping JSON NOT NULL DEFAULT '{}'")

    # Migration: Add wallet_charge_skipped column to print_archives so deleted print charges stay deleted
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN wallet_charge_skipped BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN wallet_charge_skipped BOOLEAN DEFAULT FALSE")

    # Migration: Add content_hash column to print_archives for duplicate detection
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN content_hash VARCHAR(64)")

    # Migration: Add auto_off_executed column to smart_plugs
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN auto_off_executed BOOLEAN DEFAULT 0")

    # Migration: Add on_print_stopped column to notification_providers
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_print_stopped BOOLEAN DEFAULT 1")

    # Migration: Add source_3mf_path column to print_archives
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN source_3mf_path VARCHAR(500)")

    # Migration: Add f3d_path column to print_archives for Fusion 360 design files
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN f3d_path VARCHAR(500)")

    # Migration: Add plate_id column to print_archives (#2603). The selected plate
    # of a multi-plate 3MF is copied from the queue item at dispatch so Print
    # History can show the actual plate instead of falling back to Plate 1.
    # Nullable, no default — identical DDL on SQLite and Postgres. Backfilled from
    # linked queue rows below.
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN plate_id INTEGER")

    # Migration: Add on_maintenance_due column to notification_providers
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_maintenance_due BOOLEAN DEFAULT 0")

    # Migration: Add location column to printers for grouping
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN location VARCHAR(100)")

    # Migration: Add interval_type column to maintenance_types
    await _safe_execute(conn, "ALTER TABLE maintenance_types ADD COLUMN interval_type VARCHAR(20) DEFAULT 'hours'")

    # Migration: Add is_deleted column to maintenance_types for soft-deletes
    await _safe_execute(conn, "ALTER TABLE maintenance_types ADD COLUMN is_deleted BOOLEAN DEFAULT 0")

    # Migration: Add cost_center columns expected by current finance model
    await _safe_execute(conn, "ALTER TABLE cost_centers ADD COLUMN code VARCHAR(32)")
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE cost_centers ADD COLUMN is_private BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(conn, "ALTER TABLE cost_centers ADD COLUMN is_private BOOLEAN DEFAULT FALSE")
    await _safe_execute(
        conn,
        "ALTER TABLE cost_centers ADD COLUMN owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL",
    )
    await _safe_execute(conn, "ALTER TABLE cost_centers ADD COLUMN total_budget NUMERIC(14,2)")
    await _safe_execute(conn, "ALTER TABLE cost_centers ADD COLUMN monthly_budget NUMERIC(14,2)")
    timestamp_type = "DATETIME" if is_sqlite() else "TIMESTAMP"
    await _safe_execute(conn, f"ALTER TABLE cost_centers ADD COLUMN created_at {timestamp_type}")
    await _safe_execute(conn, f"ALTER TABLE cost_centers ADD COLUMN updated_at {timestamp_type}")

    # Backfill empty cost center codes on upgraded databases.
    if is_sqlite():
        await _safe_execute(
            conn,
            "UPDATE cost_centers SET code = lower(hex(randomblob(6))) WHERE code IS NULL OR trim(code) = ''",
        )
    else:
        await _safe_execute(
            conn,
            "UPDATE cost_centers SET code = substr(md5(random()::text || clock_timestamp()::text), 1, 12) "
            "WHERE code IS NULL OR btrim(code) = ''",
        )

    # Migration: Add custom_interval_type column to printer_maintenance
    await _safe_execute(conn, "ALTER TABLE printer_maintenance ADD COLUMN custom_interval_type VARCHAR(20)")

    # Migration: Add power alert columns to smart_plugs
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN power_alert_enabled BOOLEAN DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN power_alert_high REAL")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN power_alert_low REAL")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN power_alert_last_triggered DATETIME")

    # Migration: Add schedule columns to smart_plugs
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN schedule_enabled BOOLEAN DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN schedule_on_time VARCHAR(5)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN schedule_off_time VARCHAR(5)")

    # Migration: Add daily digest columns to notification_providers
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN daily_digest_enabled BOOLEAN DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN daily_digest_time VARCHAR(5)")

    # Migration: Add print_run_id to wallet_transactions so repeated prints of the same archive
    # can be billed independently without mutating archive history.
    await _safe_execute(conn, "ALTER TABLE wallet_transactions ADD COLUMN print_run_id VARCHAR(100)")

    # CREATE TABLE IF NOT EXISTS is a no-op for an older, incomplete table.
    # Delay indexes until every legacy column they reference has been added.
    await _migrate_finance_money_to_numeric(conn)
    await _migrate_create_finance_indexes(conn)

    # Runs after the CREATE TABLE above, which used to re-add the column on an
    # install whose finance tables predate the ORM (#3123).
    await _migrate_drop_wallet_currency(conn)

    # Migration: Add missing-spool-assignment print-start notification toggle
    try:
        async with conn.begin_nested():
            await conn.execute(
                text(
                    "ALTER TABLE notification_providers ADD COLUMN on_print_missing_spool_assignment BOOLEAN DEFAULT 0"
                )
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add project_id column to print_archives
    try:
        async with conn.begin_nested():
            await conn.execute(
                text(
                    "ALTER TABLE print_archives ADD COLUMN project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL"
                )
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add project_id column to print_queue
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("ALTER TABLE print_queue ADD COLUMN project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL")
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Enforce uniqueness on user_oidc_links for existing rows.
    # create_all() is idempotent and does not add constraints to existing tables,
    # so we create covering unique indexes explicitly here.
    await _safe_execute(
        conn,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_oidc_link_provider_sub"
        " ON user_oidc_links (provider_id, provider_user_id)",
    )
    await _safe_execute(
        conn,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_oidc_link_user_provider ON user_oidc_links (user_id, provider_id)",
    )

    # Migration: Add unique indexes to prevent duplicate print-charge transactions
    await _safe_execute(
        conn,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_wallet_transactions_print_run ON wallet_transactions (transaction_type, print_run_id)",
    )
    await _safe_execute(
        conn,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_wallet_transactions_archive ON wallet_transactions (transaction_type, print_archive_id)",
    )

    # Migration: Create FTS5 virtual table for archive full-text search (SQLite only)
    # PostgreSQL uses tsvector + GIN index instead (set up in archives.py search route)
    if is_sqlite():
        try:
            await conn.execute(
                text("""
                CREATE VIRTUAL TABLE IF NOT EXISTS archive_fts USING fts5(
                    print_name,
                    filename,
                    tags,
                    notes,
                    designer,
                    filament_type,
                    content='print_archives',
                    content_rowid='id'
                )
            """)
            )
        except (OperationalError, ProgrammingError):
            pass  # Already applied

        # Migration: Create triggers to keep FTS index in sync
        try:
            await conn.execute(
                text("""
                CREATE TRIGGER IF NOT EXISTS archive_fts_insert AFTER INSERT ON print_archives BEGIN
                    INSERT INTO archive_fts(rowid, print_name, filename, tags, notes, designer, filament_type)
                    VALUES (new.id, new.print_name, new.filename, new.tags, new.notes, new.designer, new.filament_type);
                END
            """)
            )
        except (OperationalError, ProgrammingError):
            pass  # Already applied

        try:
            await conn.execute(
                text("""
                CREATE TRIGGER IF NOT EXISTS archive_fts_delete AFTER DELETE ON print_archives BEGIN
                    INSERT INTO archive_fts(archive_fts, rowid, print_name, filename, tags, notes, designer, filament_type)
                    VALUES ('delete', old.id, old.print_name, old.filename, old.tags, old.notes, old.designer, old.filament_type);
                END
            """)
            )
        except (OperationalError, ProgrammingError):
            pass  # Already applied

        try:
            await conn.execute(
                text("""
                CREATE TRIGGER IF NOT EXISTS archive_fts_update AFTER UPDATE ON print_archives BEGIN
                    INSERT INTO archive_fts(archive_fts, rowid, print_name, filename, tags, notes, designer, filament_type)
                    VALUES ('delete', old.id, old.print_name, old.filename, old.tags, old.notes, old.designer, old.filament_type);
                    INSERT INTO archive_fts(rowid, print_name, filename, tags, notes, designer, filament_type)
                    VALUES (new.id, new.print_name, new.filename, new.tags, new.notes, new.designer, new.filament_type);
                END
            """)
            )
        except (OperationalError, ProgrammingError):
            pass  # Already applied

        # One-shot: index the archives that existed before archive_fts did. Its
        # creation above runs no rebuild, so on such installs those rows were
        # never indexed, and the AFTER UPDATE trigger's FTS 'delete' on one of
        # them fails with "database disk image is malformed" -- any UPDATE of an
        # old archive, including the start-up cleanup in
        # _migrate_add_missing_set_null_fks, which would then fail every start.
        # The two backfills below rebuilt only when they had work of their own.
        fts_flag = "_archive_fts_rebuilt_once"
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": fts_flag})
        ).scalar_one_or_none()
        if already is None:
            await conn.execute(text("INSERT INTO archive_fts(archive_fts) VALUES('rebuild')"))
            await conn.execute(
                text('INSERT INTO settings ("key", value) VALUES (:k, :v)'), {"k": fts_flag, "v": "true"}
            )

    # Migration: Add auto_off_pending columns to smart_plugs (for restart recovery)
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN auto_off_pending BOOLEAN DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN auto_off_pending_since DATETIME")

    # Migration: Add auto_off_persistent column to smart_plugs (keep auto-off enabled between prints)
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN auto_off_persistent BOOLEAN DEFAULT 0")

    # Migration: Add AMS alarm notification columns to notification_providers
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_ams_humidity_high BOOLEAN DEFAULT 0")
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("ALTER TABLE notification_providers ADD COLUMN on_ams_temperature_high BOOLEAN DEFAULT 0")
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add AMS-HT alarm notification columns to notification_providers
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("ALTER TABLE notification_providers ADD COLUMN on_ams_ht_humidity_high BOOLEAN DEFAULT 0")
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("ALTER TABLE notification_providers ADD COLUMN on_ams_ht_temperature_high BOOLEAN DEFAULT 0")
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add plate not empty notification column to notification_providers
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_plate_not_empty BOOLEAN DEFAULT 1")

    # Migration: Add notes column to projects (Phase 2)
    await _safe_execute(conn, "ALTER TABLE projects ADD COLUMN notes TEXT")

    # Migration: Add attachments column to projects (Phase 3)
    await _safe_execute(conn, "ALTER TABLE projects ADD COLUMN attachments JSON")

    # Migration: Add tags column to projects (Phase 4)
    await _safe_execute(conn, "ALTER TABLE projects ADD COLUMN tags TEXT")

    # Migration: Add due_date column to projects (Phase 5)
    await _safe_execute(conn, "ALTER TABLE projects ADD COLUMN due_date DATETIME")

    # Migration: Add priority column to projects (Phase 5)
    await _safe_execute(conn, "ALTER TABLE projects ADD COLUMN priority VARCHAR(20) DEFAULT 'normal'")

    # Migration: Add budget column to projects (Phase 6)
    await _safe_execute(conn, "ALTER TABLE projects ADD COLUMN budget REAL")

    # Migration: Add is_template column to projects (Phase 8)
    await _safe_execute(conn, "ALTER TABLE projects ADD COLUMN is_template BOOLEAN DEFAULT 0")

    # Migration: Add template_source_id column to projects (Phase 8)
    await _safe_execute(conn, "ALTER TABLE projects ADD COLUMN template_source_id INTEGER")

    # Migration: Add parent_id column to projects (Phase 10)
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("ALTER TABLE projects ADD COLUMN parent_id INTEGER REFERENCES projects(id) ON DELETE SET NULL")
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Data migration: unknown project priority/status -> the editor's fallbacks.
    # After the priority column exists (above).
    await _migrate_project_priority_status(conn)

    # Migration: Rename quantity_printed to quantity_acquired in project_bom_items
    await _safe_execute(conn, "ALTER TABLE project_bom_items RENAME COLUMN quantity_printed TO quantity_acquired")

    # Migration: Add unit_price column to project_bom_items
    await _safe_execute(conn, "ALTER TABLE project_bom_items ADD COLUMN unit_price REAL")

    # Migration: Add sourcing_url column to project_bom_items
    await _safe_execute(conn, "ALTER TABLE project_bom_items ADD COLUMN sourcing_url VARCHAR(512)")

    # Migration: Rename notes to remarks in project_bom_items
    await _safe_execute(conn, "ALTER TABLE project_bom_items RENAME COLUMN notes TO remarks")

    # Migration: Add show_in_switchbar column to smart_plugs
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN show_in_switchbar BOOLEAN DEFAULT 0")

    # Migration: Add runtime tracking columns to printers
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN runtime_seconds INTEGER DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN last_runtime_update DATETIME")

    # Migration: Add quantity column to print_archives for tracking item count
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN quantity INTEGER DEFAULT 1")

    # Migration: Add manual_start column to print_queue for staged prints
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN manual_start BOOLEAN DEFAULT 0")

    # Migration: Add cost_center_id column to print_queue for billing metadata
    try:
        async with conn.begin_nested():
            await conn.execute(
                text(
                    "ALTER TABLE print_queue ADD COLUMN cost_center_id INTEGER REFERENCES cost_centers(id) ON DELETE SET NULL"
                )
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add cost_center_id column to print_archives for billing metadata
    await _migrate_add_print_archive_cost_center(conn)

    # Migration: Add wiki_url column to maintenance_types for documentation links
    await _safe_execute(conn, "ALTER TABLE maintenance_types ADD COLUMN wiki_url VARCHAR(500)")

    # Migration: Add tailscale_disabled column to virtual_printers. Opt-in: default TRUE so
    # the auto-detect + fallback noise only runs for users who explicitly enable it.
    # Postgres rejects `DEFAULT 1` for BOOLEAN (#1070 round-2 review).
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE virtual_printers ADD COLUMN tailscale_disabled BOOLEAN DEFAULT 1")
    else:
        await _safe_execute(conn, "ALTER TABLE virtual_printers ADD COLUMN tailscale_disabled BOOLEAN DEFAULT true")

    # Migration: Add ams_mapping column to print_queue for storing filament slot assignments
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN ams_mapping TEXT")

    # Migration: filament_short flag on print_queue (#1496). Set by the
    # dispatch scheduler when the assigned spool can't satisfy the print's
    # per-slot weight; surfaced as a "filament short" badge on the queue row.
    # Postgres rejects `DEFAULT 0` for BOOLEAN — branch on dialect.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN filament_short BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN filament_short BOOLEAN DEFAULT false")

    # Migration: skip_filament_check flag on print_queue (#1698-followup).
    # Persists the user's "Print Anyway" acknowledgement so the scheduler
    # doesn't re-flag the item every tick after they've confirmed dispatch
    # despite the deficit warning. Set from the start route's skip_filament_check
    # query param and from PrintModal at queue-creation time. Postgres / SQLite
    # boolean default branch matches filament_short above.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN skip_filament_check BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN skip_filament_check BOOLEAN DEFAULT false")

    # Migration: cleanup flag for transient printer-card uploads routed through
    # the scheduler. The archive copy is durable; the library row/file can be
    # deleted after dispatch.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN cleanup_library_after_dispatch BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(
            conn, "ALTER TABLE print_queue ADD COLUMN cleanup_library_after_dispatch BOOLEAN DEFAULT false"
        )

    # Migration: Add queue_force_color_match column to virtual_printers (#1188).
    # Opt-in flag: when true, VP queue-mode uploads pin the per-slot type+color
    # from the 3MF onto the queue item's filament_overrides so the scheduler
    # refuses to dispatch onto a printer with the wrong filament loaded.
    # Default false to preserve current behaviour for upgraders.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE virtual_printers ADD COLUMN queue_force_color_match BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(
            conn, "ALTER TABLE virtual_printers ADD COLUMN queue_force_color_match BOOLEAN DEFAULT FALSE"
        )

    # Migration: Add save_ams_mapping column to virtual_printers. Opt-in flag:
    # when true, VP queue-mode uploads persist the slicer's own AMS-slot pick
    # onto the archive (`extra_data.slicer_ams_mapping`) for reuse on reprint.
    # Default false to preserve current behaviour for upgraders.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE virtual_printers ADD COLUMN save_ams_mapping BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(conn, "ALTER TABLE virtual_printers ADD COLUMN save_ams_mapping BOOLEAN DEFAULT FALSE")

    # Per-VP opt-in for auto-print G-code injection (#1516). Default false so
    # existing gcode_snippets users don't silently start injecting on VP/Studio
    # Send jobs after upgrading.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE virtual_printers ADD COLUMN gcode_injection BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(conn, "ALTER TABLE virtual_printers ADD COLUMN gcode_injection BOOLEAN DEFAULT FALSE")

    # Migration: virtual printer uploads go to the File Manager, not the
    # archive. The folder they land in (NULL: the shared "Virtual Printer"
    # folder), queue mode's "remove once it prints", the virtual printer a
    # review-mode upload came in on (its folder on approval), and the slicer's
    # AMS pick a queue item carries until its print creates the archive.
    # SQLite ignores REFERENCES on ADD COLUMN; core/sqlite_fk applies the rules.
    await _safe_execute(
        conn,
        "ALTER TABLE virtual_printers ADD COLUMN library_folder_id INTEGER "
        "REFERENCES library_folders(id) ON DELETE SET NULL",
    )
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE virtual_printers ADD COLUMN queue_remove_after_print BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(
            conn, "ALTER TABLE virtual_printers ADD COLUMN queue_remove_after_print BOOLEAN DEFAULT FALSE"
        )
    await _safe_execute(
        conn,
        "ALTER TABLE pending_uploads ADD COLUMN virtual_printer_id INTEGER "
        "REFERENCES virtual_printers(id) ON DELETE SET NULL",
    )
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN slicer_ams_mapping TEXT")

    # Migration: personal virtual-printer access codes (#1430). The code a
    # slicer signs in with names the user an upload belongs to; the pending
    # upload keeps that user until it is approved.
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN slicer_access_code VARCHAR(8)")
    await _safe_execute(
        conn,
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_slicer_access_code ON users (slicer_access_code)",
    )
    await _safe_execute(
        conn,
        "ALTER TABLE pending_uploads ADD COLUMN uploaded_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL",
    )

    # Migration: nozzle_mapping + nozzles_info on print_queue for H2C rack-swap
    # slicer-pick preservation (#1780). Opaque JSON-string column carrying
    # BambuStudio's per-filament physical nozzle position IDs, forwarded
    # straight from the VP intake to the dispatcher's project_file MQTT
    # command. NULL on every other model. Nullable TEXT — no Postgres / SQLite
    # divergence here. `nozzles_info` shipped in the original #1780 attempt
    # but BambuStudio never actually sends it (verified via wire capture on
    # H2C, see CHANGELOG 0.2.5b1) — the column stays nullable so old rows
    # still load; nothing reads or writes to it anymore.
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN nozzle_mapping TEXT")
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN nozzles_info TEXT")

    # Migration: nozzle_rack_choice (#1784). Which rack position each filament
    # group prints from, as JSON {group_id: 1-based position}. Kept separate
    # from nozzle_mapping above because that one is BambuStudio's own expanded
    # answer and rides to the printer verbatim, while this is the operator's
    # pick and has to survive being re-checked against a rack that may have
    # been re-loaded since. Also on the variants table so a batch clone does
    # not silently lose it. Nullable TEXT, no Postgres / SQLite divergence.
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN nozzle_rack_choice TEXT")
    await _safe_execute(conn, "ALTER TABLE print_queue_variants ADD COLUMN nozzle_rack_choice TEXT")

    # Migration: Add target_parts_count column to projects for tracking total parts needed
    await _safe_execute(conn, "ALTER TABLE projects ADD COLUMN target_parts_count INTEGER")

    # Migration: Add url + cover_image_filename columns to projects (#1155).
    # url: external link rendered next to the project name on the card.
    # cover_image_filename: filename of the project's hero image inside the
    # existing attachments dir; rendered as a thumbnail on the card.
    await _safe_execute(conn, "ALTER TABLE projects ADD COLUMN url VARCHAR(2048)")
    await _safe_execute(conn, "ALTER TABLE projects ADD COLUMN cover_image_filename VARCHAR(255)")

    # Migration: enhanced filament colour handling on color_catalog (#1154).
    # Mirrors the Spool columns added below; widens hex_color to VARCHAR(9)
    # so catalog entries can store an alpha component (#RRGGBBAA). SQLite
    # ignores VARCHAR length, so the widen only matters on PostgreSQL.
    await _safe_execute(conn, "ALTER TABLE color_catalog ADD COLUMN extra_colors VARCHAR(255)")
    await _safe_execute(conn, "ALTER TABLE color_catalog ADD COLUMN effect_type VARCHAR(20)")
    if not is_sqlite():
        await _safe_execute(conn, "ALTER TABLE color_catalog ALTER COLUMN hex_color TYPE VARCHAR(9)")

    # Migration: Make printer_id nullable in print_queue for unassigned queue items
    # SQLite doesn't support ALTER COLUMN, so we need to recreate the table
    # PostgreSQL gets the correct schema from create_all(), so skip this
    if is_sqlite():
        try:
            result = await conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='print_queue'"))
            row = result.fetchone()
            if row and "printer_id INTEGER NOT NULL" in (row[0] or ""):
                cols_result = await conn.execute(text("PRAGMA table_info(print_queue)"))
                col_names = {col[1] for col in cols_result.fetchall()}
                await conn.execute(
                    text("""
                    CREATE TABLE print_queue_new (
                        id INTEGER PRIMARY KEY,
                        printer_id INTEGER REFERENCES printers(id) ON DELETE CASCADE,
                        archive_id INTEGER NOT NULL REFERENCES print_archives(id) ON DELETE CASCADE,
                        cost_center_id INTEGER REFERENCES cost_centers(id) ON DELETE SET NULL,
                        project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
                        position INTEGER DEFAULT 0,
                        scheduled_time DATETIME,
                        manual_start BOOLEAN DEFAULT 0,
                        require_previous_success BOOLEAN DEFAULT 0,
                        auto_off_after BOOLEAN DEFAULT 0,
                        ams_mapping TEXT,
                        status VARCHAR(20) DEFAULT 'pending',
                        started_at DATETIME,
                        completed_at DATETIME,
                        error_message TEXT,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                )
                if "cost_center_id" in col_names:
                    await conn.execute(
                        text("""
                    INSERT INTO print_queue_new
                    SELECT id, printer_id, archive_id, cost_center_id, project_id, position, scheduled_time,
                           manual_start, require_previous_success, auto_off_after, ams_mapping,
                           status, started_at, completed_at, error_message, created_at
                    FROM print_queue
                """)
                    )
                else:
                    await conn.execute(
                        text("""
                    INSERT INTO print_queue_new
                    SELECT id, printer_id, archive_id, NULL, project_id, position, scheduled_time,
                           manual_start, require_previous_success, auto_off_after, ams_mapping,
                           status, started_at, completed_at, error_message, created_at
                    FROM print_queue
                """)
                    )
                await conn.execute(text("DROP TABLE print_queue"))
                await conn.execute(text("ALTER TABLE print_queue_new RENAME TO print_queue"))
        except (OperationalError, ProgrammingError):
            pass  # Already applied

    # Migration: Add plug_type column to smart_plugs for HA integration
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN plug_type VARCHAR(20) DEFAULT 'tasmota'")

    # Migration: Add ha_entity_id column to smart_plugs for HA integration
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN ha_entity_id VARCHAR(100)")

    # Migration: Add project_id column to library_folders for linking folders to projects
    try:
        async with conn.begin_nested():
            await conn.execute(
                text(
                    "ALTER TABLE library_folders ADD COLUMN project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL"
                )
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add archive_id column to library_folders for linking folders to archives
    try:
        async with conn.begin_nested():
            await conn.execute(
                text(
                    "ALTER TABLE library_folders ADD COLUMN archive_id INTEGER REFERENCES print_archives(id) ON DELETE SET NULL"
                )
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Make ip_address nullable for HA plugs (SQLite requires table recreation)
    # PostgreSQL gets the correct schema from create_all(), so skip this
    if is_sqlite():
        try:
            result = await conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='smart_plugs'"))
            row = result.fetchone()
            if row and "ip_address VARCHAR(45) NOT NULL" in (row[0] or ""):
                await conn.execute(
                    text("""
                    CREATE TABLE smart_plugs_new (
                        id INTEGER PRIMARY KEY,
                        name VARCHAR(100) NOT NULL,
                        ip_address VARCHAR(45),
                        plug_type VARCHAR(20) DEFAULT 'tasmota',
                        ha_entity_id VARCHAR(100),
                        printer_id INTEGER UNIQUE REFERENCES printers(id) ON DELETE SET NULL,
                        enabled BOOLEAN NOT NULL DEFAULT 1,
                        auto_on BOOLEAN NOT NULL DEFAULT 1,
                        auto_off BOOLEAN NOT NULL DEFAULT 1,
                        auto_off_persistent BOOLEAN NOT NULL DEFAULT 0,
                        off_delay_mode VARCHAR(20) NOT NULL DEFAULT 'time',
                        off_delay_minutes INTEGER NOT NULL DEFAULT 5,
                        off_temp_threshold INTEGER NOT NULL DEFAULT 70,
                        username VARCHAR(50),
                        password VARCHAR(100),
                        power_alert_enabled BOOLEAN NOT NULL DEFAULT 0,
                        power_alert_high FLOAT,
                        power_alert_low FLOAT,
                        power_alert_last_triggered DATETIME,
                        schedule_enabled BOOLEAN NOT NULL DEFAULT 0,
                        schedule_on_time VARCHAR(5),
                        schedule_off_time VARCHAR(5),
                        show_in_switchbar BOOLEAN DEFAULT 0,
                        last_state VARCHAR(10),
                        last_checked DATETIME,
                        auto_off_executed BOOLEAN NOT NULL DEFAULT 0,
                        auto_off_pending BOOLEAN DEFAULT 0,
                        auto_off_pending_since DATETIME,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                    )
                """)
                )
                await conn.execute(
                    text("""
                    INSERT INTO smart_plugs_new
                    SELECT id, name, ip_address,
                           COALESCE(plug_type, 'tasmota'), ha_entity_id, printer_id,
                           enabled, auto_on, auto_off, COALESCE(auto_off_persistent, 0),
                           off_delay_mode, off_delay_minutes, off_temp_threshold,
                           username, password, power_alert_enabled, power_alert_high, power_alert_low,
                           power_alert_last_triggered, schedule_enabled, schedule_on_time, schedule_off_time,
                           COALESCE(show_in_switchbar, 0), last_state, last_checked, auto_off_executed,
                           COALESCE(auto_off_pending, 0), auto_off_pending_since, created_at, updated_at
                    FROM smart_plugs
                """)
                )
                await conn.execute(text("DROP TABLE smart_plugs"))
                await conn.execute(text("ALTER TABLE smart_plugs_new RENAME TO smart_plugs"))
        except (OperationalError, ProgrammingError):
            pass  # Already applied

    # Migration: Add plate_id column to print_queue for multi-plate 3MF support
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN plate_id INTEGER")

    # Migration: Add print options columns to print_queue
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN bed_levelling BOOLEAN DEFAULT 1")
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN flow_cali BOOLEAN DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN vibration_cali BOOLEAN DEFAULT 1")
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN layer_inspect BOOLEAN DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN timelapse BOOLEAN DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN use_ams BOOLEAN DEFAULT 1")
    # Migration: Add nozzle offset calibration option (dual-nozzle printers, #1682).
    # Postgres rejects `DEFAULT 1` on a BOOLEAN column — use TRUE / 1 per dialect.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN nozzle_offset_cali BOOLEAN DEFAULT 1")
    else:
        await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN nozzle_offset_cali BOOLEAN DEFAULT TRUE")

    # Migration: convert bed_levelling / flow_cali / nozzle_offset_cali from
    # boolean to tri-state strings (off/on/auto). BambuStudio exposes a third
    # "auto" state for these (skip the calibration if it was done recently); our
    # booleans could only send force-on / off. Legacy rows map true->'on',
    # false->'off'; the new default is 'auto'. Idempotent on both dialects:
    # SQLite leans on column affinity (a BOOLEAN-declared column stores text
    # fine) and only rewrites rows still holding 0/1; PostgreSQL alters the
    # column type only while it is still boolean, so re-runs and fresh
    # create_all() schemas (already VARCHAR) are skipped. Column names are
    # hardcoded constants, not user input.
    _tristate_cols = ("bed_levelling", "flow_cali", "nozzle_offset_cali")
    if is_sqlite():
        for _col in _tristate_cols:
            async with conn.begin_nested():
                # B608 is a false positive here: _col is a hardcoded constant
                # from _tristate_cols, never user input, and SQL identifiers
                # can't be bound as parameters. Suppressed inline below.
                await conn.execute(
                    text(f"UPDATE print_queue SET {_col} = 'on' WHERE {_col} IN (1, '1', 'true', 'True')")  # nosec B608
                )
                await conn.execute(
                    text(f"UPDATE print_queue SET {_col} = 'off' WHERE {_col} IN (0, '0', 'false', 'False')")  # nosec B608
                )
    else:
        for _col in _tristate_cols:
            result = await conn.execute(
                text(
                    "SELECT data_type FROM information_schema.columns "
                    "WHERE table_name = 'print_queue' AND column_name = :col"
                ),
                {"col": _col},
            )
            row = result.fetchone()
            if row and row[0] == "boolean":
                await _safe_execute(conn, f"ALTER TABLE print_queue ALTER COLUMN {_col} DROP DEFAULT")
                await _safe_execute(
                    conn,
                    f"ALTER TABLE print_queue ALTER COLUMN {_col} TYPE VARCHAR(8) "
                    f"USING (CASE WHEN {_col} THEN 'on' ELSE 'off' END)",
                )
                await _safe_execute(conn, f"ALTER TABLE print_queue ALTER COLUMN {_col} SET DEFAULT 'auto'")

    # Migration: normalise the workflow-default settings rows that back these
    # options from legacy "true"/"false" to the tri-state vocabulary so the API
    # returns real values (the AppSettings validator also coerces on read, but
    # rewriting keeps the stored data honest). Only these three became tri-state.
    for _skey in ("default_bed_levelling", "default_flow_cali", "default_nozzle_offset_cali"):
        async with conn.begin_nested():
            await conn.execute(
                text("UPDATE settings SET value = 'on' WHERE key = :k AND lower(value) IN ('true', '1')"),
                {"k": _skey},
            )
            await conn.execute(
                text("UPDATE settings SET value = 'off' WHERE key = :k AND lower(value) IN ('false', '0')"),
                {"k": _skey},
            )

    # Migration: Per-item preheat / heat-soak override (#1468). preheat_override
    # is one of {inherit, on, off} — 'inherit' falls back to the global
    # preheat_enabled setting; 'on' / 'off' force the decision. The chamber
    # target column overrides the filament-map derivation when not null.
    # Existing rows default to 'inherit' + NULL so behaviour is unchanged for
    # in-flight queues.
    await _safe_execute(
        conn,
        "ALTER TABLE print_queue ADD COLUMN preheat_override VARCHAR(10) DEFAULT 'inherit'",
    )
    await _safe_execute(
        conn,
        "ALTER TABLE print_queue ADD COLUMN preheat_chamber_target_override INTEGER",
    )

    # Migration: Add library_file_id column to print_queue and make archive_id nullable
    # This allows queue items to reference library files directly (archive created at print start)
    try:
        async with conn.begin_nested():
            await conn.execute(
                text(
                    "ALTER TABLE print_queue ADD COLUMN library_file_id INTEGER REFERENCES library_files(id) ON DELETE CASCADE"
                )
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Check if archive_id needs to be made nullable (requires table recreation in SQLite)
    # PostgreSQL gets the correct schema from create_all(), so skip this
    if is_sqlite():
        try:
            result = await conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='print_queue'"))
            row = result.fetchone()
            if row and "archive_id INTEGER NOT NULL" in (row[0] or ""):
                cols_result = await conn.execute(text("PRAGMA table_info(print_queue)"))
                col_names = {col[1] for col in cols_result.fetchall()}
                await conn.execute(
                    text("""
                    CREATE TABLE print_queue_new2 (
                        id INTEGER PRIMARY KEY,
                        printer_id INTEGER REFERENCES printers(id) ON DELETE CASCADE,
                        archive_id INTEGER REFERENCES print_archives(id) ON DELETE CASCADE,
                        library_file_id INTEGER REFERENCES library_files(id) ON DELETE CASCADE,
                        cost_center_id INTEGER REFERENCES cost_centers(id) ON DELETE SET NULL,
                        project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
                        position INTEGER DEFAULT 0,
                        scheduled_time DATETIME,
                        manual_start BOOLEAN DEFAULT 0,
                        require_previous_success BOOLEAN DEFAULT 0,
                        auto_off_after BOOLEAN DEFAULT 0,
                        ams_mapping TEXT,
                        plate_id INTEGER,
                        bed_levelling BOOLEAN DEFAULT 1,
                        flow_cali BOOLEAN DEFAULT 0,
                        vibration_cali BOOLEAN DEFAULT 1,
                        layer_inspect BOOLEAN DEFAULT 0,
                        timelapse BOOLEAN DEFAULT 0,
                        use_ams BOOLEAN DEFAULT 1,
                        status VARCHAR(20) DEFAULT 'pending',
                        started_at DATETIME,
                        completed_at DATETIME,
                        error_message TEXT,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                )
                if "cost_center_id" in col_names:
                    await conn.execute(
                        text("""
                    INSERT INTO print_queue_new2
                    SELECT id, printer_id, archive_id, NULL, cost_center_id, project_id, position, scheduled_time,
                           manual_start, require_previous_success, auto_off_after, ams_mapping, plate_id,
                           COALESCE(bed_levelling, 1), COALESCE(flow_cali, 0), COALESCE(vibration_cali, 1),
                           COALESCE(layer_inspect, 0), COALESCE(timelapse, 0), COALESCE(use_ams, 1),
                           status, started_at, completed_at, error_message, created_at
                    FROM print_queue
                """)
                    )
                else:
                    await conn.execute(
                        text("""
                    INSERT INTO print_queue_new2
                    SELECT id, printer_id, archive_id, NULL, NULL, project_id, position, scheduled_time,
                           manual_start, require_previous_success, auto_off_after, ams_mapping, plate_id,
                           COALESCE(bed_levelling, 1), COALESCE(flow_cali, 0), COALESCE(vibration_cali, 1),
                           COALESCE(layer_inspect, 0), COALESCE(timelapse, 0), COALESCE(use_ams, 1),
                           status, started_at, completed_at, error_message, created_at
                    FROM print_queue
                """)
                    )
                await conn.execute(text("DROP TABLE print_queue"))
                await conn.execute(text("ALTER TABLE print_queue_new2 RENAME TO print_queue"))
        except (OperationalError, ProgrammingError):
            pass  # Already applied

    # Migration: Add dispatching_at claim column to print_queue (#2615). Nullable
    # timestamp; the type differs by dialect (SQLite DATETIME vs Postgres
    # TIMESTAMP) so an existing-DB upgrade doesn't hit "type datetime does not
    # exist" on Postgres. On a fresh DB create_all() already built the column, so
    # the ALTER is swallowed as already applied.
    #
    # Placed AFTER the print_queue_new2 table-recreate above: that recreate
    # (SQLite-only, and only on ancient DBs whose archive_id is still NOT NULL)
    # rebuilds print_queue from an explicit column list that doesn't carry this
    # column, so adding it earlier would let the recreate silently drop it. Adding
    # it here means it survives that path.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN dispatching_at DATETIME")
    else:
        await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN dispatching_at TIMESTAMP")

    # Migration: a preheat that ran out of time before its targets (#3839).
    # TEXT on both dialects. After the print_queue_new2 recreate, as above.
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN preheat_note TEXT")

    # Migration: the user's own label on a queue job, such as an order number
    # (#3847). After the print_queue_new2 recreate, as above.
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN label VARCHAR(100)")

    # Migration: Add HA energy sensor entity columns to smart_plugs
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN ha_power_entity VARCHAR(100)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN ha_energy_today_entity VARCHAR(100)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN ha_energy_total_entity VARCHAR(100)")

    # Migration: Create users table for authentication
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY,
                    username VARCHAR(100) NOT NULL UNIQUE,
                    password_hash VARCHAR(255) NOT NULL,
                    role VARCHAR(20) NOT NULL DEFAULT 'user',
                    is_active BOOLEAN NOT NULL DEFAULT 1,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            )
            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_username ON users(username)"))
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add external camera columns to printers
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN external_camera_url VARCHAR(500)")
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN external_camera_type VARCHAR(20)")
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN external_camera_enabled BOOLEAN DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN external_camera_snapshot_url VARCHAR(500)")

    # Migration: Add external_url column to print_archives for user-defined links (Printables, etc.)
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN external_url VARCHAR(500)")

    # Migration: Add sliced_for_model column to print_archives for model-based queue assignment
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN sliced_for_model VARCHAR(50)")

    # Migration: Add is_external column to library_files for external cloud files
    await _safe_execute(conn, "ALTER TABLE library_files ADD COLUMN is_external BOOLEAN DEFAULT 0")

    # Migration: Add project_id column to library_files
    try:
        async with conn.begin_nested():
            await conn.execute(
                text(
                    "ALTER TABLE library_files ADD COLUMN project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL"
                )
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add is_external column to library_folders for external cloud folders
    await _safe_execute(conn, "ALTER TABLE library_folders ADD COLUMN is_external BOOLEAN DEFAULT 0")

    # Migration: Add external folder settings columns to library_folders
    await _safe_execute(conn, "ALTER TABLE library_folders ADD COLUMN external_readonly BOOLEAN DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE library_folders ADD COLUMN external_show_hidden BOOLEAN DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE library_folders ADD COLUMN external_path VARCHAR(500)")

    # Migration: Add plate_detection_enabled column to printers
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN plate_detection_enabled BOOLEAN DEFAULT 0")

    # Migration: Add plate detection ROI columns to printers
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN plate_detection_roi_x REAL")
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN plate_detection_roi_y REAL")
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN plate_detection_roi_w REAL")
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN plate_detection_roi_h REAL")

    # Migration: Remove UNIQUE constraint from smart_plugs.printer_id
    # This allows HA scripts to coexist with regular plugs (scripts are for multi-device control)
    # SQLite requires table recreation to drop constraints
    # PostgreSQL gets the correct schema from create_all(), so skip this
    if is_sqlite():
        try:
            needs_migration = False
            result = await conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='smart_plugs'"))
            row = result.fetchone()
            table_sql = (row[0] or "").upper() if row else ""
            if "PRINTER_ID" in table_sql and "UNIQUE" in table_sql:
                import re

                if re.search(r'"?PRINTER_ID"?\s+\w+\s+UNIQUE', table_sql) or re.search(
                    r'UNIQUE\s*\([^)]*"?PRINTER_ID"?', table_sql
                ):
                    needs_migration = True
            idx_result = await conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='smart_plugs' AND sql IS NOT NULL")
            )
            for idx_row in idx_result.fetchall():
                idx_sql = (idx_row[0] or "").upper()
                if "UNIQUE" in idx_sql and "PRINTER_ID" in idx_sql:
                    needs_migration = True
                    break
            if needs_migration:
                # Create new table without UNIQUE constraint on printer_id
                await conn.execute(
                    text("""
                    CREATE TABLE smart_plugs_temp (
                        id INTEGER PRIMARY KEY,
                        name VARCHAR(100) NOT NULL,
                        ip_address VARCHAR(45),
                        plug_type VARCHAR(20) DEFAULT 'tasmota',
                        ha_entity_id VARCHAR(100),
                        ha_power_entity VARCHAR(100),
                        ha_energy_today_entity VARCHAR(100),
                        ha_energy_total_entity VARCHAR(100),
                        printer_id INTEGER REFERENCES printers(id) ON DELETE SET NULL,
                        enabled BOOLEAN NOT NULL DEFAULT 1,
                        auto_on BOOLEAN NOT NULL DEFAULT 1,
                        auto_off BOOLEAN NOT NULL DEFAULT 1,
                        auto_off_persistent BOOLEAN NOT NULL DEFAULT 0,
                        off_delay_mode VARCHAR(20) NOT NULL DEFAULT 'time',
                        off_delay_minutes INTEGER NOT NULL DEFAULT 5,
                        off_temp_threshold INTEGER NOT NULL DEFAULT 70,
                        username VARCHAR(50),
                        password VARCHAR(100),
                        power_alert_enabled BOOLEAN NOT NULL DEFAULT 0,
                        power_alert_high FLOAT,
                        power_alert_low FLOAT,
                        power_alert_last_triggered DATETIME,
                        schedule_enabled BOOLEAN NOT NULL DEFAULT 0,
                        schedule_on_time VARCHAR(5),
                        schedule_off_time VARCHAR(5),
                        show_in_switchbar BOOLEAN DEFAULT 0,
                        last_state VARCHAR(10),
                        last_checked DATETIME,
                        auto_off_executed BOOLEAN NOT NULL DEFAULT 0,
                        auto_off_pending BOOLEAN DEFAULT 0,
                        auto_off_pending_since DATETIME,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                    )
                """)
                )
                # Copy data
                await conn.execute(
                    text("""
                    INSERT INTO smart_plugs_temp
                    SELECT id, name, ip_address, plug_type, ha_entity_id, ha_power_entity,
                           ha_energy_today_entity, ha_energy_total_entity, printer_id, enabled,
                           auto_on, auto_off, COALESCE(auto_off_persistent, 0),
                           off_delay_mode, off_delay_minutes, off_temp_threshold,
                           username, password, power_alert_enabled, power_alert_high, power_alert_low,
                           power_alert_last_triggered, schedule_enabled, schedule_on_time, schedule_off_time,
                           show_in_switchbar, last_state, last_checked, auto_off_executed,
                           auto_off_pending, auto_off_pending_since, created_at, updated_at
                    FROM smart_plugs
                """)
                )
                # Drop old table and rename new one
                await conn.execute(text("DROP TABLE smart_plugs"))
                await conn.execute(text("ALTER TABLE smart_plugs_temp RENAME TO smart_plugs"))
        except (OperationalError, ProgrammingError):
            pass  # Already applied

    # Migration: Add show_on_printer_card column to smart_plugs
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN show_on_printer_card BOOLEAN DEFAULT 1")

    # Migration: Add MQTT smart plug fields (legacy)
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN mqtt_topic VARCHAR(200)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN mqtt_power_path VARCHAR(100)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN mqtt_energy_path VARCHAR(100)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN mqtt_state_path VARCHAR(100)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN mqtt_multiplier REAL DEFAULT 1.0")

    # Migration: Add enhanced MQTT smart plug fields (separate topics and multipliers)
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN mqtt_power_topic VARCHAR(200)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN mqtt_power_multiplier REAL DEFAULT 1.0")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN mqtt_energy_topic VARCHAR(200)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN mqtt_energy_multiplier REAL DEFAULT 1.0")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN mqtt_state_topic VARCHAR(200)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN mqtt_state_on_value VARCHAR(50)")

    # Migration: Copy existing mqtt_topic to mqtt_power_topic for backward compatibility
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("""
                UPDATE smart_plugs
                SET mqtt_power_topic = mqtt_topic,
                    mqtt_power_multiplier = mqtt_multiplier
                WHERE mqtt_topic IS NOT NULL AND mqtt_power_topic IS NULL
            """)
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Create groups table for permission-based access control
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS groups (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR(100) NOT NULL UNIQUE,
                    description VARCHAR(500),
                    permissions JSON,
                    is_system BOOLEAN NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            )
            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_groups_name ON groups(name)"))
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Create user_groups association table
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS user_groups (
                    user_id INTEGER NOT NULL,
                    group_id INTEGER NOT NULL,
                    PRIMARY KEY (user_id, group_id),
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE
                )
            """)
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add model-based queue assignment columns to print_queue
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN target_model VARCHAR(50)")
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN required_filament_types TEXT")
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN waiting_reason TEXT")

    # Migration: Add nozzle_count column to printers (for dual-extruder detection)
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN nozzle_count INTEGER DEFAULT 1")

    # Migration: Add print_hours_offset column to printers (baseline hours adjustment)
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN print_hours_offset REAL DEFAULT 0.0")

    # Migration: Add queue notification event columns to notification_providers
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_queue_job_added BOOLEAN DEFAULT 0")
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("ALTER TABLE notification_providers ADD COLUMN on_queue_job_assigned BOOLEAN DEFAULT 0")
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_queue_job_started BOOLEAN DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_queue_job_waiting BOOLEAN DEFAULT 1")
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_queue_job_skipped BOOLEAN DEFAULT 1")
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_queue_job_failed BOOLEAN DEFAULT 1")
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_queue_completed BOOLEAN DEFAULT 0")

    # Migration: Add created_by_id column to print_archives for user tracking (Issue #206)
    try:
        async with conn.begin_nested():
            await conn.execute(
                text(
                    "ALTER TABLE print_archives ADD COLUMN created_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL"
                )
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add created_by_id column to print_queue for user tracking (Issue #206)
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("ALTER TABLE print_queue ADD COLUMN created_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add created_by_id column to library_files for user tracking (Issue #206)
    try:
        async with conn.begin_nested():
            await conn.execute(
                text(
                    "ALTER TABLE library_files ADD COLUMN created_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL"
                )
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add target_location column to print_queue for location-based filtering (Issue #220)
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN target_location VARCHAR(100)")

    # Migration: Convert absolute paths to relative paths in library_files table
    # This ensures backup/restore portability across different installations
    try:
        async with conn.begin_nested():
            base_dir_str = str(settings.base_dir)
            # Ensure we have a trailing slash for clean replacement
            if not base_dir_str.endswith("/"):
                base_dir_str += "/"

            # Update file_path - remove base_dir prefix from absolute paths
            await conn.execute(
                text("""
                UPDATE library_files
                SET file_path = SUBSTR(file_path, LENGTH(:base_dir) + 1)
                WHERE file_path LIKE :pattern
            """),
                {"base_dir": base_dir_str, "pattern": base_dir_str + "%"},
            )

            # Update thumbnail_path - remove base_dir prefix from absolute paths
            await conn.execute(
                text("""
                UPDATE library_files
                SET thumbnail_path = SUBSTR(thumbnail_path, LENGTH(:base_dir) + 1)
                WHERE thumbnail_path LIKE :pattern
            """),
                {"base_dir": base_dir_str, "pattern": base_dir_str + "%"},
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Create active_print_spoolman table for Spoolman per-filament tracking.
    # filament_usage is nullable so the no-3MF branch can still create a row
    # that carries only tray_remain_start for the remain%-delta fallback
    # (#1820 — matches internal-inventory Path 2 in usage_tracker).
    await _safe_execute(
        conn,
        """
        CREATE TABLE IF NOT EXISTS active_print_spoolman (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            printer_id INTEGER NOT NULL REFERENCES printers(id) ON DELETE CASCADE,
            archive_id INTEGER NOT NULL REFERENCES print_archives(id) ON DELETE CASCADE,
            filament_usage TEXT,
            ams_trays TEXT NOT NULL,
            slot_to_tray TEXT,
            layer_usage TEXT,
            filament_properties TEXT,
            tray_remain_start TEXT,
            tray_now_at_start INTEGER,
            UNIQUE(printer_id, archive_id)
        )
        """
        if is_sqlite()
        else """
        CREATE TABLE IF NOT EXISTS active_print_spoolman (
            id SERIAL PRIMARY KEY,
            printer_id INTEGER NOT NULL REFERENCES printers(id) ON DELETE CASCADE,
            archive_id INTEGER NOT NULL REFERENCES print_archives(id) ON DELETE CASCADE,
            filament_usage TEXT,
            ams_trays TEXT NOT NULL,
            slot_to_tray TEXT,
            layer_usage TEXT,
            filament_properties TEXT,
            tray_remain_start TEXT,
            tray_now_at_start INTEGER,
            UNIQUE(printer_id, archive_id)
        )
        """,
    )
    # Migration for installs that already created active_print_spoolman with
    # the original schema: add tray_remain_start, and relax filament_usage's
    # NOT NULL so the no-3MF branch can persist a remain-only tracking row.
    await _safe_execute(conn, "ALTER TABLE active_print_spoolman ADD COLUMN tray_remain_start TEXT")
    # Which slot the print was drawing from at the start, so the remain%-delta
    # fallback can tell a slot this print used from one it never touched
    # (#1820). Nullable, because a row written mid-upgrade has no answer to
    # give. INTEGER is spelled the same either way; the branch is only for
    # IF NOT EXISTS, which SQLite's ALTER TABLE does not accept.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE active_print_spoolman ADD COLUMN tray_now_at_start INTEGER")
    else:
        await _safe_execute(
            conn,
            "ALTER TABLE active_print_spoolman ADD COLUMN IF NOT EXISTS tray_now_at_start INTEGER",
        )
    if is_sqlite():
        # SQLite can't ALTER COLUMN; patch sqlite_master directly. Mirrors the
        # users.password_hash NULL-relaxation a few hundred lines below — see
        # the comment there for the schema_version bump rationale.
        try:
            result = await conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type='table' AND name='active_print_spoolman'")
            )
            tbl_sql = result.scalar()
            if tbl_sql and "filament_usage TEXT NOT NULL" in tbl_sql:
                version_result = await conn.execute(text("PRAGMA schema_version"))
                schema_version = version_result.scalar() or 0
                await conn.execute(text("PRAGMA writable_schema = ON"))
                await conn.execute(
                    text(
                        "UPDATE sqlite_master "
                        "SET sql = replace(sql, 'filament_usage TEXT NOT NULL', 'filament_usage TEXT') "
                        "WHERE type='table' AND name='active_print_spoolman'"
                    )
                )
                await conn.execute(text(f"PRAGMA schema_version = {schema_version + 1}"))
                await conn.execute(text("PRAGMA writable_schema = OFF"))
        except (OperationalError, ProgrammingError) as exc:
            logger.warning(
                "Could not relax active_print_spoolman.filament_usage NOT NULL via writable_schema: %s — "
                "no-3MF Spoolman fallback will be a no-op on this install",
                exc,
            )
    else:
        await _safe_execute(conn, "ALTER TABLE active_print_spoolman ALTER COLUMN filament_usage DROP NOT NULL")

    # Migration: Add preset_source column to slot_preset_mappings for local preset support
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("ALTER TABLE slot_preset_mappings ADD COLUMN preset_source VARCHAR(20) DEFAULT 'cloud'")
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add email column to users for Advanced Auth (PR #322)
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN email VARCHAR(255)")

    # Migration: Add inventory spool tracking columns
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN added_full BOOLEAN")
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN last_used DATETIME")
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN encode_time DATETIME")

    # Migration: Add RFID tag matching columns to spool
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN tag_uid VARCHAR(16)")
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN tray_uuid VARCHAR(32)")
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN data_origin VARCHAR(20)")
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN tag_type VARCHAR(20)")

    # Migration: Add core_weight_catalog_id to track which catalog entry was used for empty spool weight
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN core_weight_catalog_id INTEGER")

    # Migration: Create spool_usage_history table for filament consumption tracking
    await _safe_execute(
        conn,
        """
        CREATE TABLE IF NOT EXISTS spool_usage_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            spool_id INTEGER NOT NULL REFERENCES spool(id) ON DELETE CASCADE,
            printer_id INTEGER REFERENCES printers(id) ON DELETE SET NULL,
            print_name VARCHAR(500),
            weight_used REAL NOT NULL DEFAULT 0,
            percent_used INTEGER NOT NULL DEFAULT 0,
            status VARCHAR(20) NOT NULL DEFAULT 'completed',
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
        if is_sqlite()
        else """
        CREATE TABLE IF NOT EXISTS spool_usage_history (
            id SERIAL PRIMARY KEY,
            spool_id INTEGER NOT NULL REFERENCES spool(id) ON DELETE CASCADE,
            printer_id INTEGER REFERENCES printers(id) ON DELETE SET NULL,
            print_name VARCHAR(500),
            weight_used REAL NOT NULL DEFAULT 0,
            percent_used INTEGER NOT NULL DEFAULT 0,
            status VARCHAR(20) NOT NULL DEFAULT 'completed',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )

    # Migration: Add open_in_new_tab column to external_links
    await _safe_execute(conn, "ALTER TABLE external_links ADD COLUMN open_in_new_tab BOOLEAN DEFAULT 0")

    # Migration: Add bed cooled notification column to notification_providers
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_bed_cooled BOOLEAN DEFAULT 0")

    # Migration: Add first layer complete notification column to notification_providers
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("ALTER TABLE notification_providers ADD COLUMN on_first_layer_complete BOOLEAN DEFAULT 0")
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Add weight_locked flag to spool table (skip AMS auto-sync for manually-entered weights)
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN weight_locked BOOLEAN DEFAULT 0")

    # Migration: Add SpoolBuddy scale weight tracking columns to spool table
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN last_scale_weight INTEGER")
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN last_weighed_at DATETIME")
    # Cleanup: update-spool-weight stored a decimal scale reading as is, and
    # SQLite keeps 577.4 in an INTEGER column as a REAL, which the int response
    # field then rejected: every inventory list returned 500 (#3799). Rounded
    # half up, as the route now does. Postgres could never store such a value.
    if is_sqlite():
        async with conn.begin_nested():
            await conn.execute(
                text(
                    "UPDATE spool SET last_scale_weight = CAST(ROUND(last_scale_weight) AS INTEGER) "
                    "WHERE typeof(last_scale_weight) = 'real'"
                )
            )

    # Migration: Add cost tracking fields to spool table
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN cost_per_kg REAL")

    # Migration: Per-spool category + low-stock threshold override (#729). Both
    # nullable — NULL category leaves the spool uncategorised, NULL threshold
    # falls back to the global low_stock_threshold setting.
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN category VARCHAR(50)")
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN low_stock_threshold_pct INTEGER")
    # Migration: Add user-editable storage location to spool table
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN storage_location VARCHAR(255)")
    # Migration: Add weight_used_baseline anchor for the resettable "Total
    # Consumed" stat (#1390). Existing spools default to 0 (no baseline),
    # so the counter starts unaffected; pressing "Reset usage to 0" now
    # stamps baseline = weight_used without touching remaining.
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN weight_used_baseline REAL DEFAULT 0")
    # Migration: Widen tag_uid column from VARCHAR(16) to VARCHAR(32) to accommodate 7-byte NFC
    # UIDs (14 hex chars) in addition to 8-byte Bambu Lab UIDs (16 hex chars).
    # ALTER COLUMN ... TYPE is PostgreSQL-only syntax; SQLite ignores VARCHAR sizes so no-op there.
    if not is_sqlite():
        await _safe_execute(conn, "ALTER TABLE spool ALTER COLUMN tag_uid TYPE VARCHAR(32)")

    # Migration: enhanced filament colour handling (#1154). `extra_colors` is
    # a comma-separated list of 6- or 8-char hex tokens (no `#`) for multi-
    # colour gradients; `effect_type` is one of {sparkle, wood, marble, glow,
    # matte} as a visual rendering hint. Both nullable — NULL keeps the
    # current single-rgba/no-effect behaviour.
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN extra_colors VARCHAR(255)")
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN effect_type VARCHAR(20)")
    # Migration: Add cost field to spool_usage_history table
    await _safe_execute(conn, "ALTER TABLE spool_usage_history ADD COLUMN cost REAL")
    # Migration: Add archive_id field to spool_usage_history table
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("ALTER TABLE spool_usage_history ADD COLUMN archive_id INTEGER REFERENCES print_archives(id)")
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Migration: Migrate single virtual printer key-value settings to virtual_printers table.
    # Once: the settings stay (the virtual printer settings still write some), so
    # with no virtual printers left this rebuilt one at every start, aimed at the
    # old target, which SQLite may have given to another printer since.
    vp_flag = "_migrate_single_virtual_printer_done"
    try:
        async with conn.begin_nested():
            already = (
                await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": vp_flag})
            ).scalar_one_or_none()
            result = await conn.execute(text("SELECT COUNT(*) FROM virtual_printers"))
            count = result.scalar() or 0

            if count == 0 and not already:
                result = await conn.execute(text("SELECT value FROM settings WHERE key = 'virtual_printer_enabled'"))
                row = result.fetchone()
                if row:
                    # Old settings exist — migrate to first virtual printer row
                    old_enabled = row[0] == "true" if row[0] else False

                    result = await conn.execute(
                        text("SELECT value FROM settings WHERE key = 'virtual_printer_access_code'")
                    )
                    row = result.fetchone()
                    old_access_code = row[0] if row else None

                    result = await conn.execute(text("SELECT value FROM settings WHERE key = 'virtual_printer_mode'"))
                    row = result.fetchone()
                    old_mode = row[0] if row else "archive"
                    # Translate to canonical wire values (#1429 mode-label
                    # discrepancy): legacy `immediate` → `archive`, legacy
                    # `print_queue` → `queue`. The historical `queue` alias
                    # for `review` predates the canonical rename and is
                    # preserved (existing user intent was "pending review").
                    if old_mode == "queue":
                        old_mode = "review"
                    elif old_mode == "immediate":
                        old_mode = "archive"
                    elif old_mode == "print_queue":
                        old_mode = "queue"

                    result = await conn.execute(text("SELECT value FROM settings WHERE key = 'virtual_printer_model'"))
                    row = result.fetchone()
                    old_model = row[0] if row else "BL-P001"

                    result = await conn.execute(
                        text("SELECT value FROM settings WHERE key = 'virtual_printer_target_printer_id'")
                    )
                    row = result.fetchone()
                    old_target_id = int(row[0]) if row and row[0] else None

                    result = await conn.execute(
                        text("SELECT value FROM settings WHERE key = 'virtual_printer_remote_interface_ip'")
                    )
                    row = result.fetchone()
                    old_remote_iface = row[0] if row else None

                    await conn.execute(
                        text("""
                            INSERT INTO virtual_printers
                                (name, enabled, mode, model, access_code, target_printer_id,
                                 bind_ip, remote_interface_ip, serial_suffix, position)
                            VALUES
                                (:name, :enabled, :mode, :model, :access_code, :target_id,
                                 NULL, :remote_iface, '391800001', 0)
                        """),
                        {
                            "name": "Bambuddy",
                            "enabled": old_enabled,
                            "mode": old_mode or "archive",
                            "model": old_model,
                            "access_code": old_access_code,
                            "target_id": old_target_id,
                            "remote_iface": old_remote_iface,
                        },
                    )
            if not already:
                await conn.execute(
                    text('INSERT INTO settings ("key", value) VALUES (:k, :v)'), {"k": vp_flag, "v": "true"}
                )
    except (OperationalError, ProgrammingError, IntegrityError):
        pass  # Table may not exist yet on first run, or columns have different constraints

    # Migration: Add filament_overrides column to print_queue for filament override in model-based assignment
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN filament_overrides TEXT")

    # Migration: Add NFC reader and display control columns to spoolbuddy_devices
    await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ADD COLUMN nfc_reader_type VARCHAR(20)")
    await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ADD COLUMN nfc_connection VARCHAR(20)")
    await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ADD COLUMN display_brightness INTEGER DEFAULT 100")
    await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ADD COLUMN display_blank_timeout INTEGER DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ADD COLUMN has_backlight BOOLEAN DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ADD COLUMN last_calibrated_at DATETIME")

    # Migration: Add NFC tag write payload column to spoolbuddy_devices
    await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ADD COLUMN pending_write_payload TEXT")

    # Migration: Add OTA update tracking columns to spoolbuddy_devices
    await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ADD COLUMN update_status VARCHAR(20)")
    await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ADD COLUMN update_message VARCHAR(255)")

    # Migration: Persist SpoolBuddy backend URL and queued system payload
    await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ADD COLUMN backend_url VARCHAR(255)")
    await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ADD COLUMN pending_system_payload TEXT")

    # Migration: Add system_stats JSON blob column to spoolbuddy_devices
    await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ADD COLUMN system_stats TEXT")

    # Migration: Add SSH host key for TOFU verification (H1 security fix)
    await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ADD COLUMN ssh_host_key VARCHAR(500)")
    # Migration: Widen ssh_host_key from VARCHAR(500) to TEXT — RSA-3072+ host keys
    # in OpenSSH format exceed 500 chars (RSA-4096 ~720 chars). PostgreSQL enforces
    # the limit and rejects the UPDATE; SQLite ignores VARCHAR length so no-op there.
    if not is_sqlite():
        await _safe_execute(conn, "ALTER TABLE spoolbuddy_devices ALTER COLUMN ssh_host_key TYPE TEXT")

    # Migration: Convert ams_labels table from (printer_id, ams_id) key to ams_serial_number key
    # Labels are now keyed by AMS serial number so they persist when the AMS is moved to another printer.
    # PostgreSQL gets the correct schema from create_all(), so skip this
    if is_sqlite():
        try:
            await conn.execute(text("DROP TABLE IF EXISTS ams_labels_new"))
            result = await conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='ams_labels'"))
            row = result.fetchone()
            if row and "printer_id" in (row[0] or ""):
                # Old schema: rebuild the table with ams_serial_number as the unique key.
                # Existing rows get a synthetic serial "p{printer_id}a{ams_id}" so data is preserved.
                await conn.execute(
                    text("""
                    CREATE TABLE ams_labels_new (
                        id INTEGER PRIMARY KEY,
                        ams_serial_number VARCHAR(50) NOT NULL,
                        ams_id INTEGER,
                        label VARCHAR(100) NOT NULL,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        CONSTRAINT uq_ams_label_serial UNIQUE (ams_serial_number)
                    )
                """)
                )
                await conn.execute(
                    text("""
                    INSERT INTO ams_labels_new (id, ams_serial_number, ams_id, label, created_at, updated_at)
                    SELECT id,
                           'p' || CAST(printer_id AS TEXT) || 'a' || CAST(ams_id AS TEXT),
                           ams_id,
                           label,
                           created_at,
                           updated_at
                    FROM ams_labels
                """)
                )
                await conn.execute(text("DROP TABLE ams_labels"))
                await conn.execute(text("ALTER TABLE ams_labels_new RENAME TO ams_labels"))
        except (OperationalError, ProgrammingError):
            pass  # Already migrated or table does not exist yet

    # Migration: Add auto_dispatch column to virtual_printers
    await _safe_execute(conn, "ALTER TABLE virtual_printers ADD COLUMN auto_dispatch BOOLEAN DEFAULT 1")

    # Migration: Fix VP model codes — convert legacy SSDP codes and display names to correct SSDP codes
    # Legacy codes (from multi-VP refactor) and display names (from proxy auto-inherit)
    vp_model_fixes = {
        "3DPrinter-X1-Carbon": "BL-P001",
        "3DPrinter-X1": "BL-P002",
        "X1C": "BL-P001",
        "X1": "BL-P002",
        "X1E": "C13",
        "X2D": "N6",
        "P1P": "C11",
        "P1S": "C12",
        "P2S": "N7",
        "A1": "N2S",
        "A1 Mini": "N1",
        "H2D": "O1D",
        "H2C": "O1C",
        "H2S": "O1S",
    }
    for old_val, new_val in vp_model_fixes.items():
        await conn.execute(
            text("UPDATE virtual_printers SET model = :new WHERE model = :old"),
            {"old": old_val, "new": new_val},
        )
        await conn.execute(
            text("UPDATE settings SET value = :new WHERE key = 'virtual_printer_model' AND value = :old"),
            {"old": old_val, "new": new_val},
        )

    # Migration: Rename VP mode wire values to match the user-facing labels
    # (#1429 follow-up). The UI button "Archive" had always saved `immediate`
    # and "Queue" had always saved `print_queue` — a mismatch that showed up
    # confusingly in every support bundle. The button labels stay; the wire
    # value is what changes. Idempotent: re-running the UPDATE on canonical
    # values is a no-op. SQLite and Postgres both accept this statement
    # unchanged (string literal comparison, no driver-specific syntax).
    # `archive` became `library` when uploads moved to the File Manager; after
    # the `immediate` rename above, in this order.
    vp_mode_renames = [("immediate", "archive"), ("archive", "library"), ("print_queue", "queue")]
    for old_val, new_val in vp_mode_renames:
        await conn.execute(
            text("UPDATE virtual_printers SET mode = :new WHERE mode = :old"),
            {"old": old_val, "new": new_val},
        )
        await conn.execute(
            text("UPDATE settings SET value = :new WHERE key = 'virtual_printer_mode' AND value = :old"),
            {"old": old_val, "new": new_val},
        )

    # Migration: Auto-sync VP access codes from their target printer.
    # Non-proxy VPs with a target printer (the live-mirror bridge) forward the
    # slicer's MQTT/RTSPS auth bytes through to the real printer, so the VP's
    # access code MUST equal the target's — earlier UIs let them diverge,
    # producing a VP that the slicer could bind but whose bridge silently
    # failed to authenticate against the real printer. The route layer now
    # auto-inherits on every create/update; this backfill corrects any rows
    # that pre-date that change. Idempotent (re-running on synced rows is a
    # no-op because the WHERE clause excludes them). SQLite and Postgres both
    # accept correlated subqueries in UPDATE — no driver-specific syntax.
    mismatch_result = await conn.execute(
        text(
            "SELECT vp.id AS vp_id, vp.name AS vp_name, p.name AS target_name "
            "FROM virtual_printers vp "
            "JOIN printers p ON vp.target_printer_id = p.id "
            "WHERE vp.mode != 'proxy' "
            "  AND (vp.access_code IS NULL OR vp.access_code != p.access_code)"
        )
    )
    for row in mismatch_result.fetchall():
        logger.info(
            "VP %r (id=%d) access code synced from target printer %r",
            row.vp_name,
            row.vp_id,
            row.target_name,
        )
    await conn.execute(
        text(
            "UPDATE virtual_printers "
            "SET access_code = ("
            "    SELECT access_code FROM printers WHERE printers.id = virtual_printers.target_printer_id"
            ") "
            "WHERE virtual_printers.target_printer_id IS NOT NULL "
            "  AND virtual_printers.mode != 'proxy' "
            "  AND (virtual_printers.access_code IS NULL OR virtual_printers.access_code != ("
            "      SELECT access_code FROM printers WHERE printers.id = virtual_printers.target_printer_id"
            "  ))"
        )
    )

    # Migration: Recover queue items that got stuck in `skipped` because of
    # the cancellation-cascade bug (#1667). Pre-fix, the scheduler's
    # `_check_previous_success` lookback excluded `cancelled` but included
    # `skipped`, so a single user-cancelled print poisoned every downstream
    # item with `require_previous_success=True` indefinitely. The reporter saw
    # 18 items blocked over 3 days from one cancellation.
    #
    # Conservative reversal: ONLY reset rows whose immediate predecessor on
    # the same printer (by completed_at desc, excluding the skipped-bug
    # cascade) was `cancelled`. Skipped items whose true predecessor was a
    # real `failed` or `aborted` print stay skipped — those were legitimate.
    # Genuine failure-skips share the same status + error_message + completed_at
    # fingerprint as bug-skips, so the predecessor check is what distinguishes
    # them. Idempotent (post-reset rows no longer match the WHERE clause).
    #
    # Correlated subquery is portable across SQLite and Postgres. The
    # `error_message` literal matches the exact string the buggy scheduler
    # wrote — narrowing further on intent.
    stuck_skipped_result = await conn.execute(
        text(
            "SELECT pq.id, pq.printer_id "
            "FROM print_queue pq "
            "WHERE pq.status = 'skipped' "
            "  AND pq.error_message = 'Previous print failed or was aborted' "
            "  AND pq.completed_at IS NOT NULL "
            "  AND ("
            "    SELECT prev.status FROM print_queue prev "
            "    WHERE prev.printer_id = pq.printer_id "
            "      AND prev.id != pq.id "
            "      AND prev.status IN ('completed', 'failed', 'cancelled', 'aborted') "
            "      AND prev.completed_at IS NOT NULL "
            "      AND prev.completed_at < pq.completed_at "
            "    ORDER BY prev.completed_at DESC LIMIT 1"
            "  ) = 'cancelled'"
        )
    )
    stuck_ids = [row.id for row in stuck_skipped_result.fetchall()]
    if stuck_ids:
        logger.info(
            "Queue cancellation-cascade migration (#1667): resetting %d skipped item(s) to pending",
            len(stuck_ids),
        )
        await conn.execute(
            text(
                "UPDATE print_queue "
                "SET status = 'pending', error_message = NULL, completed_at = NULL "
                "WHERE id IN ("
                "  SELECT pq.id FROM print_queue pq "
                "  WHERE pq.status = 'skipped' "
                "    AND pq.error_message = 'Previous print failed or was aborted' "
                "    AND pq.completed_at IS NOT NULL "
                "    AND ("
                "      SELECT prev.status FROM print_queue prev "
                "      WHERE prev.printer_id = pq.printer_id "
                "        AND prev.id != pq.id "
                "        AND prev.status IN ('completed', 'failed', 'cancelled', 'aborted') "
                "        AND prev.completed_at IS NOT NULL "
                "        AND prev.completed_at < pq.completed_at "
                "      ORDER BY prev.completed_at DESC LIMIT 1"
                "    ) = 'cancelled'"
                ")"
            )
        )

    # Migration: Unify `LibraryFile.file_type` across ingest paths (#1600).
    # Pre-#1600, only the external-folder scan path stored `gcode.3mf` for
    # sliced outputs — the upload, ZIP-extract, and in-process paths all
    # stripped to the trailing `.3mf` and stored `3mf`, so the same file
    # family was split between two values depending on how it was ingested.
    # Going forward `classify_file_type()` is canonical; this backfill flips
    # existing legacy `3mf` rows whose filename ends in `.gcode.3mf` to the
    # canonical compound name. Dialect-neutral (`LOWER` + `LIKE` work the
    # same under SQLite and Postgres).
    #
    # One-shot since #3435: a `.gcode.3mf` holding no G-code is now a `3mf`
    # on purpose (an unsliced project under that name), and re-running this
    # on every boot turned those rows back into printable files.
    _flag_1600 = "_backfill_1600_gcode_3mf_type_done"
    if not (
        await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": _flag_1600})
    ).scalar_one_or_none():
        await conn.execute(
            text(
                "UPDATE library_files SET file_type = 'gcode.3mf' "
                "WHERE file_type = '3mf' AND LOWER(filename) LIKE '%.gcode.3mf'"
            )
        )
        await conn.execute(text('INSERT INTO settings ("key", value) VALUES (:k, :v)'), {"k": _flag_1600, "v": "true"})

    # Migration: Add per-user Bambu Cloud credential columns
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN cloud_token VARCHAR(500)")
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN cloud_email VARCHAR(255)")
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN cloud_region VARCHAR(10)")

    # Cleanup: Remove obsolete settings keys that are no longer used
    obsolete_keys = ["slicer_binary_path"]
    for key in obsolete_keys:
        await conn.execute(text("DELETE FROM settings WHERE key = :key"), {"key": key})

    # Migration: Create user_email_preferences table for user-specific email notification settings
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS user_email_preferences (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
                    notify_print_start BOOLEAN NOT NULL DEFAULT 1,
                    notify_print_complete BOOLEAN NOT NULL DEFAULT 1,
                    notify_print_failed BOOLEAN NOT NULL DEFAULT 1,
                    notify_print_stopped BOOLEAN NOT NULL DEFAULT 1,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            )
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_user_email_preferences_user_id ON user_email_preferences(user_id)")
            )
    except (OperationalError, ProgrammingError):
        pass  # Already applied

    # Legacy migration: Add notify_print_stopped column (for any existing partial tables)
    try:
        async with conn.begin_nested():
            await conn.execute(
                text("ALTER TABLE user_email_preferences ADD COLUMN notify_print_stopped BOOLEAN NOT NULL DEFAULT 1")
            )
    except (OperationalError, ProgrammingError):
        pass  # Column already exists or table created with full schema

    # Migration: Add camera_rotation column to printers
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN camera_rotation INTEGER DEFAULT 0")

    # Migration: Add awaiting_plate_clear column to printers (#961)
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN awaiting_plate_clear BOOLEAN DEFAULT FALSE NOT NULL")

    # Migration: Add REST/Webhook smart plug fields
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_on_url VARCHAR(500)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_on_body TEXT")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_off_url VARCHAR(500)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_off_body TEXT")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_method VARCHAR(10)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_headers TEXT")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_status_url VARCHAR(500)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_status_path VARCHAR(200)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_status_on_value VARCHAR(50)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_power_path VARCHAR(200)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_energy_path VARCHAR(200)")

    # Migration: Add separate REST power/energy URLs and multipliers
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_power_url VARCHAR(500)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_power_multiplier REAL DEFAULT 1.0")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_energy_url VARCHAR(500)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_energy_multiplier REAL DEFAULT 1.0")

    # Migration (#2539): a REST plug's lifetime energy counter, separate from its
    # today counter. Devices differ in which they expose — a Shelly reports only
    # a cumulative `aenergy.total`, a Tasmota behind a REST bridge reports both —
    # and conflating the two made the cumulative value read as "today", so it
    # never reset at midnight and "Total" stayed empty forever.
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_energy_total_path VARCHAR(200)")
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN rest_energy_total_multiplier REAL DEFAULT 1.0")

    # Migration: Add batch_id column to print_queue for batch grouping
    try:
        async with conn.begin_nested():
            await conn.execute(
                text(
                    "ALTER TABLE print_queue ADD COLUMN batch_id INTEGER REFERENCES print_batches(id) ON DELETE SET NULL"
                )
            )
    except (OperationalError, ProgrammingError):
        pass

    # Migration (#342): batch orders — planning metadata on print_batches. The
    # per-plate target rows live in their own table, created by create_all().
    await _safe_execute(
        conn, "ALTER TABLE print_batches ADD COLUMN project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL"
    )
    await _safe_execute(conn, "ALTER TABLE print_batches ADD COLUMN notes TEXT")
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE print_batches ADD COLUMN due_date DATETIME")
        await _safe_execute(conn, "ALTER TABLE print_batches ADD COLUMN completed_at DATETIME")
    else:
        await _safe_execute(conn, "ALTER TABLE print_batches ADD COLUMN due_date TIMESTAMP")
        await _safe_execute(conn, "ALTER TABLE print_batches ADD COLUMN completed_at TIMESTAMP")

    # Migration (#342): attribute a logged run to the queue item that produced
    # it, so batch cost/energy can be summed without guessing from archive_id.
    await _safe_execute(
        conn,
        "ALTER TABLE print_log_entries ADD COLUMN queue_item_id INTEGER REFERENCES print_queue(id) ON DELETE SET NULL",
    )
    await _safe_execute(
        conn, "CREATE INDEX IF NOT EXISTS ix_print_log_entries_queue_item_id ON print_log_entries (queue_item_id)"
    )

    # Migration: Shortest-job-first scheduling columns on print_queue
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN print_time_seconds INTEGER")
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN been_jumped BOOLEAN DEFAULT FALSE NOT NULL")

    # Migration: Auto-print G-code injection (#422)
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN gcode_injection BOOLEAN DEFAULT FALSE NOT NULL")

    # Migration: Store estimated print cost for budget checks before queued jobs start
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN estimated_cost FLOAT")
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN billing_run_id VARCHAR(36)")
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN billing_run_id VARCHAR(36)")
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE wallet_transactions ADD COLUMN is_voided BOOLEAN DEFAULT 0 NOT NULL")
    else:
        await _safe_execute(conn, "ALTER TABLE wallet_transactions ADD COLUMN is_voided BOOLEAN DEFAULT FALSE NOT NULL")
    await _safe_execute(
        conn,
        "CREATE INDEX IF NOT EXISTS ix_wallet_transactions_is_voided ON wallet_transactions (is_voided)",
    )
    if is_sqlite():
        await _safe_execute(
            conn,
            "ALTER TABLE notification_providers ADD COLUMN on_billing_charge_failed BOOLEAN DEFAULT 1",
        )
    else:
        await _safe_execute(
            conn,
            "ALTER TABLE notification_providers ADD COLUMN on_billing_charge_failed BOOLEAN DEFAULT TRUE",
        )

    # Reprints reuse their source archive, so archive uniqueness must only be
    # the legacy fallback for rows without a per-run UUID. The globally unique
    # print_run_id is the idempotency key for all new charges.
    await _safe_execute(conn, "DROP INDEX IF EXISTS uq_wallet_transactions_archive")
    await _safe_execute(
        conn,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_wallet_transactions_archive"
        " ON wallet_transactions (transaction_type, print_archive_id) WHERE print_run_id IS NULL",
    )

    # Migration: Add backup_spools and backup_archives columns to github_backup_config
    await _safe_execute(conn, "ALTER TABLE github_backup_config ADD COLUMN backup_spools BOOLEAN DEFAULT 0")
    await _safe_execute(conn, "ALTER TABLE github_backup_config ADD COLUMN backup_archives BOOLEAN DEFAULT 0")

    # Migration: Widen columns where SQLite allowed data beyond the declared VARCHAR limit
    if not is_sqlite():
        await _widen_postgres_columns(conn)

    # Migration: Create GIN index for full-text search on PostgreSQL
    # (SQLite uses FTS5 virtual table instead, set up above)
    if not is_sqlite():
        try:
            await conn.execute(
                text("""
                CREATE INDEX IF NOT EXISTS idx_archives_fulltext
                ON print_archives
                USING GIN (to_tsvector('simple',
                    COALESCE(print_name, '') || ' ' ||
                    COALESCE(filename, '') || ' ' ||
                    COALESCE(tags, '') || ' ' ||
                    COALESCE(notes, '') || ' ' ||
                    COALESCE(designer, '') || ' ' ||
                    COALESCE(filament_type, '')
                ))
            """)
            )
        except (OperationalError, ProgrammingError):
            pass  # Already applied

    # (An API key's printer_ids [] used to be turned into NULL here at every start,
    # from when both meant all printers. [] means none now, so that made a key
    # limited to no printer, such as one whose printers were all deleted, reach
    # every printer after a restart. Old [] were converted long ago.)

    # Migration: Add auth_source column to users for LDAP support (#794)
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN auth_source VARCHAR(20) DEFAULT 'local' NOT NULL")

    # Migration: Make password_hash nullable for LDAP users (#794)
    # LDAP users have no local password — the column must allow NULL so auto-provisioning
    # doesn't hit a NOT NULL constraint failure on upgraded installs whose users table was
    # originally created before LDAP support landed.
    if is_sqlite():
        # SQLite can't ALTER COLUMN; patch sqlite_master directly via writable_schema.
        # Bump schema_version afterwards so SQLite reloads the table definition from disk —
        # without that bump, the current connection keeps enforcing the old NOT NULL from
        # its cached schema. Safe because row data is untouched and the replace() is a
        # no-op if the constraint has already been removed.
        try:
            result = await conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'"))
            users_sql = result.scalar()
            if users_sql and "password_hash VARCHAR(255) NOT NULL" in users_sql:
                version_result = await conn.execute(text("PRAGMA schema_version"))
                schema_version = version_result.scalar() or 0
                await conn.execute(text("PRAGMA writable_schema = ON"))
                await conn.execute(
                    text(
                        "UPDATE sqlite_master "
                        "SET sql = replace(sql, 'password_hash VARCHAR(255) NOT NULL', 'password_hash VARCHAR(255)') "
                        "WHERE type = 'table' AND name = 'users'"
                    )
                )
                await conn.execute(text(f"PRAGMA schema_version = {schema_version + 1}"))
                await conn.execute(text("PRAGMA writable_schema = OFF"))
        except (OperationalError, ProgrammingError) as exc:
            logger.error(
                "Failed to remove NOT NULL from users.password_hash via writable_schema — "
                "OIDC/LDAP user creation will fail on this install: %s",
                exc,
                exc_info=True,
            )
    else:
        await _safe_execute(conn, "ALTER TABLE users ALTER COLUMN password_hash DROP NOT NULL")

    # Migration: Add energy_start_kwh to print_archives (#941)
    # Persists the smart plug lifetime counter captured at print start, so per-print
    # energy tracking survives a backend restart mid-print.
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN energy_start_kwh REAL")

    # Migration: Add subtask_id to print_archives (#972)
    # MQTT-provided task identifier used to resume the same archive row across a
    # backend restart mid-print. Without it, a long print (e.g. 13h) triggers
    # stale-cancel + new-archive, losing started_at continuity.
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN subtask_id VARCHAR(64)")

    # Migration: Add bed_type to print_archives (#1253)
    # Build plate type extracted from 3MF (curr_bed_type), drives the bed icon
    # rendered on archive cards.
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN bed_type VARCHAR(64)")

    # Migration: Add deleted_at to print_archives (#1343)
    # Soft-delete sentinel so deleting an archive entry from the UI no longer
    # wipes its filament / time / cost contribution from Quick Stats. Listings
    # hide rows where deleted_at IS NOT NULL; the stats endpoint counts them all.
    # DATETIME on SQLite, TIMESTAMP on PostgreSQL (PG doesn't accept DATETIME on
    # ALTER TABLE the same way it tolerates it inside CREATE TABLE).
    _deleted_at_type = "DATETIME" if is_sqlite() else "TIMESTAMP"
    await _safe_execute(conn, f"ALTER TABLE print_archives ADD COLUMN deleted_at {_deleted_at_type}")
    await _safe_execute(
        conn,
        "CREATE INDEX IF NOT EXISTS ix_print_archives_deleted_at ON print_archives (deleted_at)",
    )

    # Migration: Add bambuddy_forced_timelapse to print_archives (#1397)
    # Tracks prints where Bambuddy forced the firmware to record a timelapse
    # so the finish-photo extractor could pull the post-park-pre-drop frame.
    # The cleanup path uses this to delete the timelapse both locally and on
    # the printer's SD after extraction — the user didn't opt in to a
    # timelapse recording. Postgres rejects `DEFAULT 0` for BOOLEAN; SQLite
    # accepts both 0/FALSE — branch the literal.
    _bool_false_literal = "0" if is_sqlite() else "FALSE"
    await _safe_execute(
        conn,
        f"ALTER TABLE print_archives ADD COLUMN bambuddy_forced_timelapse BOOLEAN DEFAULT {_bool_false_literal}",
    )

    # Migration: Create smart_plug_energy_snapshots table (#941)
    # Hourly snapshots of each plug's lifetime counter, so date-range queries in
    # "total consumption" energy mode can compute (last - first) deltas.
    await _safe_execute(
        conn,
        """
        CREATE TABLE IF NOT EXISTS smart_plug_energy_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            plug_id INTEGER NOT NULL REFERENCES smart_plugs(id) ON DELETE CASCADE,
            recorded_at DATETIME NOT NULL,
            lifetime_kwh REAL NOT NULL
        )
        """
        if is_sqlite()
        else """
        CREATE TABLE IF NOT EXISTS smart_plug_energy_snapshots (
            id SERIAL PRIMARY KEY,
            plug_id INTEGER NOT NULL REFERENCES smart_plugs(id) ON DELETE CASCADE,
            recorded_at TIMESTAMP NOT NULL,
            lifetime_kwh REAL NOT NULL
        )
        """,
    )
    await _safe_execute(
        conn,
        "CREATE INDEX IF NOT EXISTS ix_plug_energy_snapshots_plug_time "
        "ON smart_plug_energy_snapshots(plug_id, recorded_at)",
    )

    # Migration: Add PKCE code_verifier column to auth_ephemeral_tokens
    await _safe_execute(conn, "ALTER TABLE auth_ephemeral_tokens ADD COLUMN code_verifier VARCHAR(128)")

    # Migration: Add TOTP replay-protection counter to user_totp
    await _safe_execute(conn, "ALTER TABLE user_totp ADD COLUMN last_totp_counter BIGINT")

    # Migration: Add challenge_id for pre-auth token client binding (HttpOnly cookie)
    await _safe_execute(conn, "ALTER TABLE auth_ephemeral_tokens ADD COLUMN challenge_id VARCHAR(128)")

    # Migration: Add auto_link_existing_accounts column to oidc_providers (M-4)
    # Postgres rejects `DEFAULT 0` for BOOLEAN columns.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE oidc_providers ADD COLUMN auto_link_existing_accounts BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(
            conn, "ALTER TABLE oidc_providers ADD COLUMN auto_link_existing_accounts BOOLEAN DEFAULT false"
        )

    # Migration: Azure Entra ID support — configurable email claim and verification requirement
    await _safe_execute(conn, "ALTER TABLE oidc_providers ADD COLUMN email_claim VARCHAR(64) DEFAULT 'email'")
    # Postgres rejects `DEFAULT 1` for BOOLEAN columns.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE oidc_providers ADD COLUMN require_email_verified BOOLEAN DEFAULT 1")
    else:
        await _safe_execute(conn, "ALTER TABLE oidc_providers ADD COLUMN require_email_verified BOOLEAN DEFAULT true")
    # SEC-1 backfill: reset auto_link only for Fall B (email_claim='email' + require_email_verified=False).
    # Fall C (custom claim) is now allowed to use auto_link — do NOT reset those rows.
    # Runs BEFORE the CHECK constraint below so Fall B rows self-heal rather than failing
    # PostgreSQL's "check constraint is violated by some row" on ADD CONSTRAINT.
    # On fresh installs the column defaults guarantee this UPDATE matches zero rows.
    # TRUE/FALSE literals are accepted by both SQLite (≥ 3.23) and PostgreSQL — no dialect branch needed.
    try:
        async with conn.begin_nested():
            await conn.execute(
                text(
                    "UPDATE oidc_providers SET auto_link_existing_accounts = FALSE "
                    "WHERE auto_link_existing_accounts = TRUE "
                    "AND email_claim = 'email' AND require_email_verified = FALSE"
                )
            )
    except Exception as exc:
        logger.error(
            "SEC-1 safety backfill FAILED — auto_link_existing_accounts may remain enabled "
            "on providers with unsafe email settings: %s",
            exc,
            exc_info=True,
        )
        raise

    # SEC-1: Add DB-level CHECK constraint for existing PostgreSQL installs.
    # SQLite does not support ALTER TABLE ADD CONSTRAINT — handled by __table_args__ at creation.
    # Runs AFTER the backfill so Fall B rows don't fail constraint validation.
    if not is_sqlite():
        add_constraint = (
            "ALTER TABLE oidc_providers ADD CONSTRAINT ck_auto_link_requires_verified_email_claim "
            "CHECK (auto_link_existing_accounts = FALSE OR email_claim != 'email' OR require_email_verified = TRUE)"
        )
        try:
            # Asked first so an existing constraint costs no ERROR in the server log.
            if not (_is_pg_conn(conn) and await _pg_already_applied(conn, add_constraint)):
                async with conn.begin_nested():
                    await conn.execute(text(add_constraint))
        except (OperationalError, ProgrammingError) as exc:
            # Classified by SQLSTATE, not by message text: a non-English server
            # reports the constraint as already present in its own language (#2949).
            if not _is_already_applied(exc, add_constraint):
                logger.error(
                    "Security constraint migration FAILED — auto_link safety constraint may not be enforced: %s",
                    exc,
                    exc_info=True,
                )
                raise

    # Migration: Update auto_link CHECK constraint formula (existing installs).
    # Existing PostgreSQL installs that ran the ADD CONSTRAINT above with the old formula
    # (or a previous version of this code) need an explicit DROP + ADD to update it.
    # For SQLite, the table is recreated with the new constraint formula if the old formula
    # is still present in sqlite_master (SQLite cannot ALTER TABLE DROP/ADD CONSTRAINT).
    await _migrate_update_auto_link_constraint(conn)

    # Migration: Add default_group_id to oidc_providers.
    # Must run AFTER _migrate_update_auto_link_constraint to avoid being dropped during
    # the SQLite table recreation that function performs on stale-formula databases.
    await _safe_execute(
        conn,
        "ALTER TABLE oidc_providers ADD COLUMN default_group_id INTEGER REFERENCES groups(id) ON DELETE SET NULL",
    )

    # Migration: Add cached-icon columns to oidc_providers (#1333).
    # SPA's strict CSP (img-src 'self' data: blob:) blocks hotlinking external
    # icon hosts, so we proxy them: admin sets icon_url, backend fetches and
    # caches the bytes here, the SPA renders <img src="/api/v1/auth/oidc/providers/{id}/icon">.
    # Must run AFTER _migrate_update_auto_link_constraint for the same reason as
    # default_group_id above (SQLite table recreation drops unknown columns).
    # Dialect-conditional type: BLOB on SQLite, BYTEA on PostgreSQL.
    _blob_type = "BLOB" if is_sqlite() else "BYTEA"
    await _safe_execute(conn, f"ALTER TABLE oidc_providers ADD COLUMN icon_data {_blob_type}")
    await _safe_execute(conn, "ALTER TABLE oidc_providers ADD COLUMN icon_content_type VARCHAR(20)")
    await _safe_execute(conn, "ALTER TABLE oidc_providers ADD COLUMN icon_etag VARCHAR(64)")

    # PostgreSQL-only: enforce the all-or-nothing triplet at the DB layer.
    # SQLite cannot ADD CONSTRAINT to an existing table — fresh SQLite
    # installs get the CHECK via metadata.create_all (model __table_args__);
    # stale SQLite installs rely on the application layer, same trade-off
    # as the default_group_id FK ON DELETE SET NULL above.
    if not is_sqlite():
        await _safe_execute(
            conn,
            "ALTER TABLE oidc_providers ADD CONSTRAINT ck_oidc_icon_triplet_co_null "
            "CHECK ((icon_data IS NULL) = (icon_content_type IS NULL) "
            "AND (icon_content_type IS NULL) = (icon_etag IS NULL))",
        )

    # Migration: Add password_changed_at to users (M-R7-B)
    # Tracks the last time a user's password was changed/reset.  JWTs whose iat
    # predates this timestamp are rejected in all six auth validation paths.
    # R4 fix: TIMESTAMP is accepted by both SQLite and PostgreSQL; DATETIME
    # is rejected by Postgres ("type 'datetime' does not exist"), which made
    # _safe_execute swallow the error and leave existing Postgres installs
    # without the column — causing UndefinedColumnError on every User query.
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN password_changed_at TIMESTAMP")

    # Migration: Back-fill password_changed_at = created_at for existing users (I2).
    # Users who never changed their password would have NULL here, meaning old
    # tokens could never be invalidated via the freshness check.  Setting it to
    # created_at is conservative: any token issued before the account was created
    # is always invalid, so this is a safe lower bound.
    async with conn.begin_nested():
        await conn.execute(text("UPDATE users SET password_changed_at = created_at WHERE password_changed_at IS NULL"))

    # Migration: Provenance columns on library_files for MakerWorld imports.
    # source_url is indexed so "already imported" dedupe lookups stay O(log N)
    # as the library grows.
    await _safe_execute(conn, "ALTER TABLE library_files ADD COLUMN source_type VARCHAR(32)")
    await _safe_execute(conn, "ALTER TABLE library_files ADD COLUMN source_url VARCHAR(512)")
    await _safe_execute(
        conn,
        "CREATE INDEX IF NOT EXISTS ix_library_files_source_url ON library_files(source_url)",
    )

    # Migration: Cache metadata title on pending uploads (#1152 follow-up).
    # Without this column the review card always shows the FTP filename while
    # the eventual archive's print_name comes from the 3MF metadata title,
    # creating a confusing review→archive name mismatch. Captured at upload
    # time so /pending-uploads/ list calls don't have to reopen each 3MF.
    await _safe_execute(
        conn,
        "ALTER TABLE pending_uploads ADD COLUMN metadata_print_name VARCHAR(255)",
    )

    # Migration: Per-user API key ownership + cloud-access scope (#1182).
    # user_id is nullable so legacy keys (created before #1182) survive the
    # migration; cloud routes reject calls from keys without an owner so the
    # operator is forced to recreate them. ON DELETE CASCADE so deleting a user
    # takes their keys with them — orphan keys must never authenticate.
    # SQLite ignores REFERENCES on ADD COLUMN (not enforced but not an error);
    # PostgreSQL enforces the FK from this point forward. Indexed for the
    # auth-gate's owner→keys lookup that runs on every API-keyed request.
    await _safe_execute(
        conn,
        "ALTER TABLE api_keys ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE",
    )
    await _safe_execute(
        conn,
        "CREATE INDEX IF NOT EXISTS ix_api_keys_user_id ON api_keys(user_id)",
    )
    # ``DEFAULT 0`` works on SQLite (boolean is just integer-coerced) but
    # asyncpg's strict type-check rejects it: "column is of type boolean but
    # default expression is of type integer". Use ``DEFAULT FALSE`` so both
    # dialects accept the same statement — same pattern as the print_queue
    # gcode_injection migration above.
    await _safe_execute(
        conn,
        "ALTER TABLE api_keys ADD COLUMN can_access_cloud BOOLEAN DEFAULT FALSE",
    )
    # Narrowly-scoped settings-write toggle for the dynamic-tariff push case
    # documented in wiki/features/energy.md (#1356). Defaults FALSE so existing
    # keys never silently gain settings-write capability on upgrade.
    await _safe_execute(
        conn,
        "ALTER TABLE api_keys ADD COLUMN can_update_energy_cost BOOLEAN DEFAULT FALSE",
    )

    # GHSA-r2qv-8222-hqg3 (CVE-2026-pending, CVSS 9.9): split file-management out
    # of the implicit "any API key" grant into an explicit scope flag. The
    # allowlist-based ``_check_apikey_permissions`` (see ``core/auth.py``) routes
    # LIBRARY_UPLOAD / LIBRARY_UPDATE_OWN / LIBRARY_DELETE_OWN / MAKERWORLD_IMPORT
    # through this flag. DEFAULT TRUE matches the existing "queue + read" trust
    # baseline; backfill mirrors can_queue so a key the user previously created as
    # "queue-only" retains the file-upload step its queue workflow already used,
    # while a hardened "read-only" key (can_queue=False) does not silently gain a
    # new write capability on upgrade. Backfill is gated on column non-existence
    # so user-edited values are never overwritten on subsequent startup.
    column_existed = await _api_keys_column_exists(conn, "can_manage_library")
    await _safe_execute(
        conn,
        "ALTER TABLE api_keys ADD COLUMN can_manage_library BOOLEAN DEFAULT TRUE",
    )
    if not column_existed:
        async with conn.begin_nested():
            await conn.execute(text("UPDATE api_keys SET can_manage_library = can_queue"))

    # Same shape: SpoolBuddy NFC/scale/system endpoints plus manual inventory
    # writes split out of the implicit "any API key" grant. Backfill mirrors
    # ``can_queue`` so the bundled SpoolBuddy kiosk key (created via the CLI
    # with can_queue=False) does NOT silently gain inventory writes — but
    # the CLI override sets the new flag True explicitly, since the kiosk
    # itself is the legitimate writer (see ``cli.py``).
    column_existed = await _api_keys_column_exists(conn, "can_manage_inventory")
    await _safe_execute(
        conn,
        "ALTER TABLE api_keys ADD COLUMN can_manage_inventory BOOLEAN DEFAULT TRUE",
    )
    if not column_existed:
        async with conn.begin_nested():
            await conn.execute(text("UPDATE api_keys SET can_manage_inventory = can_queue"))

    # #1832 follow-up: carve maintenance CRUD out of the admin denylist so
    # HA-style automations can log "cleaned nozzle" via API key. Distinct
    # from the two backfills above: MAINTENANCE_CREATE / _UPDATE / _DELETE
    # were EXPLICITLY denied for every API key under the pre-migration model
    # (they were on ``_APIKEY_DENIED_PERMISSIONS``), so no existing
    # integration relies on them. Column default TRUE matches the "safe,
    # on-by-default" pattern for keys created via the UI going forward;
    # existing rows backfill to FALSE so the upgrade path does not silently
    # widen scope for keys created before this flag existed. Users opt in
    # via Settings → API Keys per key.
    column_existed = await _api_keys_column_exists(conn, "can_manage_maintenance")
    await _safe_execute(
        conn,
        "ALTER TABLE api_keys ADD COLUMN can_manage_maintenance BOOLEAN DEFAULT TRUE",
    )
    if not column_existed:
        async with conn.begin_nested():
            await conn.execute(text("UPDATE api_keys SET can_manage_maintenance = FALSE"))

    # #1888: carve archive CRUD (create/update/delete — NOT purge) out of the
    # admin denylist so automations can prune old prints via API key. Same
    # shape and reasoning as can_manage_maintenance above: ARCHIVES_CREATE /
    # _UPDATE_* / _DELETE_* were EXPLICITLY denied for every API key under the
    # pre-migration model (they were on ``_APIKEY_DENIED_PERMISSIONS``), so no
    # existing integration relies on them. Column default TRUE for keys created
    # via the UI going forward; existing rows backfill to FALSE so the upgrade
    # path does not silently widen scope for keys created before this flag
    # existed. Users opt in via Settings → API Keys per key. BOOLEAN is valid
    # on both SQLite and Postgres, so no dialect branch is needed.
    column_existed = await _api_keys_column_exists(conn, "can_manage_archives")
    await _safe_execute(
        conn,
        "ALTER TABLE api_keys ADD COLUMN can_manage_archives BOOLEAN DEFAULT TRUE",
    )
    if not column_existed:
        async with conn.begin_nested():
            await conn.execute(text("UPDATE api_keys SET can_manage_archives = FALSE"))

    # #1893: carve project CRUD + membership (create/update/delete, add-archives)
    # out of the admin denylist so automations can manage projects via API key.
    # Identical shape and reasoning to can_manage_archives above: PROJECTS_CREATE
    # / _UPDATE / _DELETE were EXPLICITLY denied for every API key under the
    # pre-migration model (they were on ``_APIKEY_DENIED_PERMISSIONS``), so no
    # existing integration relies on them. Column default TRUE for keys created
    # via the UI going forward; existing rows backfill to FALSE so the upgrade
    # path does not silently widen scope for keys created before this flag
    # existed. Users opt in via Settings → API Keys per key. BOOLEAN is valid on
    # both SQLite and Postgres, so no dialect branch is needed.
    column_existed = await _api_keys_column_exists(conn, "can_manage_projects")
    await _safe_execute(
        conn,
        "ALTER TABLE api_keys ADD COLUMN can_manage_projects BOOLEAN DEFAULT TRUE",
    )
    if not column_existed:
        async with conn.begin_nested():
            await conn.execute(text("UPDATE api_keys SET can_manage_projects = FALSE"))

    # Migration: Soft-delete column for trash bin (Issue #1008). Indexed so the
    # sweeper's "SELECT ... WHERE deleted_at < cutoff" and the trash list's
    # "WHERE deleted_at IS NOT NULL" stay cheap as the table grows.
    #
    # ``DATETIME`` is a SQLite-only type alias — PostgreSQL rejects it as
    # invalid syntax, _safe_execute swallows the error, and the column is
    # never added (breaking every query that references it). Emit
    # dialect-appropriate SQL so both backends get the column.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE library_files ADD COLUMN deleted_at DATETIME")
    else:
        await _safe_execute(conn, "ALTER TABLE library_files ADD COLUMN deleted_at TIMESTAMP")
    await _safe_execute(
        conn,
        "CREATE INDEX IF NOT EXISTS ix_library_files_deleted_at ON library_files(deleted_at)",
    )

    # Legacy SQLite installs created `settings` without a UNIQUE constraint on `key`,
    # so `INSERT OR IGNORE` below silently degrades to a plain INSERT and dupes rows on
    # every restart. Dedupe (keep lowest id per key) and add the missing unique index
    # before seeding. Safe/idempotent on both dialects — fresh installs already have
    # no dupes and `create_all` already emits the index.
    async with conn.begin_nested():
        await conn.execute(text("DELETE FROM settings WHERE id NOT IN (SELECT MIN(id) FROM settings GROUP BY key)"))
    await _safe_execute(conn, "CREATE UNIQUE INDEX IF NOT EXISTS ix_settings_key ON settings(key)")

    # Migration: Normalise provider_email to lowercase (SEC-3).
    # Required for Entra ID where UPN/email claims may arrive in mixed case.
    # LOWER() is supported by both SQLite and PostgreSQL; the UPDATE is idempotent.
    # Executed directly (not via _safe_execute) so any column-reference failure
    # is always fatal and never silently swallowed.
    async with conn.begin_nested():
        await conn.execute(
            text(
                "UPDATE user_oidc_links SET provider_email = LOWER(provider_email) "
                "WHERE provider_email IS NOT NULL AND provider_email != LOWER(provider_email)"
            )
        )

    # Migration: Create spoolman_slot_assignments table for local AMS-slot→Spoolman-spool mapping.
    # Replaces the pattern of writing spool.location in Spoolman (which polluted the
    # user-editable storage_location field in the UI).
    # ck_ams_id_range formula was widened in #1274 to admit AMS-HT (ams_id 128-191),
    # and for the H3C's AMS 3H and the P3C's AMS 3P (as models.spoolman_slot_assignment).
    await _safe_execute(
        conn,
        """
        CREATE TABLE IF NOT EXISTS spoolman_slot_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            printer_id INTEGER NOT NULL REFERENCES printers(id) ON DELETE CASCADE,
            ams_id INTEGER NOT NULL,
            tray_id INTEGER NOT NULL,
            spoolman_spool_id INTEGER NOT NULL,
            assigned_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_slot_assignment UNIQUE(printer_id, ams_id, tray_id),
            CONSTRAINT ck_ams_id_range CHECK ((ams_id >= 0 AND ams_id <= 7) OR ams_id IN (32, 33) OR (ams_id >= 128 AND ams_id <= 191) OR ams_id = 255),
            CONSTRAINT ck_tray_id_range CHECK (tray_id >= 0 AND (tray_id <= 3 OR (ams_id IN (32, 33, 255) AND tray_id <= 8)))
        )
        """
        if is_sqlite()
        else """
        CREATE TABLE IF NOT EXISTS spoolman_slot_assignments (
            id SERIAL PRIMARY KEY,
            printer_id INTEGER NOT NULL REFERENCES printers(id) ON DELETE CASCADE,
            ams_id INTEGER NOT NULL,
            tray_id INTEGER NOT NULL,
            spoolman_spool_id INTEGER NOT NULL,
            assigned_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_slot_assignment UNIQUE(printer_id, ams_id, tray_id),
            CONSTRAINT ck_ams_id_range CHECK ((ams_id >= 0 AND ams_id <= 7) OR ams_id IN (32, 33) OR (ams_id >= 128 AND ams_id <= 191) OR ams_id = 255),
            CONSTRAINT ck_tray_id_range CHECK (tray_id >= 0 AND (tray_id <= 3 OR (ams_id IN (32, 33, 255) AND tray_id <= 8)))
        )
        """,
    )
    await _safe_execute(
        conn,
        "CREATE INDEX IF NOT EXISTS ix_slot_assignment_spool ON spoolman_slot_assignments (spoolman_spool_id)",
    )

    # Migration: widen ck_ams_id_range on spoolman_slot_assignments to allow
    # AMS-HT ids (128-191) and the H3C's AMS 3H (32, nine slots). Existing
    # installs carry a stale formula which rejects such slot links.
    await _migrate_widen_spoolman_slot_ams_id_range(conn)

    # Migration: Create spoolman_k_profile table for K-value calibration profiles linked to Spoolman spools.
    await _safe_execute(
        conn,
        """
        CREATE TABLE IF NOT EXISTS spoolman_k_profile (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            spoolman_spool_id INTEGER NOT NULL,
            printer_id INTEGER NOT NULL REFERENCES printers(id) ON DELETE CASCADE,
            extruder INTEGER NOT NULL DEFAULT 0 CHECK (extruder >= 0 AND extruder <= 1),
            nozzle_diameter VARCHAR(10) NOT NULL DEFAULT '0.4',
            nozzle_type VARCHAR(50),
            k_value REAL NOT NULL,
            name VARCHAR(100),
            cali_idx INTEGER,
            setting_id VARCHAR(50),
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_spoolman_k_profile UNIQUE(spoolman_spool_id, printer_id, extruder, nozzle_diameter)
        )
        """
        if is_sqlite()
        else """
        CREATE TABLE IF NOT EXISTS spoolman_k_profile (
            id SERIAL PRIMARY KEY,
            spoolman_spool_id INTEGER NOT NULL,
            printer_id INTEGER NOT NULL REFERENCES printers(id) ON DELETE CASCADE,
            extruder INTEGER NOT NULL DEFAULT 0 CHECK (extruder >= 0 AND extruder <= 1),
            nozzle_diameter VARCHAR(10) NOT NULL DEFAULT '0.4',
            nozzle_type VARCHAR(50),
            k_value DOUBLE PRECISION NOT NULL,
            name VARCHAR(100),
            cali_idx INTEGER,
            setting_id VARCHAR(50),
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_spoolman_k_profile UNIQUE(spoolman_spool_id, printer_id, extruder, nozzle_diameter)
        )
        """,
    )
    await _safe_execute(
        conn,
        "CREATE INDEX IF NOT EXISTS ix_spoolman_k_profile_spool ON spoolman_k_profile (spoolman_spool_id)",
    )

    # Migration: the rack hotend a stored K profile is for (#3828). An H3C or
    # P3C files each calibration under one rack nozzle; NULL matches any.
    for _k_table in ("spool_k_profile", "spoolman_k_profile", "filament_profile_default_k_profile"):
        await _safe_execute(conn, f"ALTER TABLE {_k_table} ADD COLUMN nozzle_pos INTEGER")

    # Migration: Add provider column to github_backup_config for multi-provider support
    await _safe_execute(conn, "ALTER TABLE github_backup_config ADD COLUMN provider VARCHAR(30) DEFAULT 'github'")

    # Migration: Add allow_insecure_http column to github_backup_config for self-hosted HTTP instances
    await _safe_execute(conn, "ALTER TABLE github_backup_config ADD COLUMN allow_insecure_http BOOLEAN DEFAULT FALSE")

    # Seed default settings keys that must exist on fresh install
    default_settings = [
        ("advanced_auth_enabled", "false"),
        ("smtp_auth_enabled", "true"),
    ]
    for key, value in default_settings:
        try:
            if is_sqlite():
                await conn.execute(
                    text("INSERT OR IGNORE INTO settings (key, value) VALUES (:key, :value)"),
                    {"key": key, "value": value},
                )
            else:
                await conn.execute(
                    text("INSERT INTO settings (key, value) VALUES (:key, :value) ON CONFLICT (key) DO NOTHING"),
                    {"key": key, "value": value},
                )
        except (OperationalError, ProgrammingError):
            pass

    # Migration: Create filament_sku_settings table for reorder forecasting
    if is_sqlite():
        await _safe_execute(
            conn,
            """CREATE TABLE IF NOT EXISTS filament_sku_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                material VARCHAR(50) NOT NULL,
                subtype VARCHAR(50),
                brand VARCHAR(100),
                lead_time_days INTEGER NOT NULL DEFAULT 0,
                safety_margin_value INTEGER NOT NULL DEFAULT 14,
                safety_margin_unit VARCHAR(10) NOT NULL DEFAULT 'days',
                color_name VARCHAR(100),
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (material, subtype, brand, color_name)
            )""",
        )
        async with conn.begin_nested():
            await conn.execute(text("UPDATE filament_sku_settings SET lead_time_days = 0 WHERE lead_time_days = 7"))
        await _safe_execute(
            conn, "ALTER TABLE filament_sku_settings ADD COLUMN safety_margin_value INTEGER NOT NULL DEFAULT 14"
        )
        await _safe_execute(
            conn, "ALTER TABLE filament_sku_settings ADD COLUMN safety_margin_unit VARCHAR(10) NOT NULL DEFAULT 'days'"
        )
        await _safe_execute(
            conn, "ALTER TABLE filament_sku_settings ADD COLUMN alerts_snoozed BOOLEAN NOT NULL DEFAULT 0"
        )
        # Migration: add color_name to filament_sku_settings so forecasts
        # distinguish colours within a SKU. The matching ALTER for
        # filament_shopping_list runs AFTER that table's CREATE below — on
        # fresh installs the table doesn't exist yet at this point and
        # _safe_execute does not swallow "no such table".
        await _safe_execute(conn, "ALTER TABLE filament_sku_settings ADD COLUMN color_name VARCHAR(100)")
        # Backfill and drop legacy safety_margin_days column — SQLite requires a table rebuild.
        # Only run if the stale column still exists.
        cols_result = await conn.execute(text("PRAGMA table_info(filament_sku_settings)"))
        col_names = [row[1] for row in cols_result.fetchall()]
        if "safety_margin_days" in col_names:
            async with conn.begin_nested():
                # Defensive: a previous startup may have crashed mid-rebuild leaving
                # filament_sku_settings_new behind, which would break the CREATE below.
                await conn.execute(text("DROP TABLE IF EXISTS filament_sku_settings_new"))
                await conn.execute(
                    text(
                        "UPDATE filament_sku_settings SET safety_margin_value = safety_margin_days "
                        "WHERE safety_margin_value = 14 AND safety_margin_days != 14"
                    )
                )
                await conn.execute(
                    text(
                        """CREATE TABLE filament_sku_settings_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        material VARCHAR(50) NOT NULL,
                        subtype VARCHAR(50),
                        brand VARCHAR(100),
                        color_name VARCHAR(100),
                        lead_time_days INTEGER NOT NULL DEFAULT 0,
                        safety_margin_value INTEGER NOT NULL DEFAULT 14,
                        safety_margin_unit VARCHAR(10) NOT NULL DEFAULT 'days',
                        alerts_snoozed BOOLEAN NOT NULL DEFAULT 0,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE (material, subtype, brand, color_name)
                    )"""
                    )
                )
                await conn.execute(
                    text(
                        """INSERT INTO filament_sku_settings_new
                        (id, material, subtype, brand, color_name, lead_time_days, safety_margin_value,
                         safety_margin_unit, alerts_snoozed, created_at, updated_at)
                       SELECT id, material, subtype, brand, color_name, lead_time_days, safety_margin_value,
                              safety_margin_unit, COALESCE(alerts_snoozed, 0), created_at, updated_at
                       FROM filament_sku_settings"""
                    )
                )
                await conn.execute(text("DROP TABLE filament_sku_settings"))
                await conn.execute(text("ALTER TABLE filament_sku_settings_new RENAME TO filament_sku_settings"))
        # Widen the unique key to include color_name on pre-existing tables. The
        # auto-created UNIQUE index still covers only (material, subtype, brand)
        # after the ADD COLUMN above, so rebuild the table to refresh it (#forecast
        # -color-grouping). Detected by inspecting the index columns; skipped once
        # color_name is already part of the key.
        idx_rows = await conn.execute(text("PRAGMA index_list(filament_sku_settings)"))
        needs_uq_rebuild = False
        for idx in idx_rows.fetchall():
            if idx[3] != "u":  # origin col: 'u' = UNIQUE constraint, 'c' = CREATE INDEX, 'pk' = primary key
                continue
            info = await conn.execute(text(f"PRAGMA index_info({idx[1]})"))
            cols = {row[2] for row in info.fetchall()}
            if "material" in cols and "color_name" not in cols:
                needs_uq_rebuild = True
                break
        if needs_uq_rebuild:
            async with conn.begin_nested():
                await conn.execute(text("DROP TABLE IF EXISTS filament_sku_settings_uqfix"))
                await conn.execute(
                    text(
                        """CREATE TABLE filament_sku_settings_uqfix (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        material VARCHAR(50) NOT NULL,
                        subtype VARCHAR(50),
                        brand VARCHAR(100),
                        color_name VARCHAR(100),
                        lead_time_days INTEGER NOT NULL DEFAULT 0,
                        safety_margin_value INTEGER NOT NULL DEFAULT 14,
                        safety_margin_unit VARCHAR(10) NOT NULL DEFAULT 'days',
                        alerts_snoozed BOOLEAN NOT NULL DEFAULT 0,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE (material, subtype, brand, color_name)
                    )"""
                    )
                )
                await conn.execute(
                    text(
                        """INSERT INTO filament_sku_settings_uqfix
                        (id, material, subtype, brand, color_name, lead_time_days, safety_margin_value,
                         safety_margin_unit, alerts_snoozed, created_at, updated_at)
                       SELECT id, material, subtype, brand, color_name, lead_time_days, safety_margin_value,
                              safety_margin_unit, COALESCE(alerts_snoozed, 0), created_at, updated_at
                       FROM filament_sku_settings"""
                    )
                )
                await conn.execute(text("DROP TABLE filament_sku_settings"))
                await conn.execute(text("ALTER TABLE filament_sku_settings_uqfix RENAME TO filament_sku_settings"))
        await _safe_execute(
            conn,
            """CREATE TABLE IF NOT EXISTS filament_shopping_list (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                material VARCHAR(50) NOT NULL,
                subtype VARCHAR(50),
                brand VARCHAR(100),
                color_name VARCHAR(100),
                quantity_spools INTEGER NOT NULL DEFAULT 1,
                note VARCHAR(500),
                status VARCHAR(20) NOT NULL DEFAULT 'pending',
                purchased_at DATETIME,
                added_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )""",
        )
        # Backfill color_name on pre-#1814 upgrades — the CREATE above already
        # has it for fresh installs; the ALTER is the upgrade path. "duplicate
        # column name" is swallowed by _safe_execute, so re-runs are no-ops.
        await _safe_execute(conn, "ALTER TABLE filament_shopping_list ADD COLUMN color_name VARCHAR(100)")
        # SQLite has no implicit updated_at trigger — add one so the column stays current.
        await _safe_execute(
            conn,
            """CREATE TRIGGER IF NOT EXISTS trg_filament_sku_settings_updated_at
               AFTER UPDATE ON filament_sku_settings FOR EACH ROW
               BEGIN
                 UPDATE filament_sku_settings SET updated_at = CURRENT_TIMESTAMP WHERE id = OLD.id;
               END""",
        )
    else:
        await _safe_execute(
            conn,
            """CREATE TABLE IF NOT EXISTS filament_sku_settings (
                id SERIAL PRIMARY KEY,
                material VARCHAR(50) NOT NULL,
                subtype VARCHAR(50),
                brand VARCHAR(100),
                lead_time_days INTEGER NOT NULL DEFAULT 0,
                safety_margin_value INTEGER NOT NULL DEFAULT 14,
                safety_margin_unit VARCHAR(10) NOT NULL DEFAULT 'days',
                color_name VARCHAR(100),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (material, subtype, brand, color_name)
            )""",
        )
        async with conn.begin_nested():
            await conn.execute(text("UPDATE filament_sku_settings SET lead_time_days = 0 WHERE lead_time_days = 7"))
        await _safe_execute(
            conn,
            "ALTER TABLE filament_sku_settings ADD COLUMN IF NOT EXISTS safety_margin_value INTEGER NOT NULL DEFAULT 14",
        )
        await _safe_execute(
            conn,
            "ALTER TABLE filament_sku_settings ADD COLUMN IF NOT EXISTS safety_margin_unit VARCHAR(10) NOT NULL DEFAULT 'days'",
        )
        await _safe_execute(
            conn,
            "ALTER TABLE filament_sku_settings ADD COLUMN IF NOT EXISTS alerts_snoozed BOOLEAN NOT NULL DEFAULT FALSE",
        )
        # Migration: add color_name to filament_sku_settings and widen the
        # unique key to include it so forecasts distinguish colours within a
        # SKU (#forecast-color-grouping). The matching ALTER for
        # filament_shopping_list runs AFTER that table's CREATE below — on
        # fresh installs the table doesn't exist yet at this point.
        await _safe_execute(conn, "ALTER TABLE filament_sku_settings ADD COLUMN IF NOT EXISTS color_name VARCHAR(100)")
        # Widen UNIQUE (material, subtype, brand) → (material, subtype, brand, color_name).
        # The original constraint was declared with name="uq_filament_sku" in the
        # model, so we drop/re-add by that name. Gated on a pg_constraint lookup so
        # the rebuild only runs when color_name is missing from the key — without
        # the gate, every startup would take an ACCESS EXCLUSIVE lock on the table
        # and churn the constraint.
        uq_check = await conn.execute(
            text(
                "SELECT 1 FROM pg_constraint c "
                "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) "
                "WHERE c.conname = 'uq_filament_sku' AND a.attname = 'color_name' LIMIT 1"
            )
        )
        if uq_check.scalar_one_or_none() is None:
            await _safe_execute(
                conn,
                "ALTER TABLE filament_sku_settings DROP CONSTRAINT IF EXISTS uq_filament_sku",
            )
            await _safe_execute(
                conn,
                "ALTER TABLE filament_sku_settings ADD CONSTRAINT uq_filament_sku "
                "UNIQUE (material, subtype, brand, color_name)",
            )
        # Only backfill from safety_margin_days if that column still exists (PostgreSQL).
        col_check = await conn.execute(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'filament_sku_settings' AND column_name = 'safety_margin_days'"
            )
        )
        if col_check.fetchone():
            async with conn.begin_nested():
                await conn.execute(
                    text(
                        "UPDATE filament_sku_settings SET safety_margin_value = safety_margin_days "
                        "WHERE safety_margin_value = 14 AND safety_margin_days != 14"
                    )
                )
        await _safe_execute(
            conn,
            """CREATE TABLE IF NOT EXISTS filament_shopping_list (
                id SERIAL PRIMARY KEY,
                material VARCHAR(50) NOT NULL,
                subtype VARCHAR(50),
                brand VARCHAR(100),
                color_name VARCHAR(100),
                quantity_spools INTEGER NOT NULL DEFAULT 1,
                note VARCHAR(500),
                status VARCHAR(20) NOT NULL DEFAULT 'pending',
                purchased_at TIMESTAMP,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
        )
        await _safe_execute(
            conn,
            "ALTER TABLE filament_shopping_list ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'pending'",
        )
        await _safe_execute(conn, "ALTER TABLE filament_shopping_list ADD COLUMN IF NOT EXISTS purchased_at TIMESTAMP")
        # Backfill color_name on pre-#1814 upgrades — the CREATE above already
        # has it for fresh installs; the ALTER is the upgrade path.
        await _safe_execute(conn, "ALTER TABLE filament_shopping_list ADD COLUMN IF NOT EXISTS color_name VARCHAR(100)")

    # Migration: Add inventory stock alert columns to notification_providers.
    # Postgres rejects `DEFAULT 0` for BOOLEAN columns.
    if is_sqlite():
        await _safe_execute(
            conn, "ALTER TABLE notification_providers ADD COLUMN on_stock_reorder_alert BOOLEAN DEFAULT 0"
        )
        await _safe_execute(
            conn, "ALTER TABLE notification_providers ADD COLUMN on_stock_break_alert BOOLEAN DEFAULT 0"
        )
    else:
        await _safe_execute(
            conn, "ALTER TABLE notification_providers ADD COLUMN on_stock_reorder_alert BOOLEAN DEFAULT false"
        )
        await _safe_execute(
            conn, "ALTER TABLE notification_providers ADD COLUMN on_stock_break_alert BOOLEAN DEFAULT false"
        )

    # Backfill the two flags above. The DEFAULT on those ALTERs only reaches
    # existing rows when the ALTER is the statement that adds the column -- and
    # on an install whose notification_providers table was (re)created from
    # Base.metadata, create_all() had already added them by the time migrations
    # ran, so _safe_execute swallowed the ALTER as a duplicate column and every
    # pre-existing row kept NULL. Harmless while nothing read the flags; a 500
    # on the whole provider list once #2827 declared them on the response
    # schema, because pydantic will not accept None for a bool.
    #
    # false matches both the intent of the DEFAULT above and the behaviour the
    # rows already have: _get_providers_for_event filters on `.is_(True)`, so a
    # NULL flag never sent anything. Idempotent -- the WHERE matches nothing on
    # the second run.
    async with conn.begin_nested():
        stock_backfill = await conn.execute(
            text(
                "UPDATE notification_providers SET on_stock_reorder_alert = :off WHERE on_stock_reorder_alert IS NULL"
            ),
            {"off": False},
        )
        stock_backfill_break = await conn.execute(
            text("UPDATE notification_providers SET on_stock_break_alert = :off WHERE on_stock_break_alert IS NULL"),
            {"off": False},
        )
    repaired = (stock_backfill.rowcount or 0) + (stock_backfill_break.rowcount or 0)
    if repaired:
        logger.info("Backfilled %s NULL inventory stock alert flag(s) on notification_providers", repaired)

    # Migration: Heal orphan auth-related rows left behind by user-delete
    # on SQLite. user_oidc_links, user_totp, user_otp_codes (introduced in
    # PR #933) and long_lived_tokens (PR #1108) all declare ON DELETE
    # CASCADE on user_id — both predate the explicit APIKey-cleanup
    # pattern in PR #1182. PostgreSQL enforces the cascade, but SQLite
    # ships with FK enforcement off, so rows pointing to a deleted user
    # persisted — blocking SSO re-login (the OIDC callback finds the
    # orphan link, fails to resolve the missing user, and falls through
    # to "account_inactive" instead of triggering auto_create), leaking
    # MFA secrets, and leaving camera-stream tokens whose secret_hash is
    # still verify()-able by lookup_prefix. See issue #1285 (#1295 review
    # extended the cleanup to long_lived_tokens). This migration is a
    # no-op on PostgreSQL and idempotent on SQLite.
    async with conn.begin_nested():
        oidc_result = await conn.execute(
            text("DELETE FROM user_oidc_links WHERE user_id NOT IN (SELECT id FROM users)")
        )
        totp_result = await conn.execute(text("DELETE FROM user_totp WHERE user_id NOT IN (SELECT id FROM users)"))
        otp_result = await conn.execute(text("DELETE FROM user_otp_codes WHERE user_id NOT IN (SELECT id FROM users)"))
        llt_result = await conn.execute(
            text("DELETE FROM long_lived_tokens WHERE user_id NOT IN (SELECT id FROM users)")
        )
    oidc_n = oidc_result.rowcount or 0
    totp_n = totp_result.rowcount or 0
    otp_n = otp_result.rowcount or 0
    llt_n = llt_result.rowcount or 0
    if oidc_n or totp_n or otp_n or llt_n:
        logger.info(
            "Cleaned up orphan auth rows: %d OIDC links, %d TOTP, %d OTP codes, %d long-lived tokens",
            oidc_n,
            totp_n,
            otp_n,
            llt_n,
        )

    # Migration: extend print_log_entries with archive_id, cost, energy, failure_reason,
    # created_by_id (#1378). Statistics queries shift from PrintArchive to PrintLogEntry
    # so reprints contribute new rows instead of overwriting the source archive's data.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN archive_id INTEGER")
        await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN cost REAL")
        await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN energy_kwh REAL")
        await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN energy_cost REAL")
        await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN failure_reason VARCHAR(100)")
        await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN created_by_id INTEGER")
    else:
        await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN IF NOT EXISTS archive_id INTEGER")
        await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN IF NOT EXISTS cost DOUBLE PRECISION")
        await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN IF NOT EXISTS energy_kwh DOUBLE PRECISION")
        await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN IF NOT EXISTS energy_cost DOUBLE PRECISION")
        await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN IF NOT EXISTS failure_reason VARCHAR(100)")
        await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN IF NOT EXISTS created_by_id INTEGER")
    await _safe_execute(
        conn, "CREATE INDEX IF NOT EXISTS ix_print_log_entries_archive_id ON print_log_entries (archive_id)"
    )

    # Backfill PrintLogEntry → PrintArchive linkage and per-event cost/energy
    # for pre-#1378 rows the column-add migration left NULL (#1390).
    #
    # Without this backfill the user's Quick Stats show Filament Cost = 0 and
    # Time Accuracy empty even though their archives carry both, because:
    #
    #   - the new stats queries SUM PrintLogEntry.cost (NULL for old rows)
    #   - the time-accuracy query JOINs PrintArchive ON archive_id (NULL for
    #     old rows, so old runs get excluded from the average)
    #
    # Pre-#1378, archive.cost / energy_kwh / energy_cost were overwritten by
    # each rerun, so the current archive values represent the *latest* run.
    # Backfilling them onto the latest matching PrintLogEntry per archive
    # reconstructs the pre-fix total exactly (sum across archives stays
    # unchanged), and leaves earlier reprints with NULL cost so they
    # contribute zero — matching the "first/latest writes, rest stay NULL"
    # convention #1378 introduced for new prints.
    #
    # DML, not DDL — use conn.execute() inside a savepoint per _safe_execute's
    # own docstring. SQL is plain ANSI (correlated UPDATE, MAX/GROUP BY/HAVING,
    # CASE in HAVING) and runs unchanged on SQLite + PostgreSQL; verified
    # against postgres:16-alpine + asyncpg.
    #
    # Step 1: link old log entries to their archive via print_name + printer_id.
    # Picks the highest-id matching archive when multiple share the same key
    # (newest archive wins — closest to the log's overwrite-then-leave shape).
    # One-shot: since #1378 a NULL archive_id is a real answer (no archive, or
    # its archive was deleted: ON DELETE SET NULL), and running this on every
    # start linked such runs to whichever archive shares the name.
    from sqlalchemy import text as _text

    link_flag = "_backfill_1390_log_archive_link_done"
    async with conn.begin_nested():
        linked = (
            await conn.execute(_text('SELECT value FROM settings WHERE "key" = :k'), {"k": link_flag})
        ).scalar_one_or_none()
    if linked is None:
        async with conn.begin_nested():
            await conn.execute(
                _text("""
            UPDATE print_log_entries
            SET archive_id = (
                SELECT a.id
                FROM print_archives a
                WHERE a.print_name = print_log_entries.print_name
                  AND (
                      a.printer_id = print_log_entries.printer_id
                      OR (a.printer_id IS NULL AND print_log_entries.printer_id IS NULL)
                  )
                ORDER BY a.id DESC
                LIMIT 1
            )
            WHERE archive_id IS NULL AND print_name IS NOT NULL
            """)
            )
            await conn.execute(
                _text('INSERT INTO settings ("key", value) VALUES (:k, :v)'), {"k": link_flag, "v": "true"}
            )

    # Step 2: backfill cost / energy_kwh / energy_cost onto the latest linked
    # log entry per archive — the row whose creation time best matches the
    # value currently stored on the archive (overwrite-on-reprint semantics
    # under the old design). Only fires for archives where NO log entry has
    # cost set yet, which gives the migration a clean idempotency property:
    # the second pass sees the archive already has a cost-bearing run and
    # leaves the rest of its history NULL (instead of marching up the
    # ID-ordered list of NULL runs on every pass).
    async with conn.begin_nested():
        await conn.execute(
            _text("""
            UPDATE print_log_entries
            SET cost = (SELECT cost FROM print_archives WHERE id = print_log_entries.archive_id),
                energy_kwh = (SELECT energy_kwh FROM print_archives WHERE id = print_log_entries.archive_id),
                energy_cost = (SELECT energy_cost FROM print_archives WHERE id = print_log_entries.archive_id)
            WHERE id IN (
                SELECT MAX(id)
                FROM print_log_entries
                WHERE archive_id IS NOT NULL
                GROUP BY archive_id
                HAVING SUM(CASE WHEN cost IS NOT NULL THEN 1 ELSE 0 END) = 0
            )
            """)
        )

    # Migration: smart_plugs gets per-plug auto-off-after-drying toggle and
    # delay (#1349). Fires whenever any AMS attached to the linked printer
    # finishes a dry cycle. Plain ANSI ALTER TABLE works on both SQLite and
    # Postgres for INTEGER/BOOLEAN with simple defaults.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN auto_off_after_drying BOOLEAN DEFAULT 0")
        await _safe_execute(
            conn, "ALTER TABLE smart_plugs ADD COLUMN off_delay_after_drying_minutes INTEGER DEFAULT 10"
        )
    else:
        await _safe_execute(
            conn,
            "ALTER TABLE smart_plugs ADD COLUMN IF NOT EXISTS auto_off_after_drying BOOLEAN DEFAULT false",
        )
        await _safe_execute(
            conn,
            "ALTER TABLE smart_plugs ADD COLUMN IF NOT EXISTS off_delay_after_drying_minutes INTEGER DEFAULT 10",
        )

    # Migration: Add per-user Orca Cloud credential columns. Mirrors the Bambu
    # Cloud columns but adds refresh_token + expires_at (Supabase PKCE issues
    # short-lived access tokens with rotating refresh tokens), plus three
    # transient PKCE state columns held during the auth handshake. DATETIME
    # is SQLite-only — Postgres uses TIMESTAMP, so the datetime columns are
    # dialect-branched per project convention.
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN orca_cloud_token VARCHAR(2000)")
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN orca_cloud_refresh_token VARCHAR(128)")
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE users ADD COLUMN orca_cloud_expires_at DATETIME")
    else:
        await _safe_execute(conn, "ALTER TABLE users ADD COLUMN IF NOT EXISTS orca_cloud_expires_at TIMESTAMP")
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN orca_cloud_email VARCHAR(255)")
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN orca_cloud_user_id VARCHAR(64)")
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN orca_cloud_pending_verifier VARCHAR(64)")
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN orca_cloud_pending_state VARCHAR(32)")
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE users ADD COLUMN orca_cloud_pending_at DATETIME")
    else:
        await _safe_execute(conn, "ALTER TABLE users ADD COLUMN IF NOT EXISTS orca_cloud_pending_at TIMESTAMP")

    # Migration: per-user 3D Filament Profiles connection (#2981). Its table of
    # spool links is new, so create_all() makes it on every database.
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN threedfp_token VARCHAR(255)")
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN threedfp_email VARCHAR(255)")
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN threedfp_pending_device_code VARCHAR(255)")
    await _safe_execute(conn, "ALTER TABLE users ADD COLUMN threedfp_pending_interval INTEGER")
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE users ADD COLUMN threedfp_pending_at DATETIME")
    else:
        await _safe_execute(conn, "ALTER TABLE users ADD COLUMN IF NOT EXISTS threedfp_pending_at TIMESTAMP")

    # Migration: record when Bambu rejects a stored cloud token. Until now the
    # only state we kept was the token string itself, so a dead credential was
    # indistinguishable from a live one and the UI reported "connected" forever
    # while every cloud call 401'd. DATETIME is SQLite-only — Postgres uses
    # TIMESTAMP, so the column is dialect-branched per project convention.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE users ADD COLUMN cloud_token_invalid_at DATETIME")
    else:
        await _safe_execute(conn, "ALTER TABLE users ADD COLUMN IF NOT EXISTS cloud_token_invalid_at TIMESTAMP")

    # Data migration: drop the embedded 3MF Title (`print_name`) from library
    # file metadata so the FileManager displays the filename, not the title (#1489).
    await _migrate_drop_library_print_name(conn)

    # Data migration: queue items written before #2551 carry every selected plate's
    # filament overrides, so a force-colour plate waits on colours it never prints.
    await _migrate_scope_force_color_overrides_to_plate(conn)

    # Backfill NULL print_archives.created_at — older rows (and rows imported
    # via the SQLite ↔ Postgres cross-DB restore path) can land with NULL
    # because the column was originally created without a DEFAULT clause and
    # server_default=func.now() only fires at table creation, not column
    # population. The list_archives response model requires a datetime, so a
    # single NULL row 500s the whole endpoint (#1732).
    async with conn.begin_nested():
        if is_sqlite():
            await conn.execute(
                text(
                    "UPDATE print_archives "
                    "SET created_at = COALESCE(completed_at, started_at, datetime('now')) "
                    "WHERE created_at IS NULL"
                )
            )
        else:
            await conn.execute(
                text(
                    "UPDATE print_archives "
                    "SET created_at = COALESCE(completed_at, started_at, NOW()) "
                    "WHERE created_at IS NULL"
                )
            )

    # Migration: structured storage locations (#1004). Flat catalog of physical
    # shelves/drawers; spool.location_id FK with storage_location kept denormalized.
    await _safe_execute(
        conn,
        """
        CREATE TABLE IF NOT EXISTS locations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(255) NOT NULL UNIQUE,
            name_key VARCHAR(255),
            identifier VARCHAR(100),
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
        if is_sqlite()
        else """
        CREATE TABLE IF NOT EXISTS locations (
            id SERIAL PRIMARY KEY,
            name VARCHAR(255) NOT NULL UNIQUE,
            name_key VARCHAR(255),
            identifier VARCHAR(100),
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )
    await _safe_execute(conn, "ALTER TABLE locations ADD COLUMN name_key VARCHAR(255)")
    await _safe_execute(conn, "CREATE UNIQUE INDEX IF NOT EXISTS ix_locations_name_key ON locations (name_key)")
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN location_id INTEGER REFERENCES locations(id)")
    await _safe_execute(conn, "CREATE INDEX IF NOT EXISTS ix_spool_location_id ON spool (location_id)")

    # Backfill name_key on legacy rows FIRST. If a pre-existing locations
    # row was manually inserted before this migration ran, its name_key is
    # NULL. The dedup INSERT below would then be silently skipped by
    # UNIQUE(name) (legacy row already has the name), AND the spool-link
    # UPDATE that joins on name_key would miss it. Doing this backfill BEFORE
    # the INSERT keeps the join consistent on both branches of the migration.
    async with conn.begin_nested():
        await conn.execute(
            text(
                """
                UPDATE locations
                SET name_key = LOWER(TRIM(name))
                WHERE name_key IS NULL OR TRIM(name_key) = ''
                """
            )
        )

    # Backfill locations from existing free-text storage_location values.
    # GROUP BY name_key so case variants ("Drybox 1" / "DRYBOX 1") collapse to
    # one row; INSERT OR IGNORE / ON CONFLICT keeps the migration idempotent.
    _location_backfill_sql = (
        """
        INSERT OR IGNORE INTO locations (name, name_key, created_at, updated_at)
        SELECT MIN(TRIM(storage_location)), LOWER(TRIM(storage_location)), CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
        FROM spool
        WHERE TRIM(COALESCE(storage_location, '')) != ''
        GROUP BY LOWER(TRIM(storage_location))
        """
        if is_sqlite()
        else """
        INSERT INTO locations (name, name_key, created_at, updated_at)
        SELECT MIN(TRIM(storage_location)), LOWER(TRIM(storage_location)), CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
        FROM spool
        WHERE TRIM(COALESCE(storage_location, '')) != ''
        GROUP BY LOWER(TRIM(storage_location))
        ON CONFLICT (name_key) DO NOTHING
        """
    )
    async with conn.begin_nested():
        await conn.execute(text(_location_backfill_sql))
        await conn.execute(
            text(
                """
                UPDATE spool
                SET location_id = (
                    SELECT l.id FROM locations l
                    WHERE l.name_key = LOWER(TRIM(spool.storage_location))
                    LIMIT 1
                )
                WHERE TRIM(COALESCE(storage_location, '')) != ''
                  AND location_id IS NULL
                """
            )
        )

    # Sanity check: any spools that still have a free-text storage_location
    # but no location_id link mean a row slipped through the dedup INSERT
    # (most likely a pre-existing manually-inserted locations row with a
    # hostile name shape that the UNIQUE(name) check tripped on). Surface
    # the count so ops can investigate — the user won't see those spools in
    # location-filtered queries until they're manually linked or re-saved.
    orphan_count_row = await conn.execute(
        text("SELECT COUNT(*) FROM spool WHERE TRIM(COALESCE(storage_location, '')) != '' AND location_id IS NULL")
    )
    orphan_count = orphan_count_row.scalar() or 0
    if orphan_count:
        logger.warning(
            "Storage-location migration left %d spool(s) with free-text storage_location "
            "but no location_id link. Re-save those spools or merge the orphaned location "
            "names manually.",
            orphan_count,
        )

    # Migration: Add on_ai_failure_detection column to notification_providers (#1794).
    # Splits Obico AI failure detection out of the multiplexed on_printer_error
    # event so users can subscribe to spaghetti alerts independently of HMS
    # hardware-error alerts. Postgres rejects `DEFAULT 0` for BOOLEAN columns.
    if is_sqlite():
        await _safe_execute(
            conn,
            "ALTER TABLE notification_providers ADD COLUMN on_ai_failure_detection BOOLEAN DEFAULT 0",
        )
    else:
        await _safe_execute(
            conn,
            "ALTER TABLE notification_providers ADD COLUMN on_ai_failure_detection BOOLEAN DEFAULT false",
        )

    # Migration: Add gate_acknowledged column to print_queue (#1818). Cleared
    # by the per-printer "Resume after failure" action so the scheduler's
    # `_check_previous_success` lookback skips this row. Postgres rejects
    # `DEFAULT 0` for BOOLEAN columns.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN gate_acknowledged BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN gate_acknowledged BOOLEAN DEFAULT false")

    # Migration: Add is_autologin column to oidc_providers (#1589). Postgres
    # rejects ``DEFAULT 0`` for BOOLEAN columns.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE oidc_providers ADD COLUMN is_autologin BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(conn, "ALTER TABLE oidc_providers ADD COLUMN is_autologin BOOLEAN DEFAULT false")

    # Migration: Add is_env_managed column to oidc_providers (#2593). Marks the
    # provider upserted from BAMBUDDY_OIDC_* env vars on startup. Postgres
    # rejects ``DEFAULT 0`` for BOOLEAN columns.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE oidc_providers ADD COLUMN is_env_managed BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(conn, "ALTER TABLE oidc_providers ADD COLUMN is_env_managed BOOLEAN DEFAULT false")

    # Migration: Add dispatch_attempts to print_queue (#2555). Counts the times
    # the start-watchdog reverted the row from 'printing' back to 'pending' so a
    # printer that never actually starts stops being retried forever. INTEGER
    # DEFAULT 0 is spelled identically on SQLite and Postgres — no dialect branch.
    # Verified on both dialects: ADD COLUMN ... DEFAULT 0 backfills existing rows,
    # so no separate UPDATE is needed (and _safe_execute is DDL-only — see its
    # docstring). The scheduler reads it as `(item.dispatch_attempts or 0) + 1`
    # regardless, so even a NULL row could not disable the retry cap.
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN dispatch_attempts INTEGER DEFAULT 0")

    # Backfill: copy the selected plate from linked queue rows onto their archives
    # (#2603). Recovers the plate for archives created before print_archives had a
    # plate_id column, wherever the queue row still points at the archive and
    # carries a plate. Runs here — after every print_queue column migration
    # (plate_id, archive_id) — because it reads print_queue.plate_id, which is
    # added far earlier in this function but must exist before this DML runs on a
    # first-ever migration pass. Correlated-subquery form so the DML is identical
    # on SQLite and Postgres; the WHERE plate_id IS NULL guard makes it idempotent
    # and keeps it from clobbering values set on later runs.
    async with conn.begin_nested():
        # Only do any work (and, on SQLite, the FTS rebuild below) when there is
        # actually a plate to recover — so this is a one-off cost on the upgrade
        # boot, not an every-boot tax once every archive is backfilled.
        has_work = (
            await conn.execute(
                text(
                    "SELECT 1 FROM print_archives a "
                    "JOIN print_queue q ON q.archive_id = a.id "
                    "WHERE a.plate_id IS NULL AND q.plate_id IS NOT NULL "
                    "LIMIT 1"
                )
            )
        ).first() is not None
        if has_work:
            # SQLite: print_archives has an external-content FTS index (archive_fts,
            # created above) whose AFTER UPDATE trigger issues an FTS 'delete' for
            # the row. Archives created before that table existed were never indexed
            # (its creation runs no rebuild), and updating an un-indexed row trips
            # "database disk image is malformed". plate_id isn't even an FTS column,
            # so the trigger's re-index is pointless here — but it still fires. Rebuild
            # the index from the content table first so every row is present and the
            # trigger's 'delete' is well-defined. Postgres has no such FTS table.
            if is_sqlite():
                await conn.execute(text("INSERT INTO archive_fts(archive_fts) VALUES('rebuild')"))
            await conn.execute(
                text(
                    "UPDATE print_archives "
                    "SET plate_id = ("
                    "  SELECT pq.plate_id FROM print_queue pq "
                    "  WHERE pq.archive_id = print_archives.id AND pq.plate_id IS NOT NULL "
                    "  LIMIT 1"
                    ") "
                    "WHERE plate_id IS NULL "
                    "AND EXISTS ("
                    "  SELECT 1 FROM print_queue pq "
                    "  WHERE pq.archive_id = print_archives.id AND pq.plate_id IS NOT NULL"
                    ")"
                )
            )

    # Migration: repair completed print-log rows that stored a multi-plate 3MF's
    # whole-file filament instead of the printed plate's (#2614). Runs AFTER the
    # #2603 archive plate_id backfill above so print_archives.plate_id is populated.
    await _migrate_scope_run_filament_to_plate(conn)

    # Backfill: archives written before #2989 have no bed temperature, because
    # the extractor looked for a key BambuStudio never writes. Re-reads the 3MF
    # already on disk. One-shot; see the function for why it is gated.
    await _backfill_archive_bed_temperature(conn)

    # Repair: archives made without their 3MF stored bare hex colours
    # (FF8800FF); repeatable, see the function.
    await _repair_bare_hex_filament_colors(conn)

    # Backfill: library rows typed from the filename alone kept a sliced 3MF
    # named `Foo.3mf` filed as a source-only project (#2993). Re-reads the zip
    # already on disk. One-shot, internal rows only; see the function.
    await _reclassify_sliced_3mf_library_files(conn)
    await _reclassify_unsliced_gcode_3mf_library_files(conn)

    # Migration: Add controls_printer_power to smart_plugs (#2629). Marks
    # whether a plug actually feeds the printer's own power — only then may an
    # auto-off mark the printer offline. Defaults to true so existing plugs
    # keep the previous behaviour; accessory plugs (filter fan, lights) are
    # opted out by the user. BOOLEAN literals differ per dialect (SQLite has
    # no true/false keyword), so the default is dialect-branched.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN controls_printer_power BOOLEAN DEFAULT 1")
    else:
        await _safe_execute(
            conn,
            "ALTER TABLE smart_plugs ADD COLUMN IF NOT EXISTS controls_printer_power BOOLEAN DEFAULT true",
        )

    # Migration: real filesystem mtime for library files/folders (#2680). The
    # folder tree's "sort by recent activity" and the file pane's date sort must
    # track the on-disk mtime (``ls -t``), not Bambuddy's DB ``updated_at`` — for
    # a bulk external scan every row's ``updated_at`` is the same scan instant, so
    # ordering was arbitrary. Nullable; the timestamp type differs by dialect
    # (SQLite DATETIME vs Postgres TIMESTAMP) so an existing-DB upgrade doesn't hit
    # "type datetime does not exist" on Postgres. On a fresh DB create_all() already
    # built the column, so the ALTER is swallowed as already applied.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE library_files ADD COLUMN fs_modified_at DATETIME")
        await _safe_execute(conn, "ALTER TABLE library_folders ADD COLUMN fs_modified_at DATETIME")
    else:
        await _safe_execute(conn, "ALTER TABLE library_files ADD COLUMN fs_modified_at TIMESTAMP")
        await _safe_execute(conn, "ALTER TABLE library_folders ADD COLUMN fs_modified_at TIMESTAMP")

    # Migration: Disambiguate the four ``user_print_*`` notification template
    # names by appending " Email" (#1792). See ``_migrate_rename_user_print_template_names``.
    await _migrate_rename_user_print_template_names(conn)
    await _migrate_clear_bug_report_emails(conn)

    # Migration: per-file print progress inside a project (#1897).
    # - print_archives.library_file_id: which library file a queued run was
    #   dispatched from; nullable. Added without its foreign key (SQLite can't
    #   ADD CONSTRAINT); on PostgreSQL _migrate_add_missing_set_null_fks adds it.
    # - projects.target_sets: optional copies-per-file target. INTEGER is
    #   spelled identically on SQLite and Postgres — no dialect branch.
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN library_file_id INTEGER")
    await _safe_execute(conn, "ALTER TABLE projects ADD COLUMN target_sets INTEGER")

    # Migration: persist the timelapse snapshot-diff baseline (#2704).
    # The list of video filenames present on the printer when the print began,
    # so the diff survives a restart and the manual scan can use it instead of
    # the clock-based matching that a LAN-only printer defeats. No dialect
    # branch: SQLAlchemy renders this column as `JSON` on both SQLite and
    # Postgres for a fresh install (checked with CreateTable against each
    # dialect), so spelling the ALTER the same way keeps a migrated database
    # identical to a new one. Matching matters on Postgres in particular —
    # asyncpg binds the serialised value as json and would reject a TEXT column
    # (mirrors the `projects.attachments JSON` migration above).
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN timelapse_baseline JSON")

    # Migration: plate-clear-required notification opt-in (#2525). Off by
    # default — it fires after every print, at the same moment as the
    # print-complete alert. Postgres rejects `DEFAULT 0` for BOOLEAN.
    if is_sqlite():
        await _safe_execute(
            conn, "ALTER TABLE notification_providers ADD COLUMN on_plate_clear_required BOOLEAN DEFAULT 0"
        )
    else:
        await _safe_execute(
            conn, "ALTER TABLE notification_providers ADD COLUMN on_plate_clear_required BOOLEAN DEFAULT false"
        )

    # Migration: variant grouping for library files (#671 / #2570). The
    # `file_variant_groups` table itself needs no migration — create_all() above
    # builds it — but the two member-side columns do. INTEGER and the inline
    # REFERENCES clause are spelled identically on SQLite and Postgres, and
    # SQLite accepts a REFERENCES on ADD COLUMN (same form as the
    # pipeline_runs.parent_run_id migration at the top of this function).
    await _safe_execute(
        conn,
        "ALTER TABLE library_files ADD COLUMN variant_group_id INTEGER "
        "REFERENCES file_variant_groups(id) ON DELETE SET NULL",
    )
    await _safe_execute(conn, "ALTER TABLE library_files ADD COLUMN variant_position INTEGER DEFAULT 0")
    # User-declared target model for a file whose 3MF does not say (#671).
    # VARCHAR(50) is spelled identically on SQLite and Postgres.
    await _safe_execute(conn, "ALTER TABLE library_files ADD COLUMN variant_target_model VARCHAR(50)")
    # The model declares index=True, so fresh installs get this from create_all();
    # migrated databases need it spelled out. Resolution looks members up by group
    # on every scheduler pass that touches a grouped item.
    await _safe_execute(
        conn,
        "CREATE INDEX IF NOT EXISTS ix_library_files_variant_group_id ON library_files (variant_group_id)",
    )
    await _migrate_backfill_variant_groups(conn)

    # Migration: Home Assistant sensor alerts (#1148). The printer_ha_sensors
    # table itself is new, so create_all() builds it; only the provider opt-in
    # column needs adding to existing databases.
    #
    # DEFAULT FALSE, not DEFAULT 0: Postgres will not take an integer default
    # for a boolean column, and _safe_execute swallows the DatatypeMismatchError
    # — so the older "BOOLEAN DEFAULT 0" migrations above quietly do nothing on
    # Postgres and only work there because create_all() builds the column on a
    # fresh install. SQLite has understood FALSE since 3.23, so this spelling
    # is the one that actually applies on both.
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_ha_sensor_alert BOOLEAN DEFAULT FALSE")

    # Migration: AMS drying completion opt-in (#3714), on SQLite and PostgreSQL.
    await _safe_execute(
        conn, "ALTER TABLE notification_providers ADD COLUMN on_ams_drying_complete BOOLEAN DEFAULT FALSE"
    )

    # Migration: auto-drying-suspended notification opt-in (#2770). Defaults ON:
    # it fires at most once per AMS unit, and only to say Bambuddy has STOPPED
    # doing something it was doing before — silence there reads as "still
    # drying" and is exactly how the reporter lost two days to a re-arm loop.
    await _safe_execute(
        conn, "ALTER TABLE notification_providers ADD COLUMN on_ams_drying_suspended BOOLEAN DEFAULT TRUE"
    )

    # Migration: user link + photos on library files (#3077), the same trio
    # print_archives carries (external_url / photos). Photos are stored under
    # <archive_dir>/library/photos/<file_id>/ — the column only holds the names.
    await _safe_execute(conn, "ALTER TABLE library_files ADD COLUMN external_url VARCHAR(500)")
    await _safe_execute(conn, "ALTER TABLE library_files ADD COLUMN photos JSON")

    # Migration: storage location sensor alerts (#2824), own column rather than
    # reusing on_ha_sensor_alert. That column can be scoped to one printer
    # (printer_id), and a location alert has no printer to scope by — sharing
    # the column meant a provider narrowed to one printer's sensors silently
    # also received every drybox alert, with no toggle to separate the two.
    await _safe_execute(
        conn, "ALTER TABLE notification_providers ADD COLUMN on_location_ha_sensor_alert BOOLEAN DEFAULT FALSE"
    )

    # Migration: post-print outcome confirmation (#1898). VARCHAR and the
    # BOOLEAN DEFAULT FALSE/TRUE spellings are identical on SQLite and
    # Postgres (see the on_ha_sensor_alert note above for why not DEFAULT 0).
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN user_verdict VARCHAR(10)")
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN confirm_requested BOOLEAN DEFAULT FALSE")
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN confirm_token VARCHAR(64)")
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN user_verdict_source VARCHAR(16)")
    # ``DATETIME`` is a SQLite-only alias; PostgreSQL rejects it and
    # _safe_execute would swallow the error, leaving the column missing.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN confirm_token_used_at DATETIME")
    else:
        await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN confirm_token_used_at TIMESTAMP")
    # When the verdict on file was recorded (#1898): the "already answered"
    # page dates the verdict by this, not by the moment the one-tap token was
    # spent, so a verdict changed later in the app reads correctly.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN user_verdict_at DATETIME")
    else:
        await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN user_verdict_at TIMESTAMP")
    await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN user_verdict VARCHAR(10)")
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN confirm_outcome BOOLEAN DEFAULT FALSE")
    await _safe_execute(
        conn, "ALTER TABLE notification_providers ADD COLUMN on_print_confirm_request BOOLEAN DEFAULT TRUE"
    )
    # A queued job waits for a forced colour with none left in the inventory (#3590).
    await _safe_execute(
        conn, "ALTER TABLE notification_providers ADD COLUMN on_filament_out_of_stock BOOLEAN DEFAULT FALSE"
    )
    # The one-tap verdict route looks archives up by this token and runs with no
    # authentication, so an upgraded install needs the index too — without it
    # every tap, and every unauthenticated request carrying a bogus token, is a
    # sequential scan of print_archives.
    await _safe_execute(
        conn,
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_print_archives_confirm_token ON print_archives (confirm_token)",
    )
    # Migration: take the capability URLs out of the outcome prompt's body
    # (#1898). Seeding only ever inserts a template that is missing, so an
    # install that already ran an earlier build of this feature would keep
    # sending the verdict links as body text for every channel.
    await _migrate_confirm_prompt_body_template(conn)

    # Migration: Telegram verdict-by-reaction (#3046). Per-provider mode plus
    # the table of delivered prompts the reaction poller matches updates
    # against. create_all covers fresh installs; this covers upgrades.
    await _safe_execute(
        conn, "ALTER TABLE notification_providers ADD COLUMN telegram_verdict_mode VARCHAR(16) DEFAULT 'buttons'"
    )
    await _safe_execute(
        conn,
        """
        CREATE TABLE IF NOT EXISTS telegram_pending_verdicts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            provider_id INTEGER NOT NULL REFERENCES notification_providers(id) ON DELETE CASCADE,
            chat_id VARCHAR(64) NOT NULL,
            message_id INTEGER NOT NULL,
            archive_id INTEGER NOT NULL REFERENCES print_archives(id) ON DELETE CASCADE,
            confirm_token VARCHAR(64),
            has_caption BOOLEAN DEFAULT FALSE,
            message_text TEXT,
            created_at DATETIME
        )
        """
        if is_sqlite()
        else """
        CREATE TABLE IF NOT EXISTS telegram_pending_verdicts (
            id SERIAL PRIMARY KEY,
            provider_id INTEGER NOT NULL REFERENCES notification_providers(id) ON DELETE CASCADE,
            chat_id VARCHAR(64) NOT NULL,
            message_id INTEGER NOT NULL,
            archive_id INTEGER NOT NULL REFERENCES print_archives(id) ON DELETE CASCADE,
            confirm_token VARCHAR(64),
            has_caption BOOLEAN DEFAULT FALSE,
            message_text TEXT,
            created_at TIMESTAMP
        )
        """,
    )
    await _safe_execute(
        conn,
        "CREATE INDEX IF NOT EXISTS ix_telegram_pending_verdicts_created_at ON telegram_pending_verdicts (created_at)",
    )

    # Migration: rename the ha_sensor_alert template (#2824). "Home Assistant
    # Sensor Alert" was fine as a name while it was the only such template;
    # next to the new "Storage Location Sensor Alert" it no longer says which
    # one is the printer's. See _migrate_rename_user_print_template_names for
    # why this is a plain UPDATE guarded on the old name rather than a
    # DEFAULT_TEMPLATES re-seed.
    await _migrate_rename_ha_sensor_alert_template(conn)

    # Migration: back the one-binding-per-(location, entity) rule with a unique
    # index (#2824). The API's duplicate check is read-then-insert, so two
    # concurrent creates could both pass it; the index turns the loser into an
    # IntegrityError the route maps back to the same 400. create_all() adds it
    # on fresh installs only — this covers databases whose table predates it.
    await _migrate_location_ha_sensor_unique_binding(conn)
    await _migrate_printer_maintenance_unique(conn)

    # Migration: the stock alert templates name the colour and subtype (#2955).
    # The forecast groups by colour, so two colours of one product would
    # otherwise send the same message. A plain UPDATE guarded on the old text, so
    # a template an admin has edited is left alone.
    await _migrate_stock_alert_template_sku_variables(conn)

    # Migration: the Password Reset template is for the reset link. Its old
    # default emailed a new password, a flow that no longer exists. A plain
    # UPDATE guarded on the old text, so a template an admin has edited is left
    # alone (the email adds the link to any template, at the end).
    await _migrate_password_reset_template_link(conn)

    # Migration: the Welcome Email template no longer holds the new user's
    # password; Bambuddy adds the login details itself.
    # A plain UPDATE guarded on the old text, so an edited template is left
    # alone (a {password} in it renders as nothing).
    await _migrate_welcome_template_without_password(conn)

    # Migration: use the same AI detection template for either provider (#3236).
    # Seeding only inserts missing templates; preserve any customized wording.
    await _migrate_ai_failure_detection_template(conn)

    # Migration: supplier master list + spool assignments (#2988).
    # create_all() covers fresh installs; this covers upgrades.
    await _migrate_create_supplier_tables(conn)

    # Migration: Add material_number to spool (#2870). Nullable free text —
    # the internal purchasing/article number a business costs by, shared by
    # all spools of the same product. VARCHAR(64) is spelled identically on
    # SQLite and Postgres.
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN material_number VARCHAR(64)")

    # Migration: repair the tare of spools the RFID auto-add gave the wrong
    # Bambu spool row (#2909). Runs last so the spool catalogue it reads is
    # whatever this database actually holds.
    await _migrate_repair_rfid_core_weight(conn)

    # Migration: the Bambu PLA Silk+ colours were seeded under "PLA Silk", so
    # an RFID roll reporting "PLA Silk+" never got its colour name. Relabel
    # the seeded rows, then name the spools that came in without one.
    await _migrate_relabel_bambu_silk_plus_colors(conn)
    await _migrate_fill_rfid_color_names(conn)

    # Migration: drop the AMS slot markers an older Bambuddy wrote into
    # Spoolman and the location sync then imported as storage locations.
    await _migrate_drop_ams_slot_locations(conn)

    # Data migration: printer locations as the locations API stores them (#2962).
    await _migrate_normalize_printer_locations(conn)

    # Migration: link a batch to the external record that asked for it (a shop
    # order an integration turned into prints). The unique index is what makes
    # a retried create safe; both columns are new, so no row can violate it.
    await _safe_execute(conn, "ALTER TABLE print_batches ADD COLUMN external_source VARCHAR(32)")
    await _safe_execute(conn, "ALTER TABLE print_batches ADD COLUMN external_ref VARCHAR(255)")
    await _safe_execute(
        conn,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_print_batches_external ON print_batches (external_source, external_ref)",
    )

    # Migration: messages from other applications through the notification
    # channels. Both flags default off, so no channel starts delivering them and
    # no existing API key gains the right to send them on upgrade. BOOLEAN
    # DEFAULT FALSE is accepted by SQLite and PostgreSQL alike. The backfill
    # covers a table create_all() already gave the column (the ALTER is then
    # swallowed as a duplicate and existing rows keep NULL; see the stock alert
    # flags above).
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_app_message BOOLEAN DEFAULT FALSE")
    await _safe_execute(conn, "ALTER TABLE api_keys ADD COLUMN can_send_notifications BOOLEAN DEFAULT FALSE")
    async with conn.begin_nested():
        await conn.execute(
            text("UPDATE notification_providers SET on_app_message = :off WHERE on_app_message IS NULL"), {"off": False}
        )
        await conn.execute(
            text("UPDATE api_keys SET can_send_notifications = :off WHERE can_send_notifications IS NULL"),
            {"off": False},
        )

    # Migration: a code for why a scheduled drying failed, so the card can show
    # the reason in the user's language. Nullable: rows that failed before this
    # keep showing their English error_message.
    await _safe_execute(conn, "ALTER TABLE scheduled_dryings ADD COLUMN error_code VARCHAR(32)")

    # Migration: per-provider photo attachment opt-out. Defaults TRUE so
    # existing providers keep attaching snapshots exactly as before. The
    # backfill covers a table create_all() already gave the column (the ALTER
    # is then swallowed and existing rows keep NULL, which reads as off).
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN attach_photo BOOLEAN DEFAULT TRUE")
    async with conn.begin_nested():
        await conn.execute(
            text("UPDATE notification_providers SET attach_photo = :on WHERE attach_photo IS NULL"), {"on": True}
        )

    # Migration: the filament id a slot preset was written with, so the slot
    # card can tell when something else re-configured the slot (#3216).
    # Nullable: existing rows have none and keep being shown as before.
    await _safe_execute(conn, "ALTER TABLE slot_preset_mappings ADD COLUMN tray_info_idx VARCHAR(32)")

    # Migration: printers picked for the chamber light while the camera is in
    # use (#1655), for camera_light_mode "selected". Off by default, so no
    # printer's light changes on upgrade. The backfill covers a table
    # create_all() already gave the column (the ALTER is then swallowed and
    # existing rows keep NULL).
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN camera_light_auto BOOLEAN DEFAULT FALSE")
    async with conn.begin_nested():
        await conn.execute(
            text("UPDATE printers SET camera_light_auto = :off WHERE camera_light_auto IS NULL"), {"off": False}
        )
    # Migration: optional per-printer WLED preset configuration (#1528).
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN wled_config JSON")

    # Migration: printer-scoped groups (#1727). Defaults off, so no existing
    # group narrows anyone's printers on upgrade; the group_printers table
    # itself comes from create_all(). The backfill covers a table create_all()
    # already gave the column, where the ALTER is swallowed as a duplicate.
    await _safe_execute(conn, "ALTER TABLE groups ADD COLUMN restrict_printers BOOLEAN DEFAULT FALSE")
    async with conn.begin_nested():
        await conn.execute(
            text("UPDATE groups SET restrict_printers = :off WHERE restrict_printers IS NULL"), {"off": False}
        )

    # Migration: filament-scoped groups (#3522). Off by default, so no group
    # narrows anyone's filaments on upgrade. The backfills cover a table
    # create_all() already gave the columns, where the ALTER is swallowed.
    await _safe_execute(conn, "ALTER TABLE groups ADD COLUMN restrict_filaments BOOLEAN DEFAULT FALSE")
    async with conn.begin_nested():
        await conn.execute(
            text("UPDATE groups SET restrict_filaments = :off WHERE restrict_filaments IS NULL"), {"off": False}
        )
    await _safe_execute(conn, "ALTER TABLE groups ADD COLUMN filament_rule_mode VARCHAR(10) DEFAULT 'block'")
    async with conn.begin_nested():
        await conn.execute(
            text("UPDATE groups SET filament_rule_mode = :mode WHERE filament_rule_mode IS NULL"), {"mode": "block"}
        )
    await _safe_execute(conn, "ALTER TABLE groups ADD COLUMN filament_rules JSON")

    # Migration: camera-stream and websocket tokens record who minted them, so
    # they carry that caller's printer scope (#1727). Camera tokens minted
    # before this have no principal at all (username NULL; every new one sets
    # it, "" for API keys and auth-off), and would now resolve to no printers.
    # They live 60 minutes; dropping them sends the browser to mint a new one.
    await _safe_execute(conn, "ALTER TABLE auth_ephemeral_tokens ADD COLUMN api_key_id INTEGER")
    async with conn.begin_nested():
        await conn.execute(
            text("DELETE FROM auth_ephemeral_tokens WHERE token_type = :t AND username IS NULL"),
            {"t": "camera_stream"},
        )

    # Migration: electricity price on each energy snapshot, and where and when a
    # print's starting counter was read (#1251), so energy is costed at the
    # price of the hour it was used rather than at today's price.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE smart_plug_energy_snapshots ADD COLUMN price_per_kwh REAL")
        await _safe_execute(conn, "ALTER TABLE smart_plug_energy_snapshots ADD COLUMN kwh_to_date REAL")
        await _safe_execute(conn, "ALTER TABLE smart_plug_energy_snapshots ADD COLUMN cost_to_date REAL")
        await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN energy_start_price REAL")
        await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN energy_start_at DATETIME")
    else:
        await _safe_execute(
            conn, "ALTER TABLE smart_plug_energy_snapshots ADD COLUMN IF NOT EXISTS price_per_kwh DOUBLE PRECISION"
        )
        await _safe_execute(
            conn, "ALTER TABLE smart_plug_energy_snapshots ADD COLUMN IF NOT EXISTS kwh_to_date DOUBLE PRECISION"
        )
        await _safe_execute(
            conn, "ALTER TABLE smart_plug_energy_snapshots ADD COLUMN IF NOT EXISTS cost_to_date DOUBLE PRECISION"
        )
        await _safe_execute(
            conn, "ALTER TABLE print_archives ADD COLUMN IF NOT EXISTS energy_start_price DOUBLE PRECISION"
        )
        await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN IF NOT EXISTS energy_start_at TIMESTAMP")
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN energy_start_plug_id INTEGER")
    await _backfill_snapshot_prices(conn)

    # Migration: library folder ownership and sharing (#3201).
    await _safe_execute(
        conn, "ALTER TABLE library_folders ADD COLUMN created_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL"
    )
    await _safe_execute(conn, "ALTER TABLE library_folders ADD COLUMN shared BOOLEAN DEFAULT FALSE")
    await _backfill_library_folder_owners(conn)

    # Migration: printer wear cost per printing hour, and the wear cost of each
    # run and archive (#694). Nullable: no printer has a rate until one is set,
    # and earlier prints keep no wear cost.
    float_type = "REAL" if is_sqlite() else "DOUBLE PRECISION"
    await _safe_execute(conn, f"ALTER TABLE printers ADD COLUMN wear_cost_per_hour {float_type}")
    await _safe_execute(conn, f"ALTER TABLE print_log_entries ADD COLUMN wear_cost {float_type}")
    await _safe_execute(conn, f"ALTER TABLE print_archives ADD COLUMN wear_cost {float_type}")

    # Migration: a second wear rate for the abrasive share of a run (#3911).
    # Nullable: without one the normal rate covers abrasive filament too.
    await _safe_execute(conn, f"ALTER TABLE printers ADD COLUMN abrasive_wear_cost_per_hour {float_type}")

    # Migration: a printer's place in the pick order of "Any model" jobs (#2915).
    # Nullable: no printer has one until the order setting is "priority" and one is set.
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN dispatch_priority INTEGER")

    # Migration: a printer's own "Require plate-clear confirmation" (#2860).
    # Nullable: null follows the app setting, which every printer did before.
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN require_plate_clear BOOLEAN")

    # Migration: when each spool was last dried, at what temperature and for
    # how long (#2863). Nullable: no spool has a drying record until one ends.
    datetime_type = "DATETIME" if is_sqlite() else "TIMESTAMP"
    await _safe_execute(conn, f"ALTER TABLE spool ADD COLUMN last_dried_at {datetime_type}")
    await _safe_execute(conn, "ALTER TABLE spool ADD COLUMN last_dried_temp INTEGER")
    await _safe_execute(conn, f"ALTER TABLE spool ADD COLUMN last_dried_hours {float_type}")

    # Migration: which plate's run the attached timelapse came from, so starting
    # another plate of a shared Send All archive keeps it (#3275). Nullable, no
    # default -- identical DDL on SQLite and Postgres.
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN timelapse_plate_id INTEGER")

    # Migration: slots a queue item was sent with in another colour than the
    # file asked for (#3279). Nullable TEXT (JSON), no default -- identical DDL
    # on SQLite and Postgres.
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN color_substitutions TEXT")

    # Migration: more models an "Any <model>" job may run on, picked per job
    # from the same G-code family (#2590). Nullable TEXT (JSON), no default.
    await _safe_execute(conn, "ALTER TABLE print_queue ADD COLUMN extra_target_models TEXT")

    # Migration: spools assigned to a tray while a print runs, so a hand swap
    # splits the print between them across a restart (#3325). Nullable JSON, no
    # default -- identical DDL on SQLite and Postgres.
    await _safe_execute(conn, "ALTER TABLE active_print_sessions ADD COLUMN spool_change_log JSON")

    # Migration: a print log run whose times were not measured, a print that
    # finished while Bambuddy restarted (#3310). Nullable, no
    # default -- identical DDL on SQLite and Postgres.
    await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN duration_unmeasured BOOLEAN")

    # Migration: heads-up before a pause the slicer put into the print (#2984).
    # Off by default, so no channel starts sending it on upgrade. The backfill
    # covers a table create_all() already gave the column (the ALTER is then
    # swallowed as a duplicate and existing rows keep NULL).
    await _safe_execute(
        conn, "ALTER TABLE notification_providers ADD COLUMN on_print_pause_upcoming BOOLEAN DEFAULT FALSE"
    )
    async with conn.begin_nested():
        await conn.execute(
            text(
                "UPDATE notification_providers SET on_print_pause_upcoming = :off WHERE on_print_pause_upcoming IS NULL"
            ),
            {"off": False},
        )

    # Migration: a print paused on purpose (#2986), by a pause in the file or
    # the user, told as its own event instead of a printer error. Off by
    # default like the heads-up before it; the backfill as above.
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN on_print_paused BOOLEAN DEFAULT FALSE")
    async with conn.begin_nested():
        await conn.execute(
            text("UPDATE notification_providers SET on_print_paused = :off WHERE on_print_paused IS NULL"),
            {"off": False},
        )

    # Migration: notify when a print started outside Bambuddy runs into a
    # printer reservation (#2785). On by default: it can only fire once someone
    # has made a reservation, which is opting in to keeping printers free.
    await _safe_execute(
        conn,
        "ALTER TABLE notification_providers ADD COLUMN on_print_during_reservation BOOLEAN DEFAULT "
        + ("1" if is_sqlite() else "TRUE"),
    )
    async with conn.begin_nested():
        await conn.execute(
            text(
                "UPDATE notification_providers SET on_print_during_reservation = :on "
                "WHERE on_print_during_reservation IS NULL"
            ),
            {"on": True},
        )

    # Migration: per-print usage of Spoolman spools (#3407), so Spoolman mode
    # has the usage history the built-in inventory has.
    await _safe_execute(conn, "ALTER TABLE spool_usage_history ADD COLUMN spoolman_spool_id INTEGER")

    # Migration: mark a timelapse baseline taken off an unreadable card
    # (#3412). Off for every existing row, which is what they were treated as.
    if is_sqlite():
        await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN timelapse_baseline_unread BOOLEAN DEFAULT 0")
    else:
        await _safe_execute(
            conn, "ALTER TABLE print_archives ADD COLUMN timelapse_baseline_unread BOOLEAN DEFAULT FALSE"
        )

    # Migration: the plate each print log run printed. A library file printed
    # again now adds its run to the file's archive, whose plate_id is only the
    # latest run's. Nullable, no default -- identical DDL on SQLite and
    # Postgres. Backfilled below.
    await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN plate_id INTEGER")
    await _backfill_print_log_plate_ids(conn)

    # Migration: what describes one print, on the run (archive redesign P1).
    # Written alongside the archive's columns, so no backfill. Nullable, no
    # default; the types are the ones each dialect gives the model's columns.
    double = "REAL" if is_sqlite() else "DOUBLE PRECISION"
    stamp = "DATETIME" if is_sqlite() else "TIMESTAMP"
    for column, kind in (
        ("subtask_id", "VARCHAR(64)"),
        ("billing_run_id", "VARCHAR(36)"),
        ("cost_center_id", "INTEGER"),
        ("wallet_charge_skipped", "BOOLEAN"),
        ("energy_start_kwh", double),
        ("energy_start_at", stamp),
        ("energy_start_plug_id", "INTEGER"),
        ("energy_start_price", double),
        ("user_verdict_source", "VARCHAR(16)"),
        ("user_verdict_at", stamp),
        ("confirm_requested", "BOOLEAN"),
        ("confirm_token", "VARCHAR(64)"),
        ("confirm_token_used_at", stamp),
        ("photos", "JSON"),
        ("timelapse_path", "VARCHAR(500)"),
        ("timelapse_baseline", "JSON"),
        ("timelapse_baseline_unread", "BOOLEAN"),
        ("bambuddy_forced_timelapse", "BOOLEAN"),
        ("notes", "TEXT"),
        ("quantity", "INTEGER"),
        ("ended_offline", "BOOLEAN"),
    ):
        await _safe_execute(conn, f"ALTER TABLE print_log_entries ADD COLUMN {column} {kind}")
    await _safe_execute(
        conn,
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_print_log_entries_confirm_token ON print_log_entries (confirm_token)",
    )

    # Migration: each plate's estimate on the archive (#3375). Nullable, no
    # default; filled from the archived 3MF after startup
    # (``print_cost_estimate.fill_plate_estimates``).
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN plate_estimates JSON")

    # Migration: the G-code fingerprint of the archive's file (#1634), so a
    # slice sent again from the slicer adds a run to its archive. Nullable, no
    # default; filled from the archived file after startup
    # (``archive_gcode_hash.fill_gcode_hashes``).
    await _safe_execute(conn, "ALTER TABLE print_archives ADD COLUMN gcode_hash VARCHAR(64)")
    await _safe_execute(conn, "CREATE INDEX IF NOT EXISTS ix_print_archives_gcode_hash ON print_archives (gcode_hash)")

    # Migration: who assigned a spool to a slot, whose cloud sign-in the replay
    # on insert resolves a custom preset with (#3519). Nullable, no backfill:
    # earlier assignments replay as before.
    await _safe_execute(
        conn,
        "ALTER TABLE spool_assignment ADD COLUMN assigned_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL",
    )

    # Migration: a Spoolman slot whose configuration did not reach the printer
    # (#3771), and who assigned it, whose cloud sign-in resolves the preset
    # when it is sent later. False and NULL keep every existing row as it was.
    await _safe_execute(
        conn, "ALTER TABLE spoolman_slot_assignments ADD COLUMN pending_config BOOLEAN DEFAULT FALSE NOT NULL"
    )
    await _safe_execute(
        conn,
        "ALTER TABLE spoolman_slot_assignments ADD COLUMN assigned_by_user_id INTEGER "
        "REFERENCES users(id) ON DELETE SET NULL",
    )

    # Migration: what a smart plug's temperature-based auto-off waits for
    # (#3464), and the bed's own threshold. NOT NULL with the model's server
    # defaults, identical DDL on SQLite and Postgres; existing plugs keep
    # waiting for the nozzle only, as they did.
    await _safe_execute(
        conn, "ALTER TABLE smart_plugs ADD COLUMN off_temp_source VARCHAR(20) NOT NULL DEFAULT 'nozzle'"
    )
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN off_bed_temp_threshold INTEGER NOT NULL DEFAULT 35")

    # Migration: the events a provider sends without its camera snapshot
    # (#2877). Nullable, no backfill: NULL means no event is skipped, so every
    # provider keeps attaching photos exactly as before.
    await _safe_execute(conn, "ALTER TABLE notification_providers ADD COLUMN photo_skip_events JSON")

    # Migration: an MQTT plug's lifetime energy counter, separate from its daily
    # one (#3582). A print's energy is the difference of two readings, so a
    # daily counter that resets at midnight lost any print running across it.
    # Nullable path, no backfill: existing plugs read their one energy value as
    # before. The multiplier is NOT NULL with the model's server default, and
    # gets the model's float type on Postgres from the start.
    float_type = "REAL" if is_sqlite() else "DOUBLE PRECISION"
    await _safe_execute(conn, "ALTER TABLE smart_plugs ADD COLUMN mqtt_energy_total_path VARCHAR(100)")
    await _safe_execute(
        conn, f"ALTER TABLE smart_plugs ADD COLUMN mqtt_energy_total_multiplier {float_type} NOT NULL DEFAULT '1.0'"
    )

    # Migration: what a run was expected to cost at its start, priced at the
    # spools mapped for it, and the grams that was priced for (#3580). Billing
    # charges a reprint from them. Nullable, no backfill: a run without them is
    # charged from the archive's cost as before. The model's float type on each
    # dialect.
    await _safe_execute(conn, f"ALTER TABLE print_log_entries ADD COLUMN planned_cost {float_type}")
    await _safe_execute(conn, f"ALTER TABLE print_log_entries ADD COLUMN planned_grams {float_type}")
    # Migration: printer reservations (#2785). "Respect reservations" is on by
    # default, per queue job and per virtual printer: a reservation is only
    # worth making if jobs keep out of it. Existing rows take the default too.
    true_lit = "1" if is_sqlite() else "TRUE"
    await _safe_execute(
        conn, f"ALTER TABLE virtual_printers ADD COLUMN respect_reservations BOOLEAN DEFAULT {true_lit}"
    )
    await _safe_execute(conn, f"ALTER TABLE print_queue ADD COLUMN respect_reservations BOOLEAN DEFAULT {true_lit}")

    # Migration: a run's wallet charge while it waits for the run's energy
    # (#3581), so a restart in between does not lose it. Nullable TEXT (JSON),
    # no default -- identical DDL on SQLite and Postgres.
    await _safe_execute(conn, "ALTER TABLE print_log_entries ADD COLUMN pending_charge TEXT")

    # Migration: per-printer plate changer capacity (#3575). NULL capacity keeps
    # counting off, so existing printers behave as before.
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN plate_capacity INTEGER")
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN plates_remaining INTEGER")
    # Show the count on the printer card (#3575); on by default, so nothing changes on upgrade.
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN plate_changer_show_count BOOLEAN DEFAULT TRUE NOT NULL")
    await _safe_execute(
        conn, "ALTER TABLE notification_providers ADD COLUMN on_plate_changer_empty BOOLEAN DEFAULT TRUE"
    )

    # Migration: the file / job / archive clears its own plate (#3576). False
    # keeps every existing row waiting for the plate confirmation as before.
    for _table in ("library_files", "print_queue", "print_archives"):
        await _safe_execute(conn, f"ALTER TABLE {_table} ADD COLUMN clears_plate BOOLEAN DEFAULT FALSE NOT NULL")
    # ...and per printer alternative of a cross-model job, so one alternative
    # can clear its plate while another of the same job waits for it.
    variant_column_existed = await _table_column_exists(conn, "print_queue_variants", "clears_plate")
    await _safe_execute(conn, "ALTER TABLE print_queue_variants ADD COLUMN clears_plate BOOLEAN DEFAULT FALSE NOT NULL")
    if not variant_column_existed:
        # One-shot, only on the migration that adds the column: pending jobs the
        # first build flagged from "all alternatives clear" keep that per
        # alternative. Later boots must not touch user-edited values.
        async with conn.begin_nested():
            await conn.execute(
                text(
                    "UPDATE print_queue_variants SET clears_plate = TRUE WHERE queue_item_id IN "
                    "(SELECT id FROM print_queue WHERE clears_plate = TRUE AND status = 'pending')"
                )
            )

    # Migration: each video's size in a timelapse baseline read during the
    # print (#3788). Nullable, no default: every existing baseline was read at
    # print start or not at all.
    for _table in ("print_archives", "print_log_entries"):
        await _safe_execute(conn, f"ALTER TABLE {_table} ADD COLUMN timelapse_baseline_sizes JSON")

    # Migration: print and filament counters for maintenance (#3086), on the
    # printer and, as of the last reset, on each task. NOT NULL with the
    # models' server default; no backfill: they count from the upgrade on.
    float_type = "REAL" if is_sqlite() else "DOUBLE PRECISION"
    await _safe_execute(conn, "ALTER TABLE printers ADD COLUMN print_count INTEGER NOT NULL DEFAULT 0")
    await _safe_execute(conn, f"ALTER TABLE printers ADD COLUMN filament_grams_total {float_type} NOT NULL DEFAULT '0'")
    await _safe_execute(
        conn, "ALTER TABLE printer_maintenance ADD COLUMN last_performed_prints INTEGER NOT NULL DEFAULT 0"
    )
    await _safe_execute(
        conn, f"ALTER TABLE printer_maintenance ADD COLUMN last_performed_grams {float_type} NOT NULL DEFAULT '0'"
    )

    # Migration: a pipeline's nozzle side per filament (#3814). Nullable TEXT
    # (JSON), no default: a pipeline without one lets Bambuddy pick, as before.
    await _safe_execute(conn, "ALTER TABLE slicer_pipelines ADD COLUMN filament_map_json TEXT")

    await _backfill_archive_run_photos(conn)
    await _migrate_h3c_queue_tray_ids(conn)

    await _migrate_auth_datetimes_to_timestamp(conn)
    await _migrate_add_missing_set_null_fks(conn)
    await _migrate_wallet_transactions_keep_deleted_users(conn)
    await _migrate_notification_providers_go_with_their_printer(conn)
    await _migrate_spool_usage_outlives_its_archive(conn)
    await _migrate_spool_usage_outlives_its_spool(conn)
    await _backfill_pipeline_job_final_status(conn)
    await _backfill_maintenance_log(conn)
    await _release_stuck_budget_reservations(conn)
    await _release_slots_of_archived_spools(conn)
    await _migrate_pg_column_types(conn)
    await _migrate_pg_columns_to_model(conn)


async def _backfill_print_log_plate_ids(conn) -> None:
    """Give older print log runs their plate where it is known: the plate of
    the queue item that ran it, else the archive's when the run is the
    archive's only one. A run of a reprinted archive without a queue item is
    left NULL: the archive's plate need not be the one that run printed.

    Once only, gated by a settings flag: runs are written with their plate
    from now on, and a later dispatch moves the archive's plate to its own
    run's before that run is logged, which a second pass would read as the
    old run's."""
    from sqlalchemy import text

    flag = "_backfill_print_log_plate_ids_done"
    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already is not None:
            return
        await conn.execute(
            text(
                "UPDATE print_log_entries SET plate_id = ("
                "SELECT q.plate_id FROM print_queue q WHERE q.id = print_log_entries.queue_item_id"
                ") WHERE plate_id IS NULL AND queue_item_id IS NOT NULL"
            )
        )
        await conn.execute(
            text(
                "UPDATE print_log_entries SET plate_id = ("
                "SELECT a.plate_id FROM print_archives a WHERE a.id = print_log_entries.archive_id"
                ") WHERE plate_id IS NULL AND queue_item_id IS NULL AND archive_id IS NOT NULL"
                " AND (SELECT COUNT(*) FROM print_log_entries e"
                " WHERE e.archive_id = print_log_entries.archive_id) = 1"
            )
        )
        await conn.execute(text('INSERT INTO settings ("key", value) VALUES (:k, :v)'), {"k": flag, "v": "true"})


async def _migrate_h3c_queue_tray_ids(conn) -> None:
    """Renumber the AMS 3H slots of queued H3C jobs from 128 + k to Studio's 28 + k.

    Bambuddy without H3C support numbered the AMS 3H (unit 32) as
    ``32 * 4 + k``, the AMS-HT range, so an H3C job queued then carries 128-136
    where the slot is now 28-36. Only jobs for an H3C (its printer, or
    target_model H3C) are touched; the H3C has no AMS-HT, so 128-136 there can
    only mean that. Once only, gated by a settings flag, so a mapping written
    afterwards is never rewritten.
    """
    import json

    from sqlalchemy import text

    from backend.app.utils.tray_ids import AMS3H_UNIT_ID, RACK_SLOT_COUNTS, AmsType, TrayLayout, legacy_tray_index

    old_base = legacy_tray_index(AMS3H_UNIT_ID, 0)  # 128
    ams3h = TrayLayout.ams3h()
    flag = "_migrate_h3c_queue_tray_ids_done"
    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already is not None:
            return
        targets = (
            (
                "print_queue",
                "q.ams_mapping IS NOT NULL AND (UPPER(q.target_model) IN ('H3C', 'N10') "
                "OR q.printer_id IN (SELECT id FROM printers WHERE UPPER(model) IN ('H3C', 'N10')))",
            ),
            ("print_queue_variants", "q.ams_mapping IS NOT NULL AND UPPER(q.target_model) IN ('H3C', 'N10')"),
        )
        renumbered = 0
        for table, where in targets:
            query = f"SELECT q.id, q.ams_mapping FROM {table} q WHERE {where}"  # nosec B608  # table and filter from the fixed targets above
            rows = (await conn.execute(text(query))).all()
            for row_id, raw in rows:
                try:
                    mapping = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(mapping, list):
                    continue
                new = [
                    ams3h.global_tray_id(AMS3H_UNIT_ID, v - old_base)
                    if type(v) is int and old_base <= v < old_base + RACK_SLOT_COUNTS[AmsType.ZMULTI_A]
                    else v
                    for v in mapping
                ]
                if new != mapping:
                    await conn.execute(
                        text(f"UPDATE {table} SET ams_mapping = :m WHERE id = :id"),  # nosec B608  # table from the fixed targets above
                        {"m": json.dumps(new), "id": row_id},
                    )
                    renumbered += 1
        if renumbered:
            logger.info("Renumbered the AMS 3H slots of %d queued H3C job(s) to Bambu Studio's 28-36", renumbered)
        await conn.execute(text('INSERT INTO settings ("key", value) VALUES (:k, :v)'), {"k": flag, "v": "true"})


async def _backfill_archive_run_photos(conn) -> None:
    """Put back on its archive a finish photo only its run kept.

    The finish photo of a later print on an archive was appended to the
    archive's list in place, which the ORM does not see as a change, so only
    the run's list was saved. The archive serves and shows photos from its own
    list, so that print looked like it had none. Each photo a run lists, that
    its archive does not and that is on disk, is appended to the archive's
    list in run order. A photo whose file is gone stays off.

    Once only, gated by a settings flag: a photo deleted from an archive is
    also removed from its run, but a second pass must never be what decides
    that."""
    from types import SimpleNamespace

    from sqlalchemy import JSON, bindparam, text

    from backend.app.utils.archive_paths import find_archive_photo

    flag = "_backfill_archive_run_photos_done"
    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already is not None:
            return
        rows = (
            await conn.execute(
                text(
                    "SELECT a.id, a.file_path, a.photos, e.photos AS run_photos FROM print_archives a "
                    "JOIN print_log_entries e ON e.archive_id = a.id WHERE e.photos IS NOT NULL "
                    "ORDER BY a.id, CASE WHEN e.started_at IS NULL THEN 1 ELSE 0 END, e.started_at, e.id"
                ).columns(photos=JSON, run_photos=JSON)
            )
        ).fetchall()
        archives: dict[int, tuple[SimpleNamespace, list, list]] = {}
        for row in rows:
            archive, _, photos = archives.setdefault(
                row.id,
                (SimpleNamespace(id=row.id, file_path=row.file_path), list(row.photos or []), list(row.photos or [])),
            )
            for name in row.run_photos or []:
                if not isinstance(name, str) or name in photos:
                    continue
                # Per photo, and broad: one unreadable path must not cost the
                # user their boot.
                try:
                    found = find_archive_photo(archive, name) is not None
                except Exception as exc:
                    logger.warning("Could not look for photo %s of archive %s: %s", name, row.id, exc)
                    continue
                if found:
                    photos.append(name)
        update = text("UPDATE print_archives SET photos = :photos WHERE id = :id").bindparams(
            bindparam("photos", type_=JSON)
        )
        restored = 0
        for archive_id, (_, before, photos) in archives.items():
            if photos != before:
                await conn.execute(update, {"photos": photos, "id": archive_id})
                restored += 1
        if restored:
            logger.info("Restored finish photos kept only by their print on %d archive(s)", restored)
        await conn.execute(text('INSERT INTO settings ("key", value) VALUES (:k, :v)'), {"k": flag, "v": "true"})


async def _release_slots_of_archived_spools(conn) -> None:
    """An archived spool gives its AMS slots up: archiving does so now, and the
    slots still held by one archived earlier are released here. Idempotent."""
    from sqlalchemy import text

    async with conn.begin_nested():
        released = await conn.execute(
            text("DELETE FROM spool_assignment WHERE spool_id IN (SELECT id FROM spool WHERE archived_at IS NOT NULL)")
        )
    if released.rowcount:
        logger.info("Released %d AMS slot(s) still assigned to archived spools", released.rowcount)


# Columns that migrations added nullable or with a server default the model
# didn't have, so on a PostgreSQL database older than them they differ from a
# fresh install. Default and nullability are taken from the model itself.
_PG_COLUMNS_SET_FROM_MODEL = (
    ("api_keys", "can_access_cloud"),
    ("api_keys", "can_manage_archives"),
    ("api_keys", "can_manage_inventory"),
    ("api_keys", "can_manage_library"),
    ("api_keys", "can_manage_maintenance"),
    ("api_keys", "can_manage_projects"),
    ("api_keys", "can_send_notifications"),
    ("api_keys", "can_update_energy_cost"),
    ("github_backup_config", "allow_insecure_http"),
    ("github_backup_config", "provider"),
    ("groups", "filament_rule_mode"),
    ("groups", "restrict_filaments"),
    ("groups", "restrict_printers"),
    ("library_files", "variant_position"),
    ("library_folders", "shared"),
    ("notification_providers", "attach_photo"),
    ("notification_providers", "on_ai_failure_detection"),
    ("notification_providers", "on_ams_drying_suspended"),
    ("notification_providers", "on_app_message"),
    ("notification_providers", "on_billing_charge_failed"),
    ("notification_providers", "on_filament_out_of_stock"),
    ("notification_providers", "on_ha_sensor_alert"),
    ("notification_providers", "on_location_ha_sensor_alert"),
    ("notification_providers", "on_plate_changer_empty"),
    ("notification_providers", "on_plate_clear_required"),
    ("notification_providers", "on_print_confirm_request"),
    ("notification_providers", "on_print_pause_upcoming"),
    ("notification_providers", "on_print_paused"),
    ("notification_providers", "on_print_during_reservation"),
    ("notification_providers", "on_stock_break_alert"),
    ("notification_providers", "on_stock_reorder_alert"),
    ("notification_providers", "telegram_verdict_mode"),
    ("oidc_providers", "require_email_verified"),
    ("oidc_providers", "email_claim"),
    ("oidc_providers", "is_autologin"),
    ("oidc_providers", "is_env_managed"),
    ("print_archives", "bambuddy_forced_timelapse"),
    ("print_archives", "timelapse_baseline_unread"),
    ("print_archives", "wallet_charge_skipped"),
    ("print_queue", "bed_levelling"),
    ("print_queue", "cleanup_library_after_dispatch"),
    ("print_queue", "confirm_outcome"),
    ("print_queue", "dispatch_attempts"),
    ("print_queue", "filament_short"),
    ("print_queue", "flow_cali"),
    ("print_queue", "gate_acknowledged"),
    ("print_queue", "nozzle_offset_cali"),
    ("print_queue", "preheat_override"),
    ("print_queue", "respect_reservations"),
    ("print_queue", "skip_filament_check"),
    ("printers", "camera_light_auto"),
    ("smart_plugs", "auto_off_after_drying"),
    ("smart_plugs", "controls_printer_power"),
    ("smart_plugs", "off_delay_after_drying_minutes"),
    ("smart_plugs", "rest_energy_total_multiplier"),
    ("spool", "weight_used_baseline"),
    ("virtual_printers", "gcode_injection"),
    ("virtual_printers", "queue_force_color_match"),
    ("virtual_printers", "queue_remove_after_print"),
    ("virtual_printers", "respect_reservations"),
    ("virtual_printers", "save_ams_mapping"),
    ("virtual_printers", "tailscale_disabled"),
)


async def _migrate_pg_columns_to_model(conn) -> None:
    """Give the columns in _PG_COLUMNS_SET_FROM_MODEL the model's default and NOT NULL.

    PostgreSQL only; SQLite can't change either, and its ADD COLUMN ... DEFAULT
    filled every existing row. The default is set every start (a catalog
    change, no rewrite); NOT NULL only while the column is still nullable, after
    filling its NULLs with the model's default. Two exceptions keep what the
    code made of a NULL rather than granting more:

    - an API key's permissions are filled with false: the code reads NULL as
      denied, and several default to true;
    - an OIDC provider whose email_claim is filled gets auto-linking off. With
      no email claim it never resolved an email, so it never linked an
      account; with 'email' it would start to (and with require_email_verified
      false, in the combination the CHECK constraint forbids).
    """
    from sqlalchemy import text

    if is_sqlite():
        return
    compiler = conn.dialect.ddl_compiler(conn.dialect, None)
    tables = load_all_models().tables
    for table, column in _PG_COLUMNS_SET_FROM_MODEL:
        model_column = tables[table].c[column]
        default = compiler.get_column_default_string(model_column)
        await _safe_execute(conn, f"ALTER TABLE {table} ALTER COLUMN {column} SET DEFAULT {default}")
        if model_column.nullable:
            continue
        nullable = (
            await conn.execute(
                text(
                    "SELECT is_nullable FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = :t AND column_name = :c"
                ),
                {"t": table, "c": column},
            )
        ).scalar_one()
        if nullable != "YES":
            continue
        fill = "false" if table == "api_keys" else default
        extra = ""
        if (table, column) == ("oidc_providers", "email_claim"):
            extra = ", auto_link_existing_accounts = false"
        filled = await conn.execute(text(f"UPDATE {table} SET {column} = {fill}{extra} WHERE {column} IS NULL"))  # nosec B608  # table/column from _PG_COLUMNS_SET_FROM_MODEL, fill from the model default
        if filled.rowcount:
            logger.info("Filled %d NULL %s.%s value(s) with %s", filled.rowcount, table, column, fill)
        await _safe_execute(conn, f"ALTER TABLE {table} ALTER COLUMN {column} SET NOT NULL")


# Columns a migration added with another type than the model declares, so a
# PostgreSQL database older than the column has the wrong one:
# (table, column, the type it has there, the model's type, USING expression).
# REAL goes through text, which PostgreSQL renders as the shortest decimal that
# reads back as the same float4: 0.001 stays 0.001 instead of becoming
# 0.0010000000474974513 as a double.
_PG_COLUMN_TYPE_FIXES = (
    ("active_print_spoolman", "tray_remain_start", "text", "JSON", "CAST(tray_remain_start AS JSON)"),
    (
        "spool",
        "weight_used_baseline",
        "real",
        "DOUBLE PRECISION",
        "CAST(CAST(weight_used_baseline AS TEXT) AS DOUBLE PRECISION)",
    ),
    (
        "smart_plugs",
        "rest_energy_total_multiplier",
        "real",
        "DOUBLE PRECISION",
        "CAST(CAST(rest_energy_total_multiplier AS TEXT) AS DOUBLE PRECISION)",
    ),
)


def _reject_non_json_constant(name: str):
    """json.loads accepts NaN and Infinity; PostgreSQL's json type doesn't."""
    raise ValueError(f"{name} is not JSON")


async def _migrate_pg_column_types(conn) -> None:
    """Convert the columns in _PG_COLUMN_TYPE_FIXES to the model's type.

    PostgreSQL only: on SQLite REAL is already a double, and a JSON column is
    text that SQLAlchemy decodes. Only a column that still has the old type is
    converted. On PostgreSQL a TEXT column declared JSON in the model reads
    back as a string, not a dict.

    A JSON value that doesn't parse would fail the conversion, and with it
    every start, so such values are cleared first. tray_remain_start only
    holds the start snapshot of prints running at the time.
    """
    import json

    from sqlalchemy import text

    if is_sqlite():
        return
    for table, column, old_type, new_type, using in _PG_COLUMN_TYPE_FIXES:
        current = (
            await conn.execute(
                text(
                    "SELECT data_type FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = :t AND column_name = :c"
                ),
                {"t": table, "c": column},
            )
        ).scalar_one_or_none()
        if current != old_type:
            continue
        if new_type == "JSON":
            rows = await conn.execute(text(f"SELECT id, {column} FROM {table} WHERE {column} IS NOT NULL"))  # nosec B608  # table/column from _PG_COLUMN_TYPE_FIXES
            for row_id, value in rows.all():
                try:
                    json.loads(value, parse_constant=_reject_non_json_constant)
                except ValueError:
                    logger.warning("Clearing %s.%s of row %s: not valid JSON", table, column, row_id)
                    await conn.execute(text(f"UPDATE {table} SET {column} = NULL WHERE id = :id"), {"id": row_id})  # nosec B608  # table/column from _PG_COLUMN_TYPE_FIXES; id bound
        # Float to text gives the shortest exact decimal only with
        # extra_float_digits >= 1, PostgreSQL's default since 12, which a server,
        # database or role setting can lower: at 0 text keeps 6 digits.
        digits = (await conn.execute(text("SHOW extra_float_digits"))).scalar_one()
        await conn.execute(text("SELECT set_config('extra_float_digits', '1', true)"))
        try:
            await _safe_execute(conn, f"ALTER TABLE {table} ALTER COLUMN {column} TYPE {new_type} USING {using}")
        finally:
            await conn.execute(text("SELECT set_config('extra_float_digits', :d, true)"), {"d": digits})


async def _migrate_wallet_transactions_keep_deleted_users(conn) -> None:
    """wallet_transactions.user_id: nullable, ON DELETE SET NULL, as the model says.

    It was NOT NULL with ON DELETE CASCADE, so deleting a user deleted their
    ledger entries and freed what they had spent of a shared cost centre's
    budget. SQLite can't alter a column, so the table's SQL in sqlite_master is
    edited, as for users.password_hash; its foreign keys are off, but the NOT
    NULL would make the user delete fail on the SET NULL. PostgreSQL drops the
    NOT NULL and replaces the CASCADE constraint.
    """
    from sqlalchemy import text

    if is_sqlite():
        select_sql = text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'wallet_transactions'")
        sql = (await conn.execute(select_sql)).scalar()
        if not isinstance(sql, str):
            return
        # created_by_user_id has no word boundary before "user_id", so stays as it is.
        new_sql = re.sub(r"(\buser_id\s+INTEGER)\s+NOT\s+NULL", r"\1", sql)
        new_sql = re.sub(
            r"(\buser_id\s*\)?\s+(?:INTEGER\s+)?REFERENCES\s+users\s*\(\s*id\s*\)\s+ON\s+DELETE)\s+CASCADE",
            r"\1 SET NULL",
            new_sql,
        )
        if new_sql == sql:
            return
        try:
            schema_version = (await conn.execute(text("PRAGMA schema_version"))).scalar() or 0
            await conn.execute(text("PRAGMA writable_schema = ON"))
            await conn.execute(
                text("UPDATE sqlite_master SET sql = :sql WHERE type = 'table' AND name = 'wallet_transactions'"),
                {"sql": new_sql},
            )
            # Makes this connection reload the table definition.
            await conn.execute(text(f"PRAGMA schema_version = {schema_version + 1}"))
            await conn.execute(text("PRAGMA writable_schema = OFF"))
        except (OperationalError, ProgrammingError) as exc:
            logger.error(
                "Could not make wallet_transactions.user_id nullable; deleting a user with wallet "
                "transactions will fail on this install: %s",
                exc,
                exc_info=True,
            )
        return

    await _safe_execute(conn, "ALTER TABLE wallet_transactions ALTER COLUMN user_id DROP NOT NULL")
    await _pg_set_fk_ondelete(conn, "wallet_transactions", "user_id", "users", "SET NULL")


async def _migrate_notification_providers_go_with_their_printer(conn) -> None:
    """notification_providers / smart_plugs.printer_id: ON DELETE CASCADE, as the models say (PostgreSQL).

    It was SET NULL, and a provider without a printer is one for all printers:
    deleting the printer a provider was limited to sent it every printer's
    events. SQLite doesn't enforce the rule; the printer delete route removes
    the providers on both.
    """
    if not is_sqlite():
        await _pg_set_fk_ondelete(conn, "notification_providers", "printer_id", "printers", "CASCADE")
        # Likewise a smart plug: without a printer it is everyone's to switch.
        await _pg_set_fk_ondelete(conn, "smart_plugs", "printer_id", "printers", "CASCADE")


async def _migrate_spool_usage_outlives_its_archive(conn) -> None:
    """spool_usage_history.archive_id: ON DELETE SET NULL, as the model says (PostgreSQL).

    The key had no rule, so deleting an archive a spool was used for (hard
    delete, or a printer delete with its archives) failed on the key. SQLite
    doesn't enforce it; core/sqlite_fk applies the same rule there.
    """
    if not is_sqlite():
        await _pg_set_fk_ondelete(conn, "spool_usage_history", "archive_id", "print_archives", "SET NULL")


async def _migrate_spool_usage_outlives_its_spool(conn) -> None:
    """spool_usage_history.spool_id: nullable, ON DELETE SET NULL, as the model says.

    Deleting a spool deleted its usage on PostgreSQL (the costs its prints were
    recalculated from) and left it on SQLite pointing at an id the next spool
    could get. SQLite enforces neither rule; core/sqlite_fk applies SET NULL,
    which needs the column nullable.
    """
    from sqlalchemy import text

    if is_sqlite():
        select_sql = text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'spool_usage_history'")
        sql = (await conn.execute(select_sql)).scalar()
        if not isinstance(sql, str):
            return
        new_sql = re.sub(r"(\bspool_id\s+INTEGER)\s+NOT\s+NULL", r"\1", sql)
        new_sql = re.sub(
            r"(\bspool_id\s*\)?\s+(?:INTEGER\s+)?REFERENCES\s+spool\s*\(\s*id\s*\)\s+ON\s+DELETE)\s+CASCADE",
            r"\1 SET NULL",
            new_sql,
        )
        if new_sql == sql:
            return
        try:
            schema_version = (await conn.execute(text("PRAGMA schema_version"))).scalar() or 0
            await conn.execute(text("PRAGMA writable_schema = ON"))
            await conn.execute(
                text("UPDATE sqlite_master SET sql = :sql WHERE type = 'table' AND name = 'spool_usage_history'"),
                {"sql": new_sql},
            )
            # Makes this connection reload the table definition.
            await conn.execute(text(f"PRAGMA schema_version = {schema_version + 1}"))
            await conn.execute(text("PRAGMA writable_schema = OFF"))
        except (OperationalError, ProgrammingError) as exc:
            logger.error(
                "Could not make spool_usage_history.spool_id nullable; usage of deleted spools keeps "
                "pointing at their old id on this install: %s",
                exc,
                exc_info=True,
            )
        return

    await _safe_execute(conn, "ALTER TABLE spool_usage_history ALTER COLUMN spool_id DROP NOT NULL")
    await _pg_set_fk_ondelete(conn, "spool_usage_history", "spool_id", "spool", "SET NULL")


async def _backfill_pipeline_job_final_status(conn) -> None:
    """Give dispatched pipeline jobs the final status of their queue entry.

    Jobs store it when the entry ends (services/pipeline_job_status); entries
    that ended before that keep it only on the entry, which can be deleted
    later. Not gated: it only matches jobs not yet ended whose entry has, so
    a second run changes nothing. Jobs whose entry is already gone stay
    unknown.
    """
    from sqlalchemy import text

    async with conn.begin_nested():
        result = await conn.execute(
            text(
                "UPDATE pipeline_jobs SET status = CASE "
                "(SELECT q.status FROM print_queue q WHERE q.id = pipeline_jobs.queue_entry_id) "
                "WHEN 'completed' THEN 'completed' WHEN 'cancelled' THEN 'cancelled' ELSE 'failed' END "
                "WHERE status NOT IN ('completed', 'failed', 'cancelled') "
                "AND queue_entry_id IN (SELECT id FROM print_queue "
                "WHERE status IN ('completed', 'failed', 'aborted', 'cancelled'))"
            )
        )
    if result.rowcount:
        logger.info("Stored the final status of %d pipeline job(s) from their queue entry", result.rowcount)


async def _backfill_maintenance_log(conn) -> None:
    """Copy maintenance history into the maintenance log.

    The log (maintenance_log_entries) is written with each reset and outlives
    the printer and its tasks; resets before it existed are only in
    maintenance_history, which goes with them. Who reset them was never
    recorded and stays unknown.

    Once only, gated by a settings flag: entries deleted from the log later
    (cleanup, a mistaken reset) still have their history row, and a second
    pass would bring them back. Rows the log already has an entry for
    (``history_id``) are skipped either way.
    """
    from sqlalchemy import text

    flag = "_backfill_maintenance_log_done"
    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already is not None:
            return
        result = await conn.execute(
            text(
                "INSERT INTO maintenance_log_entries (printer_id, printer_name, maintenance_type_id, "
                "maintenance_type_name, hours_at_maintenance, notes, performed_at, history_id) "
                "SELECT pm.printer_id, p.name, pm.maintenance_type_id, t.name, "
                "COALESCE(h.hours_at_maintenance, 0), h.notes, h.performed_at, h.id "
                "FROM maintenance_history h "
                "JOIN printer_maintenance pm ON pm.id = h.printer_maintenance_id "
                "JOIN printers p ON p.id = pm.printer_id "
                "JOIN maintenance_types t ON t.id = pm.maintenance_type_id "
                "WHERE NOT EXISTS (SELECT 1 FROM maintenance_log_entries l WHERE l.history_id = h.id)"
            )
        )
        await conn.execute(text('INSERT INTO settings ("key", value) VALUES (:k, :v)'), {"k": flag, "v": "true"})
    if result.rowcount:
        logger.info("Copied %d maintenance history row(s) into the maintenance log", result.rowcount)


async def _release_stuck_budget_reservations(conn) -> None:
    """Release print reservations whose queue entry has finished or is gone.

    Billing uses up or releases a print's reservation when the print ends.
    Before a print without a user (authentication off, or its user deleted
    while it printed) was billed to its cost centre, billing stopped before
    either, and the reservation held that much of the budget for good. Such a
    reservation can no longer be charged: the print was billed or never will
    be. Only the reservation changes; the ledger does not. Not gated: it only
    matches reservations nothing can use, so a second run changes nothing.
    A skipped entry can return to pending, so it keeps its reservation.
    """
    from sqlalchemy import text

    from backend.app.utils.local_time import utcnow_naive

    async with conn.begin_nested():
        result = await conn.execute(
            text(
                "UPDATE budget_reservations SET status = 'released', released_at = :now "
                "WHERE status = 'active' AND source_type = 'print_queue' "
                "AND NOT EXISTS (SELECT 1 FROM print_queue q WHERE q.id = budget_reservations.source_id "
                "AND q.status NOT IN ('completed', 'failed', 'cancelled', 'aborted'))"
            ),
            {"now": utcnow_naive()},
        )
    if result.rowcount:
        logger.info("Released %d budget reservation(s) of prints that finished or were removed", result.rowcount)


_PG_ON_DELETE_CODES = {"CASCADE": "c", "SET NULL": "n"}


async def _pg_set_fk_ondelete(conn, table: str, column: str, parent: str, ondelete: str) -> None:
    """Give the single-column foreign key from *table*.*column* to *parent* the ON DELETE *ondelete*.

    The constraint is replaced under its own name, and only where its rule differs.
    """
    from sqlalchemy import text

    differing = await conn.execute(
        text(
            "SELECT c.conname FROM pg_constraint c "
            "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey) "
            "WHERE c.contype = 'f' AND c.conrelid = CAST(:t AS regclass) "
            "AND c.confrelid = CAST(:p AS regclass) AND array_length(c.conkey, 1) = 1 "
            "AND a.attname = :c AND CAST(c.confdeltype AS text) <> :code"
        ),
        {"t": table, "p": parent, "c": column, "code": _PG_ON_DELETE_CODES[ondelete]},
    )
    for name in differing.scalars().all():
        await conn.execute(text(f'ALTER TABLE {table} DROP CONSTRAINT "{name}"'))
        await conn.execute(
            text(
                f'ALTER TABLE {table} ADD CONSTRAINT "{name}" '
                f"FOREIGN KEY ({column}) REFERENCES {parent}(id) ON DELETE {ondelete}"
            )
        )


# Foreign keys that the migrations adding these columns left out, so a
# PostgreSQL database older than the column has none: (table, column, parent).
# All ON DELETE SET NULL, as the models declare them.
_MISSING_SET_NULL_FKS = (
    ("print_log_entries", "archive_id", "print_archives"),
    ("print_log_entries", "created_by_id", "users"),
    ("print_archives", "library_file_id", "library_files"),
)


async def _migrate_add_missing_set_null_fks(conn) -> None:
    """Add the foreign keys in _MISSING_SET_NULL_FKS where they are missing.

    PostgreSQL only; SQLite can't add a constraint to a table and doesn't
    enforce foreign keys (PRAGMA foreign_keys is off; init_db sweeps orphans
    there instead, core/sqlite_fk). A column that already has a foreign key to
    the parent table, whatever its name, is left alone. Ids left behind by
    deletes without the constraint are cleared first, which is what ON DELETE
    SET NULL would have done, and without which the constraint can't be added.
    """
    from sqlalchemy import text

    if is_sqlite():
        return
    for table, column, parent in _MISSING_SET_NULL_FKS:
        result = await conn.execute(
            text(
                "SELECT 1 FROM pg_constraint c "
                "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey) "
                "WHERE c.contype = 'f' AND c.conrelid = CAST(:t AS regclass) "
                "AND c.confrelid = CAST(:p AS regclass) "
                "AND array_length(c.conkey, 1) = 1 AND a.attname = :c"
            ),
            {"t": table, "p": parent, "c": column},
        )
        if result.first():
            continue
        cleared = await conn.execute(
            text(
                f"UPDATE {table} SET {column} = NULL WHERE {column} IS NOT NULL "  # nosec B608  # table/column/parent from _MISSING_SET_NULL_FKS
                f"AND NOT EXISTS (SELECT 1 FROM {parent} WHERE {parent}.id = {table}.{column})"
            )
        )
        if cleared.rowcount:
            logger.info("Cleared %d %s.%s id(s) of deleted %s rows", cleared.rowcount, table, column, parent)
        await _safe_execute(
            conn,
            f"ALTER TABLE {table} ADD CONSTRAINT {table}_{column}_fkey "
            f"FOREIGN KEY ({column}) REFERENCES {parent}(id) ON DELETE SET NULL",
        )


# Columns that used to be declared DateTime(timezone=True). Every bound datetime
# reaches asyncpg naive (see _strip_tz_from_params), and asyncpg reads a naive
# value for a timestamptz bind as process-local time, so on a host with TZ set
# these were stored shifted by its UTC offset. They are plain DateTime now, like
# every other column; this converts the PostgreSQL columns to match.
_AUTH_DATETIME_COLUMNS = (
    ("users", "password_changed_at"),
    ("auth_ephemeral_tokens", "expires_at"),
    ("auth_ephemeral_tokens", "created_at"),
    ("auth_rate_limit_events", "occurred_at"),
)


async def _migrate_auth_datetimes_to_timestamp(conn) -> None:
    """Convert the auth datetime columns from timestamptz to TIMESTAMP (UTC).

    PostgreSQL only; SQLite has no time zone type. Only a column that is still
    timestamptz is converted: the same USING on a TIMESTAMP column would shift
    it by the session time zone.

    The values already stored keep their offset error (the host's offset at
    write time is not recorded), and that includes password_changed_at on
    installs where the column is already TIMESTAMP: the bind followed the
    model's type, not the column's. So when anything was converted, which
    happens exactly once on an install that ran the old models, every session
    is invalidated (see invalidate_all_sessions).
    """
    from sqlalchemy import text

    if is_sqlite():
        return
    converted = False
    for table, column in _AUTH_DATETIME_COLUMNS:
        result = await conn.execute(
            text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        )
        row = result.fetchone()
        if row and row[0] == "timestamp with time zone":
            await _safe_execute(
                conn,
                f"ALTER TABLE {table} ALTER COLUMN {column} TYPE TIMESTAMP USING ({column} AT TIME ZONE 'UTC')",
            )
            converted = True
    if converted:
        await invalidate_all_sessions(conn)


async def invalidate_all_sessions(conn) -> None:
    """Make every user sign in again and drop every short-lived auth record.

    Sets password_changed_at to now for all users, so every JWT issued before
    is rejected, and deletes the pending auth tokens (reset links, 2FA and OIDC
    state, media/camera/websocket tokens, slicer downloads, connect codes) and
    the rate-limit events, so their counters start from zero. The logout
    blocklist (revoked_jti) is kept. Used once after the auth
    datetime conversion and after every backup restore, where the restored
    rows may carry values written by older code.
    """
    from sqlalchemy import text

    from backend.app.utils.local_time import utcnow_naive

    async with conn.begin_nested():
        await conn.execute(text("UPDATE users SET password_changed_at = :now"), {"now": utcnow_naive()})
        await conn.execute(text("DELETE FROM auth_ephemeral_tokens WHERE token_type <> 'revoked_jti'"))
        await conn.execute(text("DELETE FROM auth_rate_limit_events"))


async def _backfill_snapshot_prices(conn) -> None:
    """Give the energy snapshots taken before #1251 the price set at upgrade.

    Until now every kWh in the Statistics was costed at the price set right
    now, so changing it re-costed all of history. Writing today's price onto
    the existing rows keeps those figures where they stand, and from here on a
    new price applies only to the energy used after it was set.

    The running totals start from the raw counter: at one price throughout,
    the energy to date is the counter and its cost the counter times the price.
    A reset in that old history then shows as a drop, which the Statistics
    treat as nothing, exactly as they already did for the energy figure. One
    UPDATE on both databases, however long the history is.

    Gated to run once: snapshots taken later always carry a price, and a NULL
    one after this has run would mean something else, not "before #1251".
    """
    from sqlalchemy import text

    flag = "_backfill_1251_snapshot_prices_done"

    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already:
            return

        raw = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": "energy_cost_per_kwh"})
        ).scalar_one_or_none()
        try:
            price = float(raw) if raw else 0.15
        except (TypeError, ValueError):
            price = 0.15

        await conn.execute(
            text(
                "UPDATE smart_plug_energy_snapshots "
                "SET price_per_kwh = :p, kwh_to_date = lifetime_kwh, cost_to_date = lifetime_kwh * :p "
                "WHERE price_per_kwh IS NULL"
            ),
            {"p": price},
        )
        await conn.execute(
            text('INSERT INTO settings ("key", value) VALUES (:k, :v)'),
            {"k": flag, "v": "true"},
        )


async def _backfill_library_folder_owners(conn) -> None:
    """Give the folders made before #3201 an owner, or share them.

    Folders had no owner, and every library:read_own user saw all of them. A
    folder whose files, all the way down and trashed ones included, belong to
    one user becomes that user's own folder, hidden from the others. An empty
    folder inside such a folder goes with it, so it doesn't leave a shared
    hole in someone's private tree. Every other folder (empty, several
    uploaders, files without an owner, external, or linked to a project or
    archive) is shared, so it stays visible to everyone as before. So are the
    top-level folders MakerWorld and Manyfold imports land in, which are
    every importer's destination, not one user's folder.

    Gated to run once: after it, a folder without an owner and not shared is
    one an admin chose to make that way.
    """
    from sqlalchemy import text

    flag = "_backfill_3201_folder_owners_done"

    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already:
            return

        folders = (
            await conn.execute(
                text("SELECT id, parent_id, is_external, project_id, archive_id, name FROM library_folders")
            )
        ).all()
        children: dict[int | None, list[int]] = {}
        for fid, parent_id, *_ in folders:
            children.setdefault(parent_id, []).append(fid)
        own_owners: dict[int, set] = {}
        for folder_id, owner_id in (
            await conn.execute(
                text("SELECT DISTINCT folder_id, created_by_id FROM library_files WHERE folder_id IS NOT NULL")
            )
        ).all():
            own_owners.setdefault(folder_id, set()).add(owner_id)

        # Owners of every file in each subtree, deepest folders first.
        subtree_owners: dict[int, set] = {}

        def owners_of(root: int) -> set:
            # ``seen`` guards against a parent_id loop: startup must never hang.
            order: list[int] = []
            seen: set[int] = set()
            stack = [root]
            while stack:
                fid = stack.pop()
                if fid in seen:
                    continue
                seen.add(fid)
                order.append(fid)
                stack.extend(children.get(fid, []))
            for fid in reversed(order):
                if fid not in subtree_owners:
                    acc = set(own_owners.get(fid, set()))
                    for child in children.get(fid, []):
                        acc |= subtree_owners.get(child, set())
                    subtree_owners[fid] = acc
            return subtree_owners[root]

        info = {
            fid: (parent_id, bool(is_ext), project_id, archive_id, name)
            for fid, parent_id, is_ext, project_id, archive_id, name in folders
        }
        # services/model_providers/*/provider.py ``default_folder_name``.
        import_folders = {"MakerWorld", "Manyfold"}
        result: dict[int, int | None] = {}

        # Top down, so an empty folder can follow its parent's owner.
        stack = list(children.get(None, []))
        # Folders whose parent is missing (shouldn't happen with the FK) are roots too.
        stack.extend(
            fid for fid, (parent_id, *_rest) in info.items() if parent_id is not None and parent_id not in info
        )
        while stack:
            fid = stack.pop()
            if fid in result:
                continue
            parent_id, is_ext, project_id, archive_id, name = info[fid]
            owners = owners_of(fid)
            owner = None
            is_import_folder = parent_id is None and name in import_folders
            if not is_ext and project_id is None and archive_id is None and not is_import_folder:
                if len(owners) == 1 and None not in owners:
                    owner = next(iter(owners))
                elif not owners and parent_id is not None:
                    owner = result.get(parent_id)
            result[fid] = owner
            stack.extend(children.get(fid, []))
        for fid in info:
            result.setdefault(fid, None)

        owned = [{"id": fid, "o": owner} for fid, owner in result.items() if owner is not None]
        if owned:
            await conn.execute(
                text("UPDATE library_folders SET created_by_id = :o, shared = FALSE WHERE id = :id"), owned
            )
        shared = [{"id": fid} for fid, owner in result.items() if owner is None]
        if shared:
            await conn.execute(text("UPDATE library_folders SET shared = TRUE WHERE id = :id"), shared)
        await conn.execute(
            text('INSERT INTO settings ("key", value) VALUES (:k, :v)'),
            {"k": flag, "v": "true"},
        )


async def _migrate_confirm_prompt_body_template(conn) -> None:
    """Replace the one-tap verdict URLs in the outcome prompt's body (#1898).

    The first shape of this template put ``{good_url}`` and ``{reject_url}``
    into the message body, where a link unfurler, a mail gateway or a proxy
    reaches them and spends the single-use token before the operator has read
    the question. The body now carries ``{confirm_url}``, which only opens the
    archive in Bambuddy; the capability links travel in the ntfy action buttons
    and the Telegram inline keyboard instead.

    Rewrites only a body that is still the old default verbatim — an admin who
    edited the template keeps their own text. Same shape as the two template
    renames below.
    """
    from sqlalchemy import text

    await conn.execute(
        text("UPDATE notification_templates SET body_template = :new WHERE event_type = :et AND body_template = :old"),
        {
            "new": "{printer}: {filename}\nConfirm: {confirm_url}",
            "et": "print_confirm_request",
            "old": "{printer}: {filename}\nGood: {good_url}\nReject: {reject_url}",
        },
    )


async def _migrate_create_supplier_tables(conn) -> None:
    """Create the supplier tables on databases that predate #2988.

    ``Base.metadata.create_all()`` covers fresh installs; upgrades get the
    tables here, following the ``_migrate_create_finance_tables`` shape.
    ``spool_suppliers`` deliberately has NO ON DELETE CASCADE on the supplier
    side — the API refuses to delete a referenced supplier (409) so
    assignments can never silently orphan.
    """
    if is_sqlite():
        statements = [
            """
            CREATE TABLE IF NOT EXISTS suppliers (
                id INTEGER PRIMARY KEY,
                name VARCHAR(200) NOT NULL,
                name_key VARCHAR(200) NOT NULL,
                website VARCHAR(500),
                customer_number VARCHAR(100),
                note VARCHAR(500),
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS spool_suppliers (
                id INTEGER PRIMARY KEY,
                spool_id INTEGER NOT NULL REFERENCES spool(id) ON DELETE CASCADE,
                supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
                supplier_article_number VARCHAR(100),
                quoted_price_per_kg FLOAT,
                is_purchase_source BOOLEAN NOT NULL DEFAULT 0,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_spool_suppliers_spool_supplier UNIQUE (spool_id, supplier_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS spoolman_spool_suppliers (
                id INTEGER PRIMARY KEY,
                spoolman_spool_id INTEGER NOT NULL,
                supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
                supplier_article_number VARCHAR(100),
                quoted_price_per_kg FLOAT,
                is_purchase_source BOOLEAN NOT NULL DEFAULT 0,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_spoolman_spool_suppliers_pair UNIQUE (spoolman_spool_id, supplier_id)
            )
            """,
        ]
    else:
        statements = [
            """
            CREATE TABLE IF NOT EXISTS suppliers (
                id SERIAL PRIMARY KEY,
                name VARCHAR(200) NOT NULL,
                name_key VARCHAR(200) NOT NULL,
                website VARCHAR(500),
                customer_number VARCHAR(100),
                note VARCHAR(500),
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS spool_suppliers (
                id SERIAL PRIMARY KEY,
                spool_id INTEGER NOT NULL REFERENCES spool(id) ON DELETE CASCADE,
                supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
                supplier_article_number VARCHAR(100),
                quoted_price_per_kg FLOAT,
                is_purchase_source BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_spool_suppliers_spool_supplier UNIQUE (spool_id, supplier_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS spoolman_spool_suppliers (
                id SERIAL PRIMARY KEY,
                spoolman_spool_id INTEGER NOT NULL,
                supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
                supplier_article_number VARCHAR(100),
                quoted_price_per_kg FLOAT,
                is_purchase_source BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_spoolman_spool_suppliers_pair UNIQUE (spoolman_spool_id, supplier_id)
            )
            """,
        ]
    for statement in statements:
        await _safe_execute(conn, statement)
    # The model declares index=True on these; fresh installs get them from
    # create_all(), migrated databases need them spelled out.
    await _safe_execute(conn, "CREATE INDEX IF NOT EXISTS ix_suppliers_name ON suppliers (name)")
    await _migrate_supplier_name_key(conn)
    await _safe_execute(conn, "CREATE INDEX IF NOT EXISTS ix_spool_suppliers_spool_id ON spool_suppliers (spool_id)")
    await _safe_execute(
        conn, "CREATE INDEX IF NOT EXISTS ix_spool_suppliers_supplier_id ON spool_suppliers (supplier_id)"
    )
    await _safe_execute(
        conn,
        "CREATE INDEX IF NOT EXISTS ix_spoolman_spool_suppliers_spoolman_spool_id"
        " ON spoolman_spool_suppliers (spoolman_spool_id)",
    )
    await _safe_execute(
        conn,
        "CREATE INDEX IF NOT EXISTS ix_spoolman_spool_suppliers_supplier_id ON spoolman_spool_suppliers (supplier_id)",
    )


async def _migrate_supplier_name_key(conn) -> None:
    """Backfill ``suppliers.name_key`` and collapse case-insensitive duplicates (#2988).

    The unique index cannot simply be created: a database written by an
    earlier build of this branch is allowed to hold two suppliers whose names
    differ only in case, and ``CREATE UNIQUE INDEX`` refuses to build over
    them. ``_safe_execute`` re-raises that IntegrityError, which would abort
    startup with no route to recovery from the UI — the same trap
    ``_migrate_location_ha_sensor_unique_binding`` clears first.

    Colliding rows are merged rather than deleted, because a supplier is
    referenced: the oldest row wins (it is the one assignments and the CSV
    import already resolved to), its empty fields are filled from the
    duplicate, every assignment is re-pointed to it, and only then is the
    duplicate dropped. An assignment the surviving row already holds for the
    same spool is dropped instead of re-pointed — the (spool, supplier) pair
    is unique.
    """
    from sqlalchemy import text

    from backend.app.models.supplier import supplier_name_key

    # Only a table written by an earlier build of this branch lacks the column
    # (the CREATE TABLE above declares it NOT NULL). ADD COLUMN cannot carry
    # NOT NULL without a default, so it is added nullable, backfilled below and
    # tightened afterwards where the database can do that in place.
    await _safe_execute(conn, "ALTER TABLE suppliers ADD COLUMN name_key VARCHAR(200)")

    async with conn.begin_nested():
        rows = (
            await conn.execute(
                text("SELECT id, name, name_key, website, customer_number, note FROM suppliers ORDER BY id")
            )
        ).fetchall()
        kept: dict[str, int] = {}
        for row in rows:
            key = supplier_name_key(row.name or "")
            winner_id = kept.get(key)
            if winner_id is None:
                kept[key] = row.id
                if row.name_key != key:
                    await conn.execute(
                        text("UPDATE suppliers SET name_key = :key WHERE id = :id"),
                        {"key": key, "id": row.id},
                    )
                continue
            params = {"keep": winner_id, "drop": row.id}
            await conn.execute(
                text(
                    "DELETE FROM spool_suppliers WHERE supplier_id = :drop AND spool_id IN "
                    "(SELECT spool_id FROM spool_suppliers WHERE supplier_id = :keep)"
                ),
                params,
            )
            await conn.execute(text("UPDATE spool_suppliers SET supplier_id = :keep WHERE supplier_id = :drop"), params)
            await conn.execute(
                text(
                    "DELETE FROM spoolman_spool_suppliers WHERE supplier_id = :drop AND spoolman_spool_id IN "
                    "(SELECT spoolman_spool_id FROM spoolman_spool_suppliers WHERE supplier_id = :keep)"
                ),
                params,
            )
            await conn.execute(
                text("UPDATE spoolman_spool_suppliers SET supplier_id = :keep WHERE supplier_id = :drop"), params
            )
            await conn.execute(
                text(
                    "UPDATE suppliers SET website = COALESCE(website, :website), "
                    "customer_number = COALESCE(customer_number, :customer_number), "
                    "note = COALESCE(note, :note) WHERE id = :keep"
                ),
                {
                    "website": row.website,
                    "customer_number": row.customer_number,
                    "note": row.note,
                    "keep": winner_id,
                },
            )
            await conn.execute(text("DELETE FROM suppliers WHERE id = :drop"), {"drop": row.id})
            logger.info("Merged duplicate supplier %r (id=%s) into id=%s", row.name, row.id, winner_id)

    # Superseded by ix_suppliers_name_key: lower(name) folds ASCII only, so it
    # never enforced the rule for non-ASCII names in the first place.
    await _safe_execute(conn, "DROP INDEX IF EXISTS uq_suppliers_name_lower")
    await _safe_execute(conn, "CREATE UNIQUE INDEX IF NOT EXISTS ix_suppliers_name_key ON suppliers (name_key)")
    # NULLs never collide in a unique index, so the guarantee belongs in the
    # schema, as create_all() declares it on fresh installs. Every row has a
    # key by now. SQLite cannot alter a column in place; there the ORM hook on
    # Supplier.name is what writes it.
    if not is_sqlite():
        await _safe_execute(conn, "ALTER TABLE suppliers ALTER COLUMN name_key SET NOT NULL")


async def _migrate_rename_ha_sensor_alert_template(conn) -> None:
    """Rename the ha_sensor_alert template to "Printer Sensor Alert" (#2824).

    Renames only if ``name`` is still the old default — an admin who renamed
    the template themselves keeps their custom name.
    """
    from sqlalchemy import text

    await conn.execute(
        text("UPDATE notification_templates SET name = :new WHERE event_type = :et AND name = :old"),
        {"new": "Printer Sensor Alert", "et": "ha_sensor_alert", "old": "Home Assistant Sensor Alert"},
    )


_STOCK_ALERT_TEMPLATE_BODIES = {
    "stock_reorder_alert": (
        "{material} ({brand}) has reached the reorder point.\nStock: {stock_g}g | Rate: {rate_g_day}g/day | Days left: {days_left}d\nReorder now to avoid a stock break.",
        "{material} {subtype} {color} ({brand}) has reached the reorder point.\nStock: {stock_g}g | Rate: {rate_g_day}g/day | Days left: {days_left}d\nReorder now to avoid a stock break.",
    ),
    "stock_break_alert": (
        "{material} ({brand}) will run out before replenishment arrives.\nStock: {stock_g}g | Rate: {rate_g_day}g/day | Lead time: {lead_time_days}d\nOnly {days_left}d of stock remaining — order immediately.",
        "{material} {subtype} {color} ({brand}) will run out before replenishment arrives.\nStock: {stock_g}g | Rate: {rate_g_day}g/day | Lead time: {lead_time_days}d\nOnly {days_left}d of stock remaining — order immediately.",
    ),
}


async def _migrate_stock_alert_template_sku_variables(conn) -> None:
    """Give the stock alert templates {subtype} and {color} (#2955).

    Updates a body only while it is still the shipped default, so an admin's own
    wording is kept.
    """
    from sqlalchemy import text

    for event_type, (old, new) in _STOCK_ALERT_TEMPLATE_BODIES.items():
        await conn.execute(
            text(
                "UPDATE notification_templates SET body_template = :new WHERE event_type = :et AND body_template = :old"
            ),
            {"new": new, "et": event_type, "old": old},
        )


_PASSWORD_RESET_TEMPLATE_BODY = (
    "Hello {username},\n\nYour password has been reset.\nNew Password: {password}\n\nLogin at: {login_url}",
    "Hello {username},\n\nA password reset was requested for your {app_name} account. If you did not request it, you can ignore this email: your password has not been changed.\n\nSet a new password with the link below (valid for 1 hour, usable once):",
)


async def _migrate_password_reset_template_link(conn) -> None:
    """Reword the Password Reset template for the reset link, not a new password.

    Updates the body only while it is still the old shipped default, so an
    admin's own wording is kept.
    """
    from sqlalchemy import text

    old, new = _PASSWORD_RESET_TEMPLATE_BODY
    await conn.execute(
        text("UPDATE notification_templates SET body_template = :new WHERE event_type = :et AND body_template = :old"),
        {"new": new, "et": "password_reset", "old": old},
    )


_WELCOME_TEMPLATE_BODY = (
    "Welcome {username}!\n\nYour account has been created.\nUsername: {username}\nPassword: {password}\n\nLogin at: {login_url}",
    "Welcome {username}!\n\nYour {app_name} account has been created. Please change your password after your first login.\n\nLogin at: {login_url}\n\nYour login details:",
)


async def _migrate_welcome_template_without_password(conn) -> None:
    """Take the password out of the Welcome Email template's default text.

    Updates the body only while it is still the old shipped default, so an
    admin's own wording is kept.
    """
    from sqlalchemy import text

    old, new = _WELCOME_TEMPLATE_BODY
    await conn.execute(
        text("UPDATE notification_templates SET body_template = :new WHERE event_type = :et AND body_template = :old"),
        {"new": new, "et": "user_created", "old": old},
    )


async def _migrate_ai_failure_detection_template(conn) -> None:
    """Replace the legacy confidence-only AI body while preserving custom text."""
    from sqlalchemy import text

    from backend.app.models.notification_template import DEFAULT_TEMPLATES

    default = next(t for t in DEFAULT_TEMPLATES if t["event_type"] == "ai_failure_detection")
    await conn.execute(
        text("UPDATE notification_templates SET body_template = :new WHERE event_type = :et AND body_template = :old"),
        {
            "new": default["body_template"],
            "et": "ai_failure_detection",
            "old": "{printer}: {task_name}\nConfidence: {confidence}\nAction taken: {action}",
        },
    )


async def _migrate_location_ha_sensor_unique_binding(conn) -> None:
    """Unique index on location_ha_sensors (location_id, entity_id) (#2824).

    Same name and shape as the Index in the model, so fresh installs (which
    get it from create_all) and upgraded ones end up identical.

    Rows that already violate it — duplicates slipped in through the pre-index
    race — are collapsed to the oldest row first, because CREATE UNIQUE INDEX
    refuses to build over duplicates and _safe_execute would re-raise that,
    aborting startup. The oldest row wins: it is the one the card and the
    poller cache were already keyed on.
    """
    from sqlalchemy import text

    async with conn.begin_nested():
        await conn.execute(
            text(
                "DELETE FROM location_ha_sensors WHERE id NOT IN ("
                "SELECT MIN(id) FROM location_ha_sensors GROUP BY location_id, entity_id)"
            )
        )
    await _safe_execute(
        conn,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_location_ha_sensors_location_entity "
        "ON location_ha_sensors (location_id, entity_id)",
    )


async def _migrate_printer_maintenance_unique(conn) -> None:
    """Unique index on printer_maintenance (printer_id, maintenance_type_id) (FO-C14).

    A printer's maintenance rows are created on first read with no constraint,
    so two concurrent reads could each create one. Same name and shape as the
    Index in the model, so fresh and upgraded databases end up identical.

    Duplicates are merged first, since CREATE UNIQUE INDEX refuses to build
    over them: the most recently performed row is kept (the highest id, the
    one the page showed, when none was performed), and the history of the
    others moves onto it.
    """
    from sqlalchemy import text

    async with conn.begin_nested():
        rows = (
            await conn.execute(
                text(
                    "SELECT id, printer_id, maintenance_type_id, last_performed_at FROM printer_maintenance "
                    "WHERE (printer_id, maintenance_type_id) IN ("
                    "SELECT printer_id, maintenance_type_id FROM printer_maintenance "
                    "GROUP BY printer_id, maintenance_type_id HAVING COUNT(*) > 1)"
                )
            )
        ).all()
        groups: dict[tuple[int, int], list] = {}
        for row in rows:
            groups.setdefault((row.printer_id, row.maintenance_type_id), []).append(row)
        for group in groups.values():
            # Latest performance first; never-performed rows last, oldest first.
            performed = sorted(
                (r for r in group if r.last_performed_at is not None), key=lambda r: str(r.last_performed_at)
            )
            # Never performed: the highest id, the row the page showed (it
            # kept the last one read) and so the one holding the user's settings.
            keep = performed[-1] if performed else max(group, key=lambda r: r.id)
            for row in group:
                if row.id == keep.id:
                    continue
                await conn.execute(
                    text(
                        "UPDATE maintenance_history SET printer_maintenance_id = :keep WHERE printer_maintenance_id = :gone"
                    ),
                    {"keep": keep.id, "gone": row.id},
                )
                await conn.execute(text("DELETE FROM printer_maintenance WHERE id = :gone"), {"gone": row.id})
    await _safe_execute(
        conn,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_printer_maintenance_printer_type "
        "ON printer_maintenance (printer_id, maintenance_type_id)",
    )


async def _migrate_normalize_printer_locations(conn) -> None:
    """Trim printer locations and store a blank one as NULL (#2962).

    Nothing trimmed ``printers.location`` before, so "Workshop " and "Workshop"
    could both be stored, and "" sat next to NULL for "no location". The
    Printer Locations API trims every name it is given, so an untrimmed stored
    value could never be matched to rename or delete it. Queue items'
    ``target_location`` is trimmed the same way, so model-based jobs keep
    matching their printers exactly. Idempotent: only rows that change are
    touched.
    """
    from sqlalchemy import text

    async with conn.begin_nested():
        for table, column in (("printers", "location"), ("print_queue", "target_location")):
            await conn.execute(
                text(f"UPDATE {table} SET {column} = NULL WHERE {column} IS NOT NULL AND TRIM({column}) = ''")  # noqa: S608  # nosec B608  # fixed identifiers
            )
            await conn.execute(
                text(
                    f"UPDATE {table} SET {column} = TRIM({column}) WHERE {column} IS NOT NULL AND {column} <> TRIM({column})"  # noqa: S608  # nosec B608  # fixed identifiers
                )
            )


async def _migrate_drop_ams_slot_locations(conn) -> None:
    """Remove imported AMS slot markers from the storage-location catalogue.

    Bambuddy used to record which slot a spool was loaded into by writing
    "<printer> - AMS A1" into Spoolman's ``location`` field. That writer went
    away when Storage Location became something the user picks (#1114), but the
    strings stayed on people's Spoolman spools, and
    ``sync_locations_from_spoolman`` imported every distinct one -- so a printer
    slot turned up in the Storage Location dropdown as somewhere to put a spool
    away. Worse, they could not be cleared by hand: the delete route refuses a
    location that has spools, and in Spoolman mode it counts them by matching
    that same string, so every marker still on a loaded spool answered 409.

    The import now skips them (``is_ams_slot_location``); this clears the ones
    already in the catalogue. A row is only deleted when no spool in this
    database points at it -- neither by ``location_id`` nor by a legacy
    free-text ``storage_location`` -- so an internal-mode user who has
    deliberately filed spools under such a name keeps it, dropdown entry and
    all.

    Spools in Spoolman are not consulted and not touched: their ``location``
    strings are the user's data on the user's server, and one that still reads
    "H2D-1 - AMS A1" in the inventory list is telling the truth about what
    Spoolman holds. It simply stops being offered as a destination, which is
    the whole point -- those are exactly the markers this cleans up.
    """
    from sqlalchemy import text

    from backend.app.services.location_service import is_ams_slot_location, location_name_key

    flag = "_cleanup_ams_slot_locations_done"

    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already:
            return

        rows = (await conn.execute(text("SELECT id, name FROM locations"))).fetchall()
        removed = []
        for row in rows:
            if not is_ams_slot_location(row.name):
                continue
            in_use = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM spool WHERE location_id = :id "
                        "OR LOWER(TRIM(COALESCE(storage_location, ''))) = :key"
                    ),
                    {"id": row.id, "key": location_name_key(row.name)},
                )
            ).scalar_one()
            if in_use:
                continue
            await conn.execute(text("DELETE FROM locations WHERE id = :id"), {"id": row.id})
            removed.append(row.name)

        if removed:
            logger.info(
                "Removed %d AMS slot marker(s) from the storage-location catalogue: %s",
                len(removed),
                ", ".join(sorted(removed)),
            )

        await conn.execute(
            text('INSERT INTO settings ("key", value) VALUES (:k, :v)'),
            {"k": flag, "v": "true"},
        )


async def _migrate_repair_rfid_core_weight(conn) -> None:
    """Correct the tare of RFID-added spools that took the wrong catalogue row (#2909).

    A Bambu roll arrives on the 250 g Low Temp spool, but the lookup that gave
    an auto-added spool its ``core_weight`` asked for the first row whose name
    starts "Bambu Lab" and took whatever came back. There are three, and which
    one is first is up to the database: SQLite returns insertion order in
    practice, Postgres promises nothing once the table has seen an update. So
    the same roll could be recorded with a 216 g High Temp tare on one install
    and correctly on another, and the reporting instance here got 216.

    The tare is not cosmetic. A spool weighed on SpoolBuddy has its remaining
    filament worked out as ``scale reading - core_weight``, so a 34 g low tare
    credits the roll with 34 g of filament that is not there and writes a
    ``weight_used`` 34 g short. That error is a constant: every later print
    adds to ``weight_used`` on top of it, so adding the difference back is an
    exact repair however much has been printed since. Only rows that have
    actually been weighed carry it -- a spool that was never on the scale has
    a ``weight_used`` derived from the AMS remaining percentage, which the tare
    never touched.

    Which rows: ``data_origin = 'rfid_auto'`` narrows it to spools this code
    path created, and a ``core_weight`` matching one of the *other* Bambu
    catalogue rows is the signature of the broken lookup. Reading the weights
    out of the catalogue rather than hardcoding 216 and 253 keeps it correct on
    an install whose catalogue has been edited.

    One case cannot be told apart and is stated rather than hidden: a user who
    moved an RFID roll onto a genuine High Temp spool and set its tare to 216
    by hand looks identical to a row the lookup got wrong, and is normalised
    with them. Keying on ``core_weight_catalog_id IS NULL`` instead would not
    have rescued them -- the spool form's weight picker auto-selects the only
    catalogue row matching the weight and writes its id on the next save, so
    that column says only whether the form was ever opened.

    Gated to run exactly once via a settings flag, so a user who deliberately
    sets one of these tares afterwards keeps it.
    """
    from sqlalchemy import bindparam, text

    # The same two values the creating path uses, imported rather than repeated:
    # a repair that looked for a different row than the code writes would leave
    # the tare it was built to correct in place. Imported inside the function to
    # keep this module free of a service-layer dependency at import time.
    from backend.app.services.spool_tag_matcher import (
        BAMBU_PLASTIC_SPOOL_CATALOG_NAME,
        BAMBU_PLASTIC_SPOOL_CORE_WEIGHT,
    )

    flag = "_backfill_2909_rfid_core_weight_done"

    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already:
            return

        # The row that names the spool an RFID roll actually arrives on. Its
        # absence is not an error -- a catalogue the user has pruned still gets
        # the documented default.
        correct = (
            await conn.execute(
                text("SELECT id, weight FROM spool_catalog WHERE UPPER(name) = :name ORDER BY id LIMIT 1"),
                {"name": BAMBU_PLASTIC_SPOOL_CATALOG_NAME.upper()},
            )
        ).fetchone()
        correct_id = correct[0] if correct else None
        correct_weight = correct[1] if correct else BAMBU_PLASTIC_SPOOL_CORE_WEIGHT

        bambu_weights = {
            row[0]
            for row in (
                await conn.execute(
                    text("SELECT weight FROM spool_catalog WHERE UPPER(name) LIKE :prefix"),
                    {"prefix": "BAMBU LAB%"},
                )
            ).fetchall()
        }
        wrong_weights = sorted(bambu_weights - {correct_weight})

        repaired = 0
        reweighed = 0
        if wrong_weights:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, core_weight, label_weight, weight_used, last_weighed_at FROM spool "
                        "WHERE data_origin = 'rfid_auto' AND core_weight IN :wrong"
                    ).bindparams(bindparam("wrong", expanding=True)),
                    {"wrong": wrong_weights},
                )
            ).fetchall()

            for row in rows:
                delta = correct_weight - row.core_weight
                weight_used = row.weight_used or 0.0
                if row.last_weighed_at is not None:
                    weight_used = min(max(0.0, weight_used + delta), float(row.label_weight or 0))
                    reweighed += 1
                await conn.execute(
                    text(
                        "UPDATE spool SET core_weight = :cw, core_weight_catalog_id = :cid, "
                        "weight_used = :wu WHERE id = :id"
                    ),
                    {"cw": correct_weight, "cid": correct_id, "wu": weight_used, "id": row.id},
                )
                repaired += 1

        if repaired:
            logger.info(
                "[#2909] Corrected the spool tare on %d RFID-added spool(s) to %d g; "
                "%d of them had been weighed and had their used weight adjusted with it",
                repaired,
                correct_weight,
                reweighed,
            )

        # Marked done even when nothing matched, so the one-shot never reopens
        # a tare the user has since set for themselves.
        await conn.execute(
            text('INSERT INTO settings ("key", value) VALUES (:k, :v)'),
            {"k": flag, "v": "true"},
        )


async def _migrate_relabel_bambu_silk_plus_colors(conn) -> None:
    """File the seeded Bambu PLA Silk+ colours under "PLA Silk+".

    They were seeded as "PLA Silk", the line the AMS reports for the Dual/Tri
    Color silk, while a single-colour Silk+ roll reports "PLA Silk+". The RFID
    lookup compares that string with the catalogue's material, so every Silk+
    roll arrived without a colour name. The catalogue is only seeded when it is
    empty, so an existing install keeps the old rows until this relabels them.

    Only rows that are still exactly a seeded entry (Bambu Lab, same name, same
    hex, "PLA Silk") move; a row the user edited or added stays. One-shot, so a
    row the user files back under "PLA Silk" afterwards stays there.
    """
    from sqlalchemy import text

    from backend.app.core.catalog_defaults import DEFAULT_COLOR_CATALOG

    flag = "_migrate_silk_plus_catalog_done"
    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already:
            return
        moved = 0
        for manufacturer, color_name, hex_color, material in DEFAULT_COLOR_CATALOG:
            if manufacturer != "Bambu Lab" or material != "PLA Silk+":
                continue
            result = await conn.execute(
                text(
                    "UPDATE color_catalog SET material = 'PLA Silk+' "
                    "WHERE manufacturer = 'Bambu Lab' AND material = 'PLA Silk' "
                    "AND color_name = :name AND UPPER(hex_color) = :hex"
                ),
                {"name": color_name, "hex": hex_color.upper()},
            )
            moved += result.rowcount or 0
        if moved:
            logger.info("Filed %d Bambu Lab catalogue colour(s) under PLA Silk+", moved)
        await conn.execute(text('INSERT INTO settings ("key", value) VALUES (:k, :v)'), {"k": flag, "v": "true"})


async def _migrate_fill_rfid_color_names(conn) -> None:
    """Give RFID-added Bambu spools without a colour name the catalogue's name.

    The spools the Silk+ mislabel (``_migrate_relabel_bambu_silk_plus_colors``)
    left unnamed, and any other RFID roll whose colour the catalogue holds now.
    The lookup is the RFID path's own: Bambu Lab, the hex, and the product line
    the AMS reported, which the spool stores as material + subtype ("PLA" +
    "Silk+"). A spool whose subtype the create path rewrote (Gradient, Dual or
    Tri Color) does not rebuild its reported line and stays as it is, as does a
    clear roll -- the create path names those "Clear" without the catalogue.

    Only empty names are filled, never one the user set. One-shot.
    """
    from sqlalchemy import text

    flag = "_backfill_rfid_color_names_done"
    async with conn.begin_nested():
        already = (
            await conn.execute(text('SELECT value FROM settings WHERE "key" = :k'), {"k": flag})
        ).scalar_one_or_none()
        if already:
            return
        spools = (
            await conn.execute(
                text(
                    "SELECT id, material, subtype, rgba, extra_colors, effect_type FROM spool "
                    "WHERE data_origin = 'rfid_auto' AND brand = 'Bambu Lab' "
                    "AND (color_name IS NULL OR color_name = '') AND rgba IS NOT NULL"
                )
            )
        ).fetchall()
        named = 0
        for spool in spools:
            rgba = spool.rgba or ""
            if len(rgba) < 6 or (len(rgba) == 8 and rgba[6:8] == "00"):
                continue
            line = f"{spool.material} {spool.subtype}" if spool.subtype else (spool.material or "")
            entry = (
                await conn.execute(
                    text(
                        "SELECT color_name, extra_colors, effect_type FROM color_catalog "
                        "WHERE UPPER(manufacturer) = 'BAMBU LAB' AND UPPER(hex_color) = :hex "
                        "AND UPPER(material) = :line ORDER BY id LIMIT 1"
                    ),
                    {"hex": f"#{rgba[:6].upper()}", "line": line.upper()},
                )
            ).fetchone()
            if entry is None:
                continue
            await conn.execute(
                text(
                    "UPDATE spool SET color_name = :name, "
                    "extra_colors = COALESCE(extra_colors, :extra), effect_type = COALESCE(effect_type, :effect) "
                    "WHERE id = :id"
                ),
                {"name": entry.color_name, "extra": entry.extra_colors, "effect": entry.effect_type, "id": spool.id},
            )
            named += 1
        if named:
            logger.info("Named %d RFID-added spool(s) from the colour catalogue", named)
        await conn.execute(text('INSERT INTO settings ("key", value) VALUES (:k, :v)'), {"k": flag, "v": "true"})


async def _migrate_backfill_variant_groups(conn) -> None:
    """Build variant groups from the slice provenance already on disk (#671 / #2570).

    ``sliced_from_library_file_id`` has been stamped into ``file_metadata`` by the
    Slice button (routes/library.py) and the pipeline runner (routes/pipeline_runs.py)
    since those features shipped, and until now nothing ever read it back — the
    link existed but was inert. This promotes it to real group membership so an
    existing library arrives with its slice sets already grouped instead of
    requiring the user to re-declare by hand what Bambuddy itself recorded.

    Only sources with **two or more** sliced children carrying **distinct**
    ``sliced_for_model`` values produce a group:

    - Fewer than two candidates is not a choice, and a one-member group would
      change nothing at print time while creating a row per sliced file in every
      library on earth.
    - Two children sliced for the same printer are not alternatives — the
      resolver has no basis to prefer one, so grouping them would turn a
      harmless duplicate into an arbitrary pick. Those sources are skipped
      whole; the user can still group them by hand and choose an order.

    The unsliced source file is deliberately not a member. It has no
    ``sliced_for_model``, so it can never be a dispatch candidate; showing it
    alongside its variants is a File Manager listing concern, which is out of
    scope.

    Idempotent: only files with no group yet are considered, so a re-run after a
    partial apply resumes rather than duplicating, and a user who has since
    ungrouped files by hand does not get them silently regrouped.
    """
    from sqlalchemy import text

    from backend.app.models.library import FileVariantGroup

    if is_sqlite():
        source_expr = "json_extract(file_metadata, '$.sliced_from_library_file_id')"
        model_expr = "json_extract(file_metadata, '$.sliced_for_model')"
    else:
        # file_metadata is JSON, not JSONB — cast before using the -> operators,
        # matching _migrate_drop_library_print_name above.
        source_expr = "file_metadata::jsonb->>'sliced_from_library_file_id'"
        model_expr = "file_metadata::jsonb->>'sliced_for_model'"

    async with conn.begin_nested():
        # nosec B608  # the only interpolated fragments are the two dialect
        # literals assigned directly above; both branches are constants and no
        # caller value reaches this string. They are JSON *expressions*, not
        # values, so a bind parameter cannot express them.
        rows = (
            await conn.execute(
                text(
                    f"SELECT id, {source_expr} AS source_id, {model_expr} AS model "  # nosec B608
                    "FROM library_files "
                    f"WHERE {source_expr} IS NOT NULL AND {model_expr} IS NOT NULL "
                    "AND variant_group_id IS NULL AND deleted_at IS NULL "
                    "ORDER BY id"
                )
            )
        ).fetchall()

        by_source: dict[str, list[tuple[int, str]]] = {}
        for file_id, source_id, model in rows:
            by_source.setdefault(str(source_id), []).append((file_id, str(model)))

        for source_id, members in by_source.items():
            if len(members) < 2:
                continue
            models = [m for _, m in members]
            if len(set(models)) != len(models):
                # Same printer sliced twice — ambiguous, leave it to the user.
                continue

            # Name the group after the source file when it is still around; its
            # filename is what the user recognises. A deleted source leaves the
            # variants perfectly usable, so fall back rather than skip.
            name_row = (
                await conn.execute(
                    text("SELECT filename FROM library_files WHERE id = :sid"),
                    {"sid": int(source_id)},
                )
            ).fetchone()
            group_name = name_row[0] if name_row else f"{members[0][1]} + {len(members) - 1} more"

            result = await conn.execute(FileVariantGroup.__table__.insert().values(name=group_name))
            group_id = result.inserted_primary_key[0]

            for position, (file_id, _model) in enumerate(members):
                await conn.execute(
                    text("UPDATE library_files SET variant_group_id = :gid, variant_position = :pos WHERE id = :fid"),
                    {"gid": group_id, "pos": position, "fid": file_id},
                )


_USER_PRINT_TEMPLATE_RENAMES: tuple[tuple[str, str, str], ...] = (
    ("user_print_start", "User Print Started", "User Print Started Email"),
    ("user_print_complete", "User Print Completed", "User Print Completed Email"),
    ("user_print_failed", "User Print Failed", "User Print Failed Email"),
    ("user_print_stopped", "User Print Stopped", "User Print Stopped Email"),
)


async def _migrate_rename_user_print_template_names(conn) -> None:
    """Append " Email" to the four ``user_print_*`` notification template names (#1792).

    The provider-level "Print Completed" and the per-user "User Print Completed"
    rows were visually indistinguishable in the Message Templates list because
    the seed name lacked the suffix that the EVENT_NAMES display map in
    routes/notification_templates.py already uses ("User Print Completed Email").

    Renames only rows where ``name`` is still the old default — admins who
    renamed the template themselves keep their custom name. Standard SQL
    UPDATE works on both SQLite and Postgres.
    """
    from sqlalchemy import text

    async with conn.begin_nested():
        for event_type, old_name, new_name in _USER_PRINT_TEMPLATE_RENAMES:
            await conn.execute(
                text("UPDATE notification_templates SET name = :new WHERE event_type = :et AND name = :old"),
                {"new": new_name, "et": event_type, "old": old_name},
            )


async def _migrate_clear_bug_report_emails(conn) -> None:
    """Clear the reporter emails stored with past bug reports.

    Every report kept the email it was sent with, and nothing ever read or
    purged the table; the email only needs to reach the relay. Repeatable:
    nothing writes one any more.
    """
    from sqlalchemy import text

    async with conn.begin_nested():
        await conn.execute(text("UPDATE bug_reports SET reporter_email = NULL WHERE reporter_email IS NOT NULL"))


async def seed_notification_templates():
    """Seed default notification templates if they don't exist."""
    from sqlalchemy import select

    from backend.app.models.notification_template import DEFAULT_TEMPLATES, NotificationTemplate

    async with async_session() as session:
        # Get existing template event types
        result = await session.execute(select(NotificationTemplate.event_type))
        existing_types = {row[0] for row in result.fetchall()}

        if not existing_types:
            # No templates exist - insert all defaults
            for template_data in DEFAULT_TEMPLATES:
                template = NotificationTemplate(
                    event_type=template_data["event_type"],
                    name=template_data["name"],
                    title_template=template_data["title_template"],
                    body_template=template_data["body_template"],
                    is_default=True,
                )
                session.add(template)
        else:
            # Templates exist - only add missing ones
            for template_data in DEFAULT_TEMPLATES:
                if template_data["event_type"] not in existing_types:
                    template = NotificationTemplate(
                        event_type=template_data["event_type"],
                        name=template_data["name"],
                        title_template=template_data["title_template"],
                        body_template=template_data["body_template"],
                        is_default=True,
                    )
                    session.add(template)

        await session.commit()


# Groups holding any of these before #1620 could queue, start or run jobs that
# went ahead on their own, so the upgrade lets them keep doing that.
_QUEUE_REVIEW_BACKFILL_FROM = frozenset(
    {"queue:create", "queue:update_own", "queue:update_all", "printers:control", "pipelines:run"}
)


async def seed_default_groups():
    """Seed default groups and migrate existing users to appropriate groups.

    Creates the default system groups (Administrators, Operators, Viewers) if they
    don't exist, then migrates existing users:
    - Users with role='admin' -> Administrators group
    - Users with role='user' -> Operators group

    Also migrates old permissions to new ownership-based permissions (Issue #205).
    """
    import logging

    from sqlalchemy import select

    from backend.app.core.permissions import ALL_PERMISSIONS, DEFAULT_GROUPS
    from backend.app.models.group import Group
    from backend.app.models.settings import Settings
    from backend.app.models.user import ADMIN_GROUP_NAME, User

    logger = logging.getLogger(__name__)

    # Map old permissions to new ones for migration
    # Administrators get *_all permissions, Operators get *_own permissions.
    #
    # NOTE on the read-flag asymmetry: write permissions (`update`, `delete`,
    # `reprint`) are removed from the legacy flag and remapped to the OWN/ALL
    # split — the legacy flag is dead on the API side. Read permissions are
    # different: the frontend still gates UI actions (download buttons in
    # ArchivesPage, preview button in FileManagerPage) on the LEGACY
    # `archives:read` / `library:read` / `queue:read` strings. For admin we
    # therefore keep the legacy flag (the `*_all` companion gets added via the
    # backfill block below). For non-admin roles the legacy IS renamed to
    # `_own` — that closes the IDOR (operators with a custom `archives:read`
    # row can no longer read cross-user data) and the UI gates degrade to
    # disabled-button state until the frontend is migrated to also accept
    # `_own` (separate change). See maziggy/bambuddy-security #2.
    PERMISSION_MIGRATION_ALL = {
        "queue:update": "queue:update_all",
        "queue:delete": "queue:delete_all",
        "archives:update": "archives:update_all",
        "archives:delete": "archives:delete_all",
        "archives:reprint": "archives:reprint_all",
        "library:update": "library:update_all",
        "library:delete": "library:delete_all",
    }

    PERMISSION_MIGRATION_OWN = {
        "queue:update": "queue:update_own",
        "queue:delete": "queue:delete_own",
        # Read permissions: any role NOT flagged as Administrator gets
        # ownership-scoped reads. Pre-existing custom roles with the legacy
        # `*:read` flag silently saw every user's items; the OWN variant
        # closes that IDOR. Roles that genuinely need cross-user visibility
        # must be re-granted `*:read_all` explicitly by an administrator
        # after upgrade — fail-closed by default (per CWE-636).
        "queue:read": "queue:read_own",
        "archives:update": "archives:update_own",
        "archives:delete": "archives:delete_own",
        "archives:reprint": "archives:reprint_own",
        "archives:read": "archives:read_own",
        "library:update": "library:update_own",
        "library:delete": "library:delete_own",
        "library:read": "library:read_own",
    }

    FINANCE_PERMISSION_MIGRATION = {
        "finance:read_own": "cost_centers:read_own",
        "finance:read_all": "cost_centers:read_all",
        "finance:transactions:create": "cost_centers:modify",
        "finance:create_transactions": "cost_centers:modify",
        "finance:createTransactions:create": "cost_centers:modify",
        "finance:cost_centers:create": "cost_centers:create",
        "finance:cost_centers:update": "cost_centers:modify",
        "finance:cost_centers:assign_users": "cost_centers:modify",
        "finance:budgets:update": "cost_centers:modify",
    }

    async with async_session() as session:
        # Get existing groups
        result = await session.execute(select(Group))
        existing_groups = {group.name: group for group in result.scalars().all()}

        # The permission backfills below that reach custom groups run once
        # each (#3238): an admin who takes a permission away from a group
        # keeps it taken away. They used to run on every start, so a flag
        # alone would hand everything back one last time on the upgrade that
        # adds it. Whether a backfill already ran is read off the
        # Administrators group as it was before this start changed anything:
        # it holds every permission once a version that knew it has started,
        # and each backfill shipped with the permission it is checked against.
        # Taken now, because the Administrators sync below would otherwise make
        # every later backfill look done on the very start that should run it.
        # A wrong guess can only run a backfill once more, never skip one that
        # is due.
        admin_at_start = existing_groups.get("Administrators")
        admin_perms_at_start = set(admin_at_start.permissions or []) if admin_at_start is not None else None

        async def _backfill_due(flag_key: str, shipped_with: str) -> bool:
            flag = (await session.execute(select(Settings).where(Settings.key == flag_key))).scalar_one_or_none()
            if flag is not None:
                return False
            session.add(Settings(key=flag_key, value="true"))
            return admin_perms_at_start is None or shipped_with not in admin_perms_at_start

        # Create default groups if they don't exist
        groups_created = []
        for group_name, group_config in DEFAULT_GROUPS.items():
            if group_name not in existing_groups:
                group = Group(
                    name=group_name,
                    description=group_config["description"],
                    permissions=group_config["permissions"],
                    is_system=group_config["is_system"],
                )
                session.add(group)
                groups_created.append(group_name)
                logger.info("Created default group: %s", group_name)
            else:
                # Migrate existing group's permissions from old to new format
                group = existing_groups[group_name]
                if group.permissions:
                    updated = False
                    new_permissions = list(group.permissions)

                    # Determine which migration map to use based on group
                    migration_map = (
                        PERMISSION_MIGRATION_ALL if group_name == "Administrators" else PERMISSION_MIGRATION_OWN
                    )

                    for old_perm, new_perm in migration_map.items():
                        if old_perm in new_permissions:
                            new_permissions.remove(old_perm)
                            if new_perm not in new_permissions:
                                new_permissions.append(new_perm)
                            updated = True
                            logger.info(
                                "Migrated permission '%s' to '%s' in group '%s'", old_perm, new_perm, group_name
                            )

                    for old_perm, new_perm in FINANCE_PERMISSION_MIGRATION.items():
                        if old_perm in new_permissions:
                            new_permissions.remove(old_perm)
                            if new_perm not in new_permissions:
                                new_permissions.append(new_perm)
                            updated = True
                            logger.info(
                                "Migrated permission '%s' to '%s' in group '%s'", old_perm, new_perm, group_name
                            )

                    # For Administrators, also ensure they get *_all permissions if they have any new *_own
                    if group_name == "Administrators":
                        for _own_perm, all_perm in [
                            ("queue:update_own", "queue:update_all"),
                            ("queue:delete_own", "queue:delete_all"),
                            ("queue:read_own", "queue:read_all"),
                            ("archives:update_own", "archives:update_all"),
                            ("archives:delete_own", "archives:delete_all"),
                            ("archives:reprint_own", "archives:reprint_all"),
                            ("archives:read_own", "archives:read_all"),
                            ("library:update_own", "library:update_all"),
                            ("library:delete_own", "library:delete_all"),
                            ("library:read_own", "library:read_all"),
                        ]:
                            # Add *_all if not present
                            if all_perm not in new_permissions:
                                new_permissions.append(all_perm)
                                updated = True

                    if updated:
                        group.permissions = new_permissions

        await session.commit()

        # Migrate new permissions: grant printers:clear_plate to all groups with printers:control
        if await _backfill_due("_backfill_446_clear_plate_permission_done", "printers:clear_plate"):
            result = await session.execute(select(Group))
            for group in result.scalars().all():
                if (
                    group.permissions
                    and "printers:control" in group.permissions
                    and "printers:clear_plate" not in group.permissions
                ):
                    group.permissions = [*group.permissions, "printers:clear_plate"]
                    logger.info("Added printers:clear_plate to group '%s' (has printers:control)", group.name)
        await session.commit()

        # Migrate new permissions for MakerWorld integration: groups that
        # already have library:upload (i.e. can write to the library) are
        # the correct audience for makerworld:view + makerworld:import, and
        # groups that only have library:read get makerworld:view (browse
        # only). Matches the intent of DEFAULT_GROUPS without clobbering
        # any user-customised permission lists.
        if await _backfill_due("_backfill_1099_makerworld_permissions_done", "makerworld:view"):
            result = await session.execute(select(Group))
            for group in result.scalars().all():
                if not group.permissions:
                    continue
                perms = list(group.permissions)
                changed = False
                if "library:upload" in perms:
                    for new_perm in ("makerworld:view", "makerworld:import"):
                        if new_perm not in perms:
                            perms.append(new_perm)
                            changed = True
                            logger.info("Added %s to group '%s' (has library:upload)", new_perm, group.name)
                elif "library:read" in perms and "makerworld:view" not in perms:
                    perms.append("makerworld:view")
                    changed = True
                    logger.info("Added makerworld:view to group '%s' (has library:read)", group.name)
                if changed:
                    group.permissions = perms
        await session.commit()

        # Manyfold (#1471) is a second model source beside MakerWorld, so a
        # group gets the same reach there it already has on MakerWorld. Runs
        # once: an admin who later takes a Manyfold permission away keeps it
        # taken away.
        manyfold_flag = "_backfill_1471_manyfold_permissions_done"
        flag_row = (await session.execute(select(Settings).where(Settings.key == manyfold_flag))).scalar_one_or_none()
        if flag_row is None:
            result = await session.execute(select(Group))
            for group in result.scalars().all():
                if not group.permissions:
                    continue
                perms = list(group.permissions)
                added = [
                    manyfold_perm
                    for makerworld_perm, manyfold_perm in (
                        ("makerworld:view", "manyfold:view"),
                        ("makerworld:import", "manyfold:import"),
                    )
                    if makerworld_perm in perms and manyfold_perm not in perms
                ]
                if added:
                    group.permissions = perms + added
                    logger.info("Added %s to group '%s' (matches its MakerWorld access)", ", ".join(added), group.name)
            session.add(Settings(key=manyfold_flag, value="true"))
            await session.commit()

        # Backfill: sync the Administrators system group to ALL_PERMISSIONS.
        # Administrators' contract is full access to every feature — fresh
        # installs get that via DEFAULT_GROUPS["Administrators"]["permissions"]
        # = ALL_PERMISSIONS. Upgrading installs would otherwise stay frozen at
        # whatever permission set existed when they were first seeded, so a
        # newly-added Permission enum member silently leaves admins gated out
        # of the feature it controls.
        #
        # Generalises the previous one-off admin backfills (library:purge,
        # archives:purge, the OWN/ALL read-flag set + legacy read flags,
        # orca_cloud:auth, printer_sensor_history:read, …): every current
        # Permission enum value is appended to the admin group if missing.
        # Additive only — never removes a permission an operator added by
        # hand. Run AFTER the legacy-rename migration above so the renamed
        # OWN/ALL variants land in the group before the sync sees them.
        result = await session.execute(select(Group).where(Group.name == "Administrators"))
        admin_group = result.scalar_one_or_none()
        if admin_group and admin_group.permissions is not None:
            perms = list(admin_group.permissions)
            added = False
            for new_perm in ALL_PERMISSIONS:
                if new_perm not in perms:
                    perms.append(new_perm)
                    added = True
                    logger.info("Added %s to Administrators group (ALL_PERMISSIONS sync)", new_perm)
            if added:
                admin_group.permissions = perms
        await session.commit()

        # Same OWN-tier backfill for non-admin system groups. Operators and
        # Viewers are seeded with _own on fresh installs (see DEFAULT_GROUPS),
        # but the legacy-rename migration above won't run on a role that
        # didn't carry the legacy `archives:read` flag. Without this block,
        # an existing Operators row whose permissions list lacks the legacy
        # flag would never get archives:read_own and operators would lose
        # read access after upgrade. Re-check by group name so customised
        # rows still get the correct OWN tier on next startup.
        #
        # Operators also get orca_cloud:auth backfilled — fresh installs now
        # include it in the DEFAULT_GROUPS bootstrap, so this keeps upgrades
        # consistent. Viewers do NOT get orca_cloud:auth (read-only role,
        # not expected to author slicer presets / sync to Orca Cloud).
        #
        # Unlike the backfills around it, this one runs on every start on
        # purpose: it only touches system groups, whose permissions no one can
        # edit, so it can never undo an admin's choice and keeps them repaired.
        for non_admin_group_name in ("Operators", "Viewers"):
            grp = (await session.execute(select(Group).where(Group.name == non_admin_group_name))).scalar_one_or_none()
            if grp is None or grp.permissions is None:
                continue
            perms = list(grp.permissions)
            changed = False
            for own_perm in ("archives:read_own", "library:read_own", "queue:read_own"):
                if own_perm not in perms:
                    perms.append(own_perm)
                    changed = True
                    logger.info("Added %s to %s group (backfill)", own_perm, non_admin_group_name)
            if non_admin_group_name == "Operators" and "orca_cloud:auth" not in perms:
                perms.append("orca_cloud:auth")
                changed = True
                logger.info("Added orca_cloud:auth to Operators group (backfill)")
            if non_admin_group_name == "Operators" and "threedfp:auth" not in perms:
                perms.append("threedfp:auth")
                changed = True
                logger.info("Added threedfp:auth to Operators group (backfill)")
            if changed:
                grp.permissions = perms
        await session.commit()

        # Backfill inventory forecast permissions for existing groups.
        # inventory:forecast_read was added after initial seeding, so groups
        # that already have inventory:read (or inventory:update) need it added.
        # inventory:forecast_write goes to any group with inventory:update.
        if await _backfill_due("_backfill_1184_forecast_permissions_done", "inventory:forecast_read"):
            result = await session.execute(select(Group))
            for group in result.scalars().all():
                if not group.permissions:
                    continue
                perms = list(group.permissions)
                changed = False
                if "inventory:read" in perms and "inventory:forecast_read" not in perms:
                    perms.append("inventory:forecast_read")
                    changed = True
                    logger.info("Added inventory:forecast_read to group '%s' (backfill)", group.name)
                if "inventory:update" in perms and "inventory:forecast_write" not in perms:
                    perms.append("inventory:forecast_write")
                    changed = True
                    logger.info("Added inventory:forecast_write to group '%s' (backfill)", group.name)
                if changed:
                    group.permissions = perms
        await session.commit()

        # Backfill pipeline permissions (#1425) for non-admin groups.
        # Administrators is handled by the ALL_PERMISSIONS sync above.
        #   - Operators: all three (matches fresh-install DEFAULT_GROUPS)
        #   - Any other group with library:read_own or settings:read:
        #     pipelines:read only
        if await _backfill_due("_backfill_1425_pipeline_permissions_done", "pipelines:read"):
            result = await session.execute(select(Group))
            for group in result.scalars().all():
                if not group.permissions or group.name == "Administrators":
                    continue
                perms = list(group.permissions)
                changed = False
                if group.name == "Operators":
                    for new_perm in ("pipelines:read", "pipelines:write", "pipelines:run"):
                        if new_perm not in perms:
                            perms.append(new_perm)
                            changed = True
                            logger.info("Added %s to Operators group (backfill)", new_perm)
                elif "pipelines:read" not in perms and ("library:read_own" in perms or "settings:read" in perms):
                    perms.append("pipelines:read")
                    changed = True
                    logger.info("Added pipelines:read to group '%s' (backfill)", group.name)
                if changed:
                    group.permissions = perms
        await session.commit()

        # Printer reservations (#2785) get their own permissions. Every group
        # gets the reservation twin of the queue permissions it already has,
        # so whoever could manage queue jobs can manage reservations. Reading
        # any part of the queue grants reading all reservations: a reservation
        # is a notice to everyone that a printer is kept free. Once only, like
        # the backfills above. Administrators come from the ALL_PERMISSIONS sync.
        if await _backfill_due("_backfill_2785_reservation_permissions_done", "reservations:read_all"):
            twins = {
                "queue:read": "reservations:read_all",
                "queue:read_own": "reservations:read_all",
                "queue:read_all": "reservations:read_all",
                "queue:create": "reservations:create",
                "queue:update_own": "reservations:update_own",
                "queue:update_all": "reservations:update_all",
                "queue:delete_own": "reservations:delete_own",
                "queue:delete_all": "reservations:delete_all",
            }
            result = await session.execute(select(Group))
            for group in result.scalars().all():
                if not group.permissions or group.name == "Administrators":
                    continue
                perms = list(group.permissions)
                added = []
                for queue_perm, reservation_perm in twins.items():
                    if queue_perm in perms and reservation_perm not in perms and reservation_perm not in added:
                        added.append(reservation_perm)
                if added:
                    group.permissions = perms + added
                    logger.info("Added %s to group '%s' (matches its queue access)", ", ".join(added), group.name)
        await session.commit()

        # queue:start_unreviewed (#1620): jobs of users without it wait for
        # someone to start them. Granted once to every group that could queue,
        # start or run jobs before it existed, so nothing changes on upgrade. Once
        # only: an admin removing it from a group is the whole point, and a
        # per-boot backfill would hand it straight back.
        review_flag = "_backfill_1620_queue_start_unreviewed_done"
        if (await session.execute(select(Settings).where(Settings.key == review_flag))).scalar_one_or_none() is None:
            result = await session.execute(select(Group))
            for group in result.scalars().all():
                perms = list(group.permissions or [])
                if "queue:start_unreviewed" in perms:
                    continue
                if _QUEUE_REVIEW_BACKFILL_FROM.intersection(perms):
                    group.permissions = [*perms, "queue:start_unreviewed"]
                    logger.info("Added queue:start_unreviewed to group '%s' (#1620)", group.name)
            session.add(Settings(key=review_flag, value="true"))
            await session.commit()

        # Migrate existing users to groups if they're not already in any group
        if groups_created:
            # Refresh to get newly created groups
            admin_result = await session.execute(select(Group).where(Group.name == "Administrators"))
            admin_group = admin_result.scalar_one_or_none()

            operators_result = await session.execute(select(Group).where(Group.name == "Operators"))
            operators_group = operators_result.scalar_one_or_none()

            # Get all users
            users_result = await session.execute(select(User))
            users = users_result.scalars().all()

            for user in users:
                # Skip if user already has groups
                if user.groups:
                    continue

                if user.role == "admin" and admin_group:
                    user.groups.append(admin_group)
                    logger.info("Migrated admin user '%s' to Administrators group", user.username)
                elif operators_group:
                    user.groups.append(operators_group)
                    logger.info("Migrated user '%s' to Operators group", user.username)

            await session.commit()

        # #3533: a user moved out of Administrators kept role "admin", and with
        # it every admin right. The role follows the groups now; this lines up
        # the users demoted before that. Should they be the only admins left,
        # they stay admins and join Administrators instead. One-shot.
        role_flag = "_backfill_3533_admin_role_follows_groups_done"
        if (await session.execute(select(Settings).where(Settings.key == role_flag))).scalar_one_or_none() is None:
            admin_group = (
                await session.execute(select(Group).where(Group.name == ADMIN_GROUP_NAME))
            ).scalar_one_or_none()
            stray = [
                u
                for u in (await session.execute(select(User).where(User.role == "admin"))).scalars().all()
                if all(g.name != ADMIN_GROUP_NAME for g in u.groups)
            ]
            if stray and admin_group:
                group_admins = [
                    u
                    for u in (await session.execute(select(User))).scalars().all()
                    if u.is_active and any(g.name == ADMIN_GROUP_NAME for g in u.groups)
                ]
                for user in stray:
                    if group_admins:
                        user.role = "user"
                        logger.info("User '%s' is not in Administrators: admin role removed (#3533)", user.username)
                    else:
                        user.groups.append(admin_group)
                        logger.info("User '%s' is the only admin: added to Administrators (#3533)", user.username)
            session.add(Settings(key=role_flag, value="true"))
            await session.commit()


async def seed_spool_catalog():
    """Seed the spool catalog with default entries if empty."""
    import logging

    from sqlalchemy import func, select

    from backend.app.core.catalog_defaults import DEFAULT_SPOOL_CATALOG
    from backend.app.models.spool_catalog import SpoolCatalogEntry

    logger = logging.getLogger(__name__)

    async with async_session() as session:
        result = await session.execute(select(func.count()).select_from(SpoolCatalogEntry))
        count = result.scalar() or 0
        if count > 0:
            return  # Already seeded

        for name, weight in DEFAULT_SPOOL_CATALOG:
            session.add(SpoolCatalogEntry(name=name, weight=weight, is_default=True))
        await session.commit()
        logger.info("Seeded %d default spool catalog entries", len(DEFAULT_SPOOL_CATALOG))


async def seed_color_catalog():
    """Add the default colours this install has not had yet (#3850).

    Add-only: a default whose manufacturer, material and name a row already has
    is not added again, and no row is ever changed. The keys of every default
    seeded are kept in Settings (``COLOR_CATALOG_SEEDED_KEY``), so only colours
    new since then are offered: one the user deleted does not come back.

    An install seeded before the record existed has only the hand-kept list
    (``DEFAULT_COLOR_CATALOG``), which was seeded once into an empty catalogue;
    it counts as seeded, and what is new is Bambu Studio's colours. An empty
    catalogue without the record is a new install and gets every default.
    """
    import json
    import logging

    from sqlalchemy import func, select

    from backend.app.core.catalog_defaults import (
        COLOR_CATALOG_SEEDED_KEY,
        DEFAULT_COLOR_CATALOG,
        color_key,
        default_colors,
    )
    from backend.app.models.color_catalog import ColorCatalogEntry
    from backend.app.models.settings import Settings

    logger = logging.getLogger(__name__)

    defaults = {color_key(c.manufacturer, c.material, c.color_name): c for c in default_colors()}
    async with async_session() as session:
        record = (
            await session.execute(select(Settings).where(Settings.key == COLOR_CATALOG_SEEDED_KEY))
        ).scalar_one_or_none()
        seeded: set[tuple[str, ...]] | None = None
        if record is not None:
            try:
                seeded = {tuple(key) for key in json.loads(record.value)}
            except (TypeError, ValueError) as e:
                # A damaged record must not stop startup: read it as no record,
                # and the record is written again below.
                logger.warning("Ignoring unreadable %s: %s", COLOR_CATALOG_SEEDED_KEY, e)
        recorded = seeded is not None
        if seeded is None:
            if (await session.execute(select(func.count()).select_from(ColorCatalogEntry))).scalar():
                seeded = {color_key(m, mat, name) for m, name, _hex, mat in DEFAULT_COLOR_CATALOG}
            else:
                seeded = set()

        new = [key for key in defaults if key not in seeded]
        if not new and recorded:
            return

        rows = await session.execute(
            select(ColorCatalogEntry.manufacturer, ColorCatalogEntry.material, ColorCatalogEntry.color_name)
        )
        present = {color_key(*row) for row in rows.all()}
        added = [key for key in new if key not in present]
        for key in added:
            session.add(ColorCatalogEntry(**defaults[key]._asdict(), is_default=True))
        await upsert_setting(session, Settings, COLOR_CATALOG_SEEDED_KEY, json.dumps(sorted(seeded | set(defaults))))
        await session.commit()
        if added:
            logger.info("Added %d default color catalog entries", len(added))


async def repair_wallet_ledger_internal(session: AsyncSession):
    """Internal helper that repairs wallet ledger using an existing session.

    Used by API endpoints that need to rebuild the ledger within their own transaction.
    """
    from sqlalchemy import bindparam, select

    from backend.app.models.finance import CostCenter, UserWallet, WalletTransaction
    from backend.app.services.finance_balance import transaction_affects_personal_balance

    center_rows = await session.execute(select(CostCenter.id, CostCenter.is_private, CostCenter.owner_user_id))
    centers = {
        int(center_id): (bool(is_private), owner_user_id) for center_id, is_private, owner_user_id in center_rows
    }

    # Build running balances per (user, cost_center_id) pair
    cc_running_balances: dict[int, float] = {}  # cost_center_id -> running balance
    user_personal_balances: dict[int, float] = {}  # user_id -> personal running balance

    updated_count = 0
    batch_size = 1000
    batch_offset = 0
    while True:
        rows = (
            await session.execute(
                select(
                    WalletTransaction.id,
                    WalletTransaction.user_id,
                    WalletTransaction.cost_center_id,
                    WalletTransaction.amount,
                    WalletTransaction.balance_after,
                )
                .where(WalletTransaction.is_voided.is_(False))
                .order_by(WalletTransaction.created_at.asc(), WalletTransaction.id.asc())
                .offset(batch_offset)
                .limit(batch_size)
            )
        ).all()
        if not rows:
            break

        updates: list[dict[str, object]] = []
        for transaction_id, user_id, cost_center_id, amount, balance_after in rows:
            amount_value = float(amount)
            center_is_private, center_owner_user_id = centers.get(cost_center_id, (False, None))
            affects_personal = transaction_affects_personal_balance(
                user_id,
                cost_center_id,
                is_private=center_is_private,
                owner_user_id=center_owner_user_id,
            )
            if cost_center_id is None:
                if user_id is None:
                    # A deleted user's own wallet entry: the wallet is gone, and
                    # running every deleted user's entries together would
                    # rewrite their balances with each other's.
                    continue
                new_balance = round(user_personal_balances.get(user_id, 0.0) + amount_value, 2)
                user_personal_balances[user_id] = new_balance
            else:
                new_balance = round(cc_running_balances.get(cost_center_id, 0.0) + amount_value, 2)
                cc_running_balances[cost_center_id] = new_balance
                if affects_personal and user_id is not None:
                    user_personal_balances[user_id] = round(
                        user_personal_balances.get(user_id, 0.0) + amount_value,
                        2,
                    )

            if balance_after is None or round(float(balance_after), 2) != new_balance:
                updates.append({"_transaction_id": transaction_id, "_balance_after": new_balance})

        if updates:
            statement = (
                WalletTransaction.__table__.update()
                .where(WalletTransaction.__table__.c.id == bindparam("_transaction_id"))
                .values(balance_after=bindparam("_balance_after"))
            )
            await session.execute(statement, updates)
            updated_count += len(updates)
        batch_offset += len(rows)

    # Update every wallet, including stale wallets whose canonical balance is
    # now zero because their last personal transaction was deleted.
    wallet_result = await session.execute(select(UserWallet))
    for wallet in wallet_result.scalars().all():
        balance = round(user_personal_balances.get(wallet.user_id, 0.0), 2)
        if wallet.balance != balance:
            wallet.balance = balance
            session.add(wallet)
            updated_count += 1

    await session.flush()
    return updated_count


# The ON DELETE rules SQLite doesn't apply itself: hooks on every ORM delete.
from backend.app.core import sqlite_fk  # noqa: E402, F401

# A pipeline job stores its queue entry's final status: hooks on every flush.
from backend.app.services import pipeline_job_status  # noqa: E402, F401
