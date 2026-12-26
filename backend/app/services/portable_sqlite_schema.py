"""Rebuild the ORM schema on SQLite for the portable backup export (#628).

A PostgreSQL installation cannot be copied like a file, so its backup is an
exported SQLite database. That export used to create every table with the column
name, the type and a single-column primary key — nothing else. A restore from
such a backup produced a database without ``NOT NULL``, defaults, uniques,
foreign keys or indexes: every reference in it pointed at nothing, and only the
copy of the rows was real.

The statements are built from ``Base.metadata``, so the backup carries the same
rules the application runs with. Two deliberate limits:

- ``CHECK`` constraints are not carried. SQLite accepts them, but they are not
  part of what a restore needs to keep references intact, and a table-level check
  copied verbatim can refuse rows that the source database already holds.
- A default that is not a SQLite constant is dropped instead of copied. SQLite
  only accepts constants there, and emitting ``now()`` would make the whole
  ``CREATE TABLE`` fail; ``CURRENT_TIMESTAMP`` is the SQLite spelling of the one
  non-constant default this schema uses.

Nothing here reads data. The caller creates the file and copies the rows.
"""

from __future__ import annotations

import re

from sqlalchemy import Column, MetaData, Table
from sqlalchemy.schema import UniqueConstraint

# The one non-constant default in this schema, plus the boolean spellings that
# SQLite stores as integers.
_CONSTANT_DEFAULTS = {
    "now()": "CURRENT_TIMESTAMP",
    "current_timestamp": "CURRENT_TIMESTAMP",
    "false": "0",
    "false()": "0",
    "true": "1",
    "true()": "1",
}
_CONSTANT_RE = re.compile(r"^(-?\d+(\.\d+)?|null|'.*'|\(.*\))$", re.IGNORECASE | re.DOTALL)


def sqlite_type_for(type_repr: str) -> str:
    """Map a SQLAlchemy column type's ``str()`` to a SQLite-native column type.

    Falling through to TEXT for binary columns corrupts non-UTF8 bytes — the BLOB
    branch is the #1333 regression guard for OIDC icon BLOBs.
    """
    type_str = type_repr.upper()
    if "INT" in type_str:
        return "INTEGER"
    if "FLOAT" in type_str or "REAL" in type_str or "NUMERIC" in type_str:
        return "REAL"
    if "BOOL" in type_str:
        return "BOOLEAN"
    if "BLOB" in type_str or "BYTEA" in type_str or "BINARY" in type_str:
        return "BLOB"
    return "TEXT"


def sqlite_default(clause) -> str | None:
    """Return the SQLite spelling of a ``server_default`` clause, or None.

    A plain Python string is quoted, the way SQLAlchemy renders it. Anything else
    has to be a SQLite constant; expressions that are not — ``now()`` being the
    only one this schema uses — are dropped rather than copied, because SQLite
    refuses to create a table whose default it cannot evaluate.
    """
    arg = getattr(clause, "arg", None)
    if arg is None:
        return None
    if isinstance(arg, str):
        return "'" + arg.replace("'", "''") + "'"
    text = str(arg).strip()
    mapped = _CONSTANT_DEFAULTS.get(text.lower())
    if mapped is not None:
        return mapped
    if _CONSTANT_RE.match(text):
        return text
    return None


def _unique_column_sets(table: Table) -> list[tuple[str, ...]]:
    """Every ``UNIQUE`` rule on ``table`` as column tuples (primary key aside).

    A unique *index* is emitted as an index instead, so one rule stays one rule.
    """
    uniques: list[tuple[str, ...]] = []
    for constraint in table.constraints:
        if isinstance(constraint, UniqueConstraint):
            uniques.append(tuple(column.name for column in constraint.columns))
    for column in table.columns:
        # ``unique=True`` becomes a UniqueConstraint in current SQLAlchemy, but a
        # declarative table can still carry the flag on the column alone.
        if column.unique and (column.name,) not in uniques:
            uniques.append((column.name,))
    return uniques


def portable_indexes(table: Table) -> list[tuple[str, tuple[str, ...], bool]]:
    """Indexes this export can carry, as ``(name, columns, unique)``.

    An expression index (``trim(material)``) or a partial one (``where is_default
    = 1``) cannot be rebuilt from column names, and inventing a plain index over
    the same columns would claim an index that is not there. They are skipped, and
    the caller is told nothing: a backup does not need them to be restorable.
    """
    portable: list[tuple[str, tuple[str, ...], bool]] = []
    for index in sorted(table.indexes, key=lambda item: item.name or ""):
        if not index.name or not index.columns:
            continue
        if any(options.get("where") is not None for options in index.dialect_options.values()):
            continue
        if any(not isinstance(expression, Column) for expression in index.expressions):
            continue
        portable.append((index.name, tuple(column.name for column in index.columns), bool(index.unique)))
    return portable


def _foreign_key_clause(foreign_key, table: Table) -> str:
    referred = foreign_key.column
    clause = f'FOREIGN KEY ("{foreign_key.parent.name}") REFERENCES "{referred.table.name}" ("{referred.name}")'
    if foreign_key.ondelete:
        clause += f" ON DELETE {foreign_key.ondelete}"
    if foreign_key.onupdate:
        clause += f" ON UPDATE {foreign_key.onupdate}"
    return clause


def table_statements(table: Table) -> list[str]:
    """``CREATE TABLE`` and ``CREATE INDEX`` for one mapped table, constraints kept."""
    pk_columns = [column.name for column in table.primary_key.columns]
    single_pk = pk_columns[0] if len(pk_columns) == 1 else None
    parts: list[str] = []

    for column in table.columns:
        piece = f'"{column.name}" {sqlite_type_for(str(column.type))}'
        if column.name == single_pk:
            piece += " PRIMARY KEY"
        elif column.nullable is False:
            # A single-column primary key is a rowid alias in SQLite and is NOT
            # NULL by definition; declaring it again would only show up as a diff.
            piece += " NOT NULL"
        default = sqlite_default(column.server_default)
        if default is not None:
            piece += f" DEFAULT {default}"
        parts.append(piece)

    if len(pk_columns) > 1:
        parts.append("PRIMARY KEY (" + ", ".join(f'"{name}"' for name in pk_columns) + ")")
    for columns in _unique_column_sets(table):
        parts.append("UNIQUE (" + ", ".join(f'"{name}"' for name in columns) + ")")
    for foreign_key in sorted(table.foreign_keys, key=lambda fk: (fk.parent.name, fk.target_fullname)):
        parts.append(_foreign_key_clause(foreign_key, table))

    statements = [f'CREATE TABLE IF NOT EXISTS "{table.name}" ({", ".join(parts)})']
    for name, columns, unique in portable_indexes(table):
        joined = ", ".join(f'"{column}"' for column in columns)
        statements.append(
            f'CREATE {"UNIQUE " if unique else ""}INDEX IF NOT EXISTS "{name}" ON "{table.name}" ({joined})'
        )
    return statements


def _parents(table: Table) -> set[str]:
    parents = set()
    for foreign_key in table.foreign_keys:
        try:
            parents.add(foreign_key.column.table.name)
        except Exception:  # pragma: no cover - unresolved target outside metadata
            continue
    parents.discard(table.name)
    return parents


def ordered_tables(metadata: MetaData) -> list[Table]:
    """Tables with their parents first, so the generated schema reads top-down.

    Best effort, because the schema contains a cycle:
    ``print_archives.source_library_file_id`` points at ``library_files`` and
    ``library_files.archive_id`` back at ``print_archives`` (``print_batches`` and
    ``print_queue`` likewise). No order satisfies both directions, and SQLite does
    not need one — it resolves a foreign key by name when a row is written, not
    when the table is created. So the walk emits a table as soon as every parent
    is out; when a cycle blocks the rest, it breaks the fewest edges it can (the
    table with the most parents already emitted, name as tie-break) and carries on.
    Only the edges inside a cycle are ever violated.
    """
    known = {table.name: table for table in metadata.tables.values()}
    parents = {name: _parents(table) & set(known) for name, table in known.items()}
    pending = list(known.values())
    ordered: list[Table] = []
    emitted: set[str] = set()
    while pending:
        ready = [table for table in pending if parents[table.name] <= emitted]
        if not ready:
            ready = [
                max(pending, key=lambda table: (len(parents[table.name] & emitted), [-ord(c) for c in table.name]))
            ]
        for table in ready:
            ordered.append(table)
            emitted.add(table.name)
            pending.remove(table)
    return ordered


def schema_statements(metadata: MetaData) -> list[str]:
    """Every statement needed to rebuild ``metadata`` as a SQLite database."""
    statements: list[str] = []
    for table in ordered_tables(metadata):
        statements.extend(table_statements(table))
    return statements
