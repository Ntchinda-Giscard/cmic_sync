"""[dev] Chargement d'un dump MySQL de l'outil de planification dans PostgreSQL (Neon).

En production, l'intergiciel lit directement la base MySQL du client. En développement, on
reproduit cette base dans un schéma PostgreSQL à partir du dump `projetyous.sql` : les tables sont
créées depuis `source_models` et les lignes des `INSERT` du dump y sont chargées.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date, time
from decimal import Decimal
from pathlib import Path

from sqlalchemy import Date, Engine, Integer, Table, Time, text

from cmic_sync.db.source_models import ConfigSysteme, Livraison, SourceBase

_INSERT_HEAD = re.compile(r"INSERT INTO `(?P<table>\w+)` \((?P<cols>[^)]*)\) VALUES", re.IGNORECASE)
_ESCAPES = {"0": "\0", "n": "\n", "r": "\r", "t": "\t", "Z": "\x1a", "b": "\b"}

LOADED_TABLES: tuple[Table, ...] = (Livraison.__table__, ConfigSysteme.__table__)  # type: ignore[assignment]

Value = str | int | Decimal | None


def iter_inserts(sql: str) -> Iterator[tuple[str, list[str], list[tuple[Value, ...]]]]:
    """Produit (table, colonnes, lignes) pour chaque `INSERT INTO ... VALUES ...;` du dump."""
    pos = 0
    while match := _INSERT_HEAD.search(sql, pos):
        columns = [c.strip().strip("`") for c in match["cols"].split(",")]
        rows, pos = _parse_values(sql, match.end())
        yield match["table"], columns, rows


def _parse_values(sql: str, i: int) -> tuple[list[tuple[Value, ...]], int]:
    rows: list[tuple[Value, ...]] = []
    while True:
        i = _skip_ws(sql, i)
        _expect(sql, i, "(")
        i += 1
        row: list[Value] = []
        while True:
            i = _skip_ws(sql, i)
            if sql[i] == "'":
                value, i = _parse_string(sql, i + 1)
                row.append(value)
            else:
                end = i
                while sql[end] not in ",)":
                    end += 1
                row.append(_parse_literal(sql[i:end].strip()))
                i = end
            i = _skip_ws(sql, i)
            if sql[i] == ",":
                i += 1
                continue
            _expect(sql, i, ")")
            i += 1
            break
        rows.append(tuple(row))
        i = _skip_ws(sql, i)
        if sql[i] == ",":
            i += 1
            continue
        _expect(sql, i, ";")
        return rows, i + 1


def _parse_string(sql: str, i: int) -> tuple[str, int]:
    out: list[str] = []
    while True:
        ch = sql[i]
        if ch == "\\":
            nxt = sql[i + 1]
            out.append(_ESCAPES.get(nxt, nxt))
            i += 2
        elif ch == "'":
            if sql[i + 1 : i + 2] == "'":  # '' => '
                out.append("'")
                i += 2
            else:
                return "".join(out), i + 1
        else:
            out.append(ch)
            i += 1


def _parse_literal(token: str) -> Value:
    if token.upper() == "NULL":
        return None
    if re.fullmatch(r"-?\d+", token):
        return int(token)
    return Decimal(token)


def _skip_ws(sql: str, i: int) -> int:
    while sql[i].isspace():
        i += 1
    return i


def _expect(sql: str, i: int, char: str) -> None:
    if sql[i] != char:
        raise ValueError(f"dump invalide : {char!r} attendu à la position {i}, trouvé {sql[i : i + 20]!r}")


def _convert(table: Table, column_name: str, value: Value) -> object:
    if value is None or not isinstance(value, str):
        return value
    column_type = table.c[column_name].type
    if isinstance(column_type, Date):
        return None if value.startswith("0000-00-00") else date.fromisoformat(value)
    if isinstance(column_type, Time):
        return time.fromisoformat(value)
    if isinstance(column_type, Integer):
        return int(value)
    return value


def load_dump_into_postgres(
    dump_path: Path, engine: Engine, *, schema: str | None, reset: bool = False
) -> dict[str, int]:
    """Crée les tables source dans `schema` et y charge les lignes du dump. PostgreSQL uniquement."""
    if engine.dialect.name != "postgresql":
        raise RuntimeError(
            "dev-load-source ne s'utilise que sur PostgreSQL (dev) : "
            "ne jamais écrire dans la base MySQL de l'outil de planification"
        )
    if not schema:
        raise RuntimeError("SOURCE_DB_SCHEMA est requis pour isoler les tables source")

    data = {
        name: (columns, rows) for name, columns, rows in iter_inserts(dump_path.read_text(encoding="utf-8"))
    }
    counts: dict[str, int] = {}
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
        if reset:
            SourceBase.metadata.drop_all(conn, tables=list(LOADED_TABLES))
        SourceBase.metadata.create_all(conn, tables=list(LOADED_TABLES))
        for table in LOADED_TABLES:
            columns, rows = data.get(table.name, ([], []))
            # Les clés d'insertion sont les clés des colonnes (ex. `client` pour "Client").
            keys = {col.name: col.key for col in table.columns}
            records = [
                {
                    keys[name]: _convert(table, keys[name], value)
                    for name, value in zip(columns, row, strict=True)
                }
                for row in rows
            ]
            if records:
                conn.execute(table.insert(), records)
            counts[table.name] = len(records)
        # Recale la séquence après insertion d'identifiants explicites.
        conn.execute(
            text(
                "SELECT setval(pg_get_serial_sequence(:t, 'id'), "
                f'COALESCE((SELECT MAX(id) FROM "{schema}".config_systeme), 1))'
            ),
            {"t": f"{schema}.config_systeme"},
        )
    return counts
