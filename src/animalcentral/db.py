"""Database connection and schema setup."""
from __future__ import annotations

from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from animalcentral.config import database_url

SCHEMA_SQL = Path(__file__).with_name("schema.sql")


def connect(url: str | None = None) -> psycopg.Connection:
    return psycopg.connect(url or database_url(), row_factory=dict_row, connect_timeout=5)


def apply_schema(conn: psycopg.Connection) -> None:
    conn.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
    conn.commit()
