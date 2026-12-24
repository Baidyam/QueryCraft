"""Schema catalog: what the model is told about the database.

Built from pg_catalog (not information_schema): information_schema hides
constraints on tables where the role has only SELECT, so the read-only role
would see no foreign keys at all. pg_catalog shows them to every role.

The rendered text is deterministic (sorted, no timestamps) because it is part
of the cached prompt prefix: any byte change would invalidate the cache.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import psycopg

_COLUMNS_SQL = """
SELECT c.relname AS table_name,
       obj_description(c.oid, 'pg_class') AS table_comment,
       a.attname AS column_name,
       format_type(a.atttypid, a.atttypmod) AS data_type,
       a.attnotnull AS not_null,
       col_description(c.oid, a.attnum) AS column_comment,
       a.attnum
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
WHERE n.nspname = 'public' AND c.relkind = 'r'
ORDER BY c.relname, a.attnum
"""

_CONSTRAINTS_SQL = """
SELECT cl.relname AS table_name,
       con.contype,
       array(SELECT att.attname
             FROM unnest(con.conkey) WITH ORDINALITY k(attnum, ord)
             JOIN pg_attribute att ON att.attrelid = con.conrelid AND att.attnum = k.attnum
             ORDER BY k.ord)::text[] AS columns,
       ref.relname AS ref_table,
       array(SELECT att.attname
             FROM unnest(con.confkey) WITH ORDINALITY k(attnum, ord)
             JOIN pg_attribute att ON att.attrelid = con.confrelid AND att.attnum = k.attnum
             ORDER BY k.ord)::text[] AS ref_columns
FROM pg_constraint con
JOIN pg_class cl ON cl.oid = con.conrelid
JOIN pg_namespace n ON n.oid = cl.relnamespace
LEFT JOIN pg_class ref ON ref.oid = con.confrelid
WHERE n.nspname = 'public' AND con.contype IN ('p', 'f')
ORDER BY cl.relname, con.contype, con.conname
"""


@dataclass(frozen=True)
class Column:
    name: str
    data_type: str
    not_null: bool
    comment: str | None = None


@dataclass(frozen=True)
class ForeignKey:
    columns: tuple[str, ...]
    ref_table: str
    ref_columns: tuple[str, ...]


@dataclass
class Table:
    name: str
    comment: str | None = None
    columns: list[Column] = field(default_factory=list)
    primary_key: tuple[str, ...] = ()
    foreign_keys: list[ForeignKey] = field(default_factory=list)


@dataclass
class SchemaCatalog:
    tables: dict[str, Table]

    @property
    def table_names(self) -> frozenset[str]:
        return frozenset(self.tables)

    def render(self) -> str:
        """Compact, deterministic, DDL-like description for the prompt."""
        blocks: list[str] = []
        for name in sorted(self.tables):
            t = self.tables[name]
            lines = [f"TABLE {t.name}" + (f"  -- {t.comment}" if t.comment else "")]
            for c in t.columns:
                flags = []
                if c.name in t.primary_key:
                    flags.append("PK")
                if c.not_null and c.name not in t.primary_key:
                    flags.append("NOT NULL")
                line = f"  {c.name} {c.data_type}"
                if flags:
                    line += " " + " ".join(flags)
                if c.comment:
                    line += f"  -- {c.comment}"
                lines.append(line)
            for fk in t.foreign_keys:
                lines.append(
                    f"  FK ({', '.join(fk.columns)}) -> {fk.ref_table}({', '.join(fk.ref_columns)})"
                )
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)


def load_catalog(conn: psycopg.Connection[Any]) -> SchemaCatalog:
    tables: dict[str, Table] = {}
    for tname, tcomment, cname, dtype, not_null, ccomment, _ in conn.execute(_COLUMNS_SQL):
        table = tables.setdefault(tname, Table(name=tname, comment=tcomment))
        table.columns.append(Column(cname, dtype, bool(not_null), ccomment))

    for tname, contype, cols, ref_table, ref_cols in conn.execute(_CONSTRAINTS_SQL):
        if tname not in tables:
            continue
        if contype == "p":
            tables[tname].primary_key = tuple(cols)
        else:
            tables[tname].foreign_keys.append(ForeignKey(tuple(cols), ref_table, tuple(ref_cols)))
    return SchemaCatalog(tables)
