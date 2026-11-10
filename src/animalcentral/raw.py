"""Writes source records into raw.record exactly as received."""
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
    rows = [(source, kind, key, Jsonb(payload), run_id) for key, payload in records]
    if rows:
        with conn.cursor() as cur:
            cur.executemany(UPSERT, rows)
    return len(rows)
