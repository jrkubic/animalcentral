"""Writes source records into raw.record as received, except that NUL characters are stripped (jsonb rejects them)."""
from __future__ import annotations

from typing import Any, Iterable

import psycopg
from psycopg.types.json import Jsonb

UPSERT = (
    "insert into raw.record (source, kind, source_key, payload, run_id) values (%s, %s, %s, %s, %s) "
    "on conflict (source, kind, source_key) do update "
    "set payload = excluded.payload, fetched_at = now(), run_id = excluded.run_id"
)


def put_records(
    conn: psycopg.Connection, source: str, kind: str, records: Iterable[tuple[str, dict[str, Any]]], run_id: int | None
) -> int:
    rows = [(source, kind, key, Jsonb(_strip_nul(payload)), run_id) for key, payload in records]
    if rows:
        with conn.cursor() as cur:
            cur.executemany(UPSERT, rows)
    return len(rows)


def _strip_nul(value: Any) -> Any:
    """jsonb rejects \u0000, so drop NUL characters from every string and key."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {_strip_nul(k): _strip_nul(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_strip_nul(v) for v in value]
    return value
