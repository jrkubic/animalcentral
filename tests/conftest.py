import os

import psycopg
import pytest
from psycopg.rows import dict_row

from animalcentral.db import apply_schema

TEST_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://animalcentral:animalcentral@127.0.0.1:5433/animalcentral_test"
)

TABLES = (
    "raw.record, raw.mapping_error, canonical.event, canonical.deployment, canonical.tag, "
    "canonical.individual, canonical.study, ops.ingest_run, ops.cursor, ops.accepted_license, ops.speed_limit, "
    "ops.alert, ops.alert_rule, ops.sink_event, env.fire, env.smoke, env.fix_temperature"
)


@pytest.fixture(scope="session")
def _schema_conn():
    try:
        conn = psycopg.connect(TEST_URL, row_factory=dict_row, connect_timeout=3)
    except psycopg.OperationalError:
        if os.environ.get("REQUIRE_DB"):
            raise
        pytest.skip("test database not running: docker compose up -d db")
    conn.execute("drop schema if exists raw, canonical, ops, tiles, env cascade")
    conn.commit()
    apply_schema(conn)
    yield conn
    conn.close()


@pytest.fixture
def db(_schema_conn):
    conn = _schema_conn
    conn.rollback()
    conn.execute(f"truncate {TABLES} cascade")
    conn.execute("refresh materialized view tiles.tracks")
    conn.execute("refresh materialized view tiles.receiver_detections")
    conn.execute("refresh materialized view tiles.event_density")
    conn.commit()
    yield conn
    conn.rollback()
