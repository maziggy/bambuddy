"""The portable SQLite export carries the schema, not just the columns (#628).

A PostgreSQL installation is backed up by exporting a SQLite database. That file
is the only thing a restore has to work with, so it has to describe the same
rules the application runs with. The export used to keep the column name, the
type and a single-column primary key and drop everything else, which left every
reference in the restored database pointing at nothing.

The test rebuilds the whole schema from ``Base.metadata`` into a real SQLite
connection and compares it back, table by table: columns and their types, NOT
NULL, server defaults, primary keys, uniques, foreign keys and indexes.
"""

from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy.schema import UniqueConstraint

from backend.app.core.database import Base
from backend.app.services.portable_sqlite_schema import (
    ordered_tables,
    portable_indexes,
    schema_statements,
    sqlite_default,
    sqlite_type_for,
    table_statements,
)

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def exported() -> sqlite3.Connection:
    """The schema the export would create, built once for the whole module."""
    connection = sqlite3.connect(":memory:")
    # PRAGMA rows are read by column name below.
    connection.row_factory = sqlite3.Row
    failures: list[str] = []
    for statement in schema_statements(Base.metadata):
        try:
            connection.execute(statement)
        except sqlite3.Error as error:  # pragma: no cover - only on a real regression
            failures.append(f"{error}: {statement}")
    if failures:
        connection.close()
        pytest.fail("the export schema does not build: " + " | ".join(failures))
    yield connection
    connection.close()


def _normalise(sql: str | None) -> str:
    return (sql or "").strip().strip("'").strip('"').upper()


def _table_info(connection: sqlite3.Connection, table: str) -> dict[str, sqlite3.Row]:
    return {row["name"]: row for row in connection.execute(f'PRAGMA table_info("{table}")')}


def _foreign_keys(connection: sqlite3.Connection, table: str) -> set[tuple[str, str, str, str]]:
    # SQLite spells a missing ON DELETE as NO ACTION; the ORM leaves it empty.
    return {
        (
            row["table"],
            row["from"],
            row["to"],
            "" if (row["on_delete"] or "").upper() == "NO ACTION" else (row["on_delete"] or "").upper(),
        )
        for row in connection.execute(f'PRAGMA foreign_key_list("{table}")')
    }


def _unique_column_sets(connection: sqlite3.Connection, table: str) -> set[tuple[str, ...]]:
    uniques: set[tuple[str, ...]] = set()
    for index in connection.execute(f'PRAGMA index_list("{table}")'):
        if not index["unique"]:
            continue
        columns = tuple(
            row["name"] for row in connection.execute(f'PRAGMA index_info("{index["name"]}")') if row["name"]
        )
        if columns:
            uniques.add(columns)
    return uniques


def _named_indexes(connection: sqlite3.Connection, table: str) -> set[str]:
    return {
        index["name"]
        for index in connection.execute(f'PRAGMA index_list("{table}")')
        if not index["name"].startswith("sqlite_autoindex")
    }


def test_every_mapped_table_exists(exported):
    tables = {
        row["name"]
        for row in exported.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
    }
    assert set(Base.metadata.tables) <= tables


def test_columns_and_types_survive(exported):
    for table in Base.metadata.tables.values():
        info = _table_info(exported, table.name)
        assert [column.name for column in table.columns] == list(info), table.name
        for column in table.columns:
            expected = sqlite_type_for(str(column.type))
            assert _normalise(info[column.name]["type"]) == expected.upper(), (table.name, column.name)


def test_not_null_survives(exported):
    for table in Base.metadata.tables.values():
        info = _table_info(exported, table.name)
        single_pk = len(table.primary_key.columns) == 1
        for column in table.columns:
            if column.primary_key and single_pk:
                # A single-column primary key is a rowid alias: SQLite reports it
                # as NOT NULL 0 and refuses nothing that the key would refuse.
                continue
            assert bool(info[column.name]["notnull"]) is (column.nullable is False), (table.name, column.name)


def test_server_defaults_survive(exported):
    checked = 0
    for table in Base.metadata.tables.values():
        info = _table_info(exported, table.name)
        for column in table.columns:
            expected = sqlite_default(column.server_default)
            if expected is None:
                continue
            checked += 1
            assert _normalise(info[column.name]["dflt_value"]) == _normalise(expected), (table.name, column.name)
    # Guard against a green run over an empty set: this schema is full of defaults.
    assert checked > 50


def test_primary_keys_survive(exported):
    for table in Base.metadata.tables.values():
        info = _table_info(exported, table.name)
        declared = {column.name for column in table.columns if column.primary_key and info[column.name]["pk"] > 0}
        assert declared == {column.name for column in table.primary_key.columns}, table.name


def test_foreign_keys_survive(exported):
    for table in Base.metadata.tables.values():
        declared = {
            (
                foreign_key.column.table.name,
                foreign_key.parent.name,
                foreign_key.column.name,
                (foreign_key.ondelete or "").upper(),
            )
            for foreign_key in table.foreign_keys
        }
        if not declared:
            continue
        assert declared <= _foreign_keys(exported, table.name), table.name


def test_uniques_survive(exported):
    for table in Base.metadata.tables.values():
        declared: set[tuple[str, ...]] = set()
        for constraint in table.constraints:
            if isinstance(constraint, UniqueConstraint):
                declared.add(tuple(column.name for column in constraint.columns))
        if not declared:
            continue
        assert declared <= _unique_column_sets(exported, table.name), table.name


def test_indexes_survive(exported):
    for table in Base.metadata.tables.values():
        # Expression and partial indexes are deliberately not carried.
        declared = {name for name, _, _ in portable_indexes(table)}
        if not declared:
            continue
        assert declared <= _named_indexes(exported, table.name), table.name


def test_parents_are_created_before_their_children_where_the_schema_allows_it():
    """Best effort, and it has to be: the schema has a cycle.

    ``print_archives.source_library_file_id`` points at ``library_files`` and
    ``library_files.archive_id`` back at ``print_archives`` (same for the queue).
    No order can put both first, and SQLite does not need one — it resolves a
    foreign key by name when a row is written. What the export must not do is lose
    a table or a rule because of it.
    """
    ordered = [table.name for table in ordered_tables(Base.metadata)]
    assert sorted(ordered) == sorted(Base.metadata.tables)
    position = {name: index for index, name in enumerate(ordered)}
    parents = {
        table.name: {fk.column.table.name for fk in table.foreign_keys} - {table.name}
        for table in Base.metadata.tables.values()
    }

    def reaches(start: str, target: str) -> bool:
        seen: set[str] = set()
        stack = [start]
        while stack:
            current = stack.pop()
            if current == target:
                return True
            if current in seen:
                continue
            seen.add(current)
            stack.extend(parents.get(current, ()))
        return False

    for child, own_parents in parents.items():
        for parent in own_parents:
            if reaches(parent, child):
                # The two are in one cycle; whichever comes second violates this.
                continue
            assert position[parent] < position[child], (parent, child)


def test_a_non_constant_default_is_dropped_instead_of_breaking_the_table():
    """``now()`` would make SQLite refuse the whole CREATE TABLE."""

    class _Clause:
        arg = None

    class _Now:
        def __str__(self) -> str:
            return "now()"

    class _Other:
        def __str__(self) -> str:
            return "some_function(1)"

    _Clause.arg = _Now()
    assert sqlite_default(_Clause()) == "CURRENT_TIMESTAMP"

    _Clause.arg = _Other()
    assert sqlite_default(_Clause()) is None


def test_a_plain_string_default_is_quoted():
    class _Clause:
        arg = "auto"

    assert sqlite_default(_Clause()) == "'auto'"


def test_table_statements_keep_both_a_composite_key_and_its_indexes():
    """A table built by hand, so the shape is visible instead of implied."""

    from sqlalchemy import Column, ForeignKey, Integer, MetaData, String, Table

    metadata = MetaData()
    parent = Table("parent", metadata, Column("id", Integer, primary_key=True))
    child = Table(
        "child",
        metadata,
        Column("left_id", Integer, ForeignKey("parent.id", ondelete="CASCADE"), primary_key=True),
        Column("right_id", Integer, primary_key=True),
        Column("name", String(50), nullable=False, server_default="auto"),
    )

    statements = table_statements(child)
    ddl = statements[0]
    assert "PRIMARY KEY" in ddl
    assert 'PRIMARY KEY ("left_id", "right_id")' in ddl
    assert 'FOREIGN KEY ("left_id") REFERENCES "parent" ("id") ON DELETE CASCADE' in ddl
    assert "\"name\" TEXT NOT NULL DEFAULT 'auto'" in ddl
    assert any("parent" in statement for statement in table_statements(parent))
