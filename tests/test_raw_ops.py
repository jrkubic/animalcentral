import pytest

from animalcentral.ops import finish_run, get_cursor, recent_runs, set_cursor, start_run
from animalcentral.raw import put_records

pytestmark = pytest.mark.db


def test_run_lifecycle(db):
    run_id = start_run(db, "atn", "catalog")
    finish_run(db, run_id, status="ok", records=5)
    (run,) = recent_runs(db)
    assert run["status"] == "ok" and run["records"] == 5 and run["finished_at"] is not None


def test_cursor_roundtrip(db):
    assert get_cursor(db, "atn", "events:x") is None
    set_cursor(db, "atn", "events:x", "2020-01-01")
    set_cursor(db, "atn", "events:x", "2021-01-01")
    assert get_cursor(db, "atn", "events:x") == "2021-01-01"


def test_put_records_upserts(db):
    run_id = start_run(db, "atn", "catalog")
    assert put_records(db, "atn", "dataset", [("d1", {"a": 1})], run_id) == 1
    put_records(db, "atn", "dataset", [("d1", {"a": 2})], run_id)
    db.commit()
    rows = db.execute("select payload from raw.record where source='atn'").fetchall()
    assert [r["payload"] for r in rows] == [{"a": 2}]


def test_put_records_strips_nul_characters(db):
    put_records(db, "atn", "dataset", [("d1", {"a\x00k": "a\x00b", "n": [{"x": "c\x00"}, 1]})], None)
    db.commit()
    (row,) = db.execute("select payload from raw.record").fetchall()
    assert row["payload"] == {"ak": "ab", "n": [{"x": "c"}, 1]}
