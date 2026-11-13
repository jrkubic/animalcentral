"""Writes source records into raw.record as received, except that NUL characters are stripped (jsonb rejects them)."""
from __future__ import annotations

import json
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


CHANGED_UPSERT = (
    "insert into raw.record (source, kind, source_key, payload, run_id) "
    "select %(source)s, %(kind)s, k, p::jsonb, %(run_id)s "
    "from unnest(%(keys)s::text[], %(payloads)s::text[]) as u(k, p) "
    "on conflict (source, kind, source_key) do update "
    "set payload = excluded.payload, fetched_at = now(), run_id = excluded.run_id "
    "where (raw.record.payload - %(ignore)s::text[]) is distinct from (excluded.payload - %(ignore)s::text[]) "
    "and coalesce((raw.record.payload #>> %(rank)s::text[])::numeric, 0) "
    "<= coalesce((excluded.payload #>> %(rank)s::text[])::numeric, 0) "
    "returning source_key"
)


def put_changed(conn: psycopg.Connection, source: str, kind: str, records: Iterable[tuple[str, dict[str, Any]]],
                run_id: int | None, batch: int = 5000, ignore: tuple[str, ...] = (),
                rank: tuple[str, ...] = ("-",)) -> int:
    """Like put_records, but a record whose payload is unchanged is left alone (same fetched_at, no new row
    version), so re-importing a file changes nothing. Top-level payload keys in `ignore` (bookkeeping such as the
    file a record came from) are not compared: a change only there keeps the stored record as it is. `rank` is a
    JSON path to a number (a revision): a stored record is not replaced by one that ranks lower. Keys must be
    unique. Returns how many were added or changed."""
    rows = [(key, json.dumps(_strip_nul(payload))) for key, payload in records]
    changed = 0
    for i in range(0, len(rows), batch):
        part = rows[i:i + batch]
        changed += len(conn.execute(CHANGED_UPSERT, {"source": source, "kind": kind, "run_id": run_id,
                                                     "ignore": list(ignore), "rank": list(rank),
                                                     "keys": [k for k, _ in part],
                                                     "payloads": [p for _, p in part]}).fetchall())
    return changed
