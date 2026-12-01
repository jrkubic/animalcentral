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


def _acoustic(db, study_uid, animal, species):
    from animalcentral.canonical import write
    from tests.factories import event, study, track

    m, dep = track(study_uid=study_uid, animal=animal, species=species)
    m.study.append(study(uid=study_uid))
    m.event.append(event(f"{study_uid}:{animal}:e", dep, -75.0, 35.0, study_uid=study_uid, species=species,
                         sensor="acoustic", lc="receiver"))
    write(db, m)


def test_tile_views_refresh_concurrently(db):
    # Plain concatenation would give these two groups the same uid ("s1" + "Ab" == "s1A" + "b").
    _acoustic(db, "s1", "a1", "Ab")
    _acoustic(db, "s1A", "a2", "b")
    db.execute("refresh materialized view concurrently tiles.tracks")
    db.execute("refresh materialized view concurrently tiles.receiver_detections")
    db.execute("refresh materialized view concurrently tiles.event_density")
    uids = {r["uid"] for r in db.execute("select uid from tiles.receiver_detections")}
    assert len(uids) == 2


def test_event_study_index_covers_export_order(db):
    (row,) = db.execute(
        "select indexdef from pg_indexes where schemaname = 'canonical' and indexname = 'event_study_idx'"
    ).fetchall()
    assert row["indexdef"].endswith("(study_uid, deployment_uid, ts)")
