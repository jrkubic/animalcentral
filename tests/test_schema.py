import pytest

from animalcentral.db import apply_schema

pytestmark = pytest.mark.db


def test_schema_creates_core_tables(db):
    names = {
        r["n"]
        for r in db.execute(
            "select table_schema || '.' || table_name as n from information_schema.tables "
            "where table_schema in ('raw','canonical','ops','tiles')"
        )
    }
    assert {"raw.record", "raw.mapping_error", "canonical.study", "canonical.event", "ops.ingest_run",
            "tiles.study_footprints"} <= names


def test_schema_is_idempotent(db):
    apply_schema(db)
    apply_schema(db)
