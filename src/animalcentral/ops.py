"""Run bookkeeping (ops.ingest_run) and per-source cursors."""
from __future__ import annotations

from collections import Counter

import psycopg


class Skips:
    """What a connector left out on purpose or because of an error: (kind, detail) pairs.

    Connectors log each skip and also add it here, so the caller can record it in the run.
    """

    def __init__(self) -> None:
        self.items: list[tuple[str, str]] = []

    def add(self, kind: str, detail: str) -> None:
        self.items.append((kind, detail))

    def counts(self) -> dict[str, int]:
        return dict(Counter(kind for kind, _ in self.items))

    # Kinds that are notes, not failures: they are reported but do not count as errors.
    NOTE_KINDS = frozenset({"not_tracks"})

    def error_count(self) -> int:
        return sum(1 for kind, _ in self.items if kind not in self.NOTE_KINDS)

    def __len__(self) -> int:
        return len(self.items)


def start_run(conn: psycopg.Connection, source: str, step: str) -> int:
    row = conn.execute(
        "insert into ops.ingest_run (source, step) values (%s, %s) returning id", (source, step)
    ).fetchone()
    conn.commit()
    return row["id"]


def finish_run(conn, run_id: int, *, status: str, records: int = 0, errors: int = 0, message: str | None = None) -> None:
    conn.execute(
        "update ops.ingest_run set finished_at = now(), status = %s, records = %s, errors = %s, message = %s "
        "where id = %s",
        (status, records, errors, message, run_id),
    )
    conn.commit()


def recent_runs(conn, limit: int = 30) -> list[dict]:
    return conn.execute(
        "select id, source, step, status, records, errors, message, started_at, finished_at "
        "from ops.ingest_run order by id desc limit %s",
        (limit,),
    ).fetchall()


def get_cursor(conn, source: str, key: str) -> str | None:
    row = conn.execute("select value from ops.cursor where source = %s and key = %s", (source, key)).fetchone()
    return row["value"] if row else None


def set_cursor(conn, source: str, key: str, value: str) -> None:
    conn.execute(
        "insert into ops.cursor (source, key, value) values (%s, %s, %s) "
        "on conflict (source, key) do update set value = excluded.value, updated_at = now()",
        (source, key, value),
    )
