import pytest

from animalcentral.mapping import map_source
from animalcentral.raw import put_records

pytestmark = pytest.mark.db

DATASET = {"datasetID": "stanford_import_ssm_public", "title": "Stanford trackline", "minLongitude": "-179.9",
           "maxLongitude": "179.9", "minLatitude": "-80", "maxLatitude": "73", "minTime": "", "maxTime": "",
           "attrs": {"license": "Free"}, "variables": []}
ROW = {"latitude": "34.5798", "longitude": "-76.423", "time": "2002-01-12T05:00:00Z", "genus": "Thunnus",
       "species": "thynnus", "topp_id": "5102357", "dataset_id": "stanford_import_ssm_public",
       "animal_id": "", "animal_scientific_name": "", "license": "Free", "deploy_on": ""}


def test_map_source_writes_canonical_and_quarantines_bad_rows(db):
    put_records(db, "atn", "dataset", [("stanford_import_ssm_public", DATASET)], None)
    put_records(db, "atn", "event", [
        ("s:1", ROW),
        ("s:2", {**ROW, "time": "2002-01-13T05:00:00Z", "latitude": "34.6", "longitude": "-76.5"}),
        ("s:bad", {**ROW, "time": "not a time"}),
    ], None)
    db.commit()

    ok, failed = map_source(db, "atn")

    assert (ok, failed) == (3, 1)  # 1 dataset + 2 events ok; 1 event quarantined
    assert db.execute("select count(*) n from canonical.event").fetchone()["n"] == 2
    err = db.execute("select source_key, error from raw.mapping_error").fetchone()
    assert err["source_key"] == "s:bad" and "ValueError" in err["error"]
    study = db.execute("select taxa, time_start, ST_GeometryType(footprint) g from canonical.study").fetchone()
    assert study["taxa"] == ["Thunnus thynnus"]          # filled from events by finalize
    assert study["time_start"] is not None and study["g"] == "ST_Polygon"


def test_remap_is_idempotent_and_clears_old_errors(db):
    put_records(db, "atn", "dataset", [("stanford_import_ssm_public", DATASET)], None)
    put_records(db, "atn", "event", [("s:bad", {**ROW, "time": "nope"})], None)
    db.commit()
    map_source(db, "atn")
    db.execute("delete from raw.record where source_key = 's:bad'")
    db.commit()
    assert map_source(db, "atn") == (1, 0)
    assert db.execute("select count(*) n from raw.mapping_error").fetchone()["n"] == 0


def _seed_atn(db, events):
    put_records(db, "atn", "dataset", [("stanford_import_ssm_public", DATASET)], None)
    put_records(db, "atn", "event", events, None)
    db.commit()


def test_events_of_a_missing_study_are_quarantined_without_fallback(db):
    _seed_atn(db, [("s:1", ROW), ("s:orphan", {**ROW, "dataset_id": "no_such_dataset"})])
    assert map_source(db, "atn") == (2, 1)
    err = db.execute("select source_key, error from raw.mapping_error").fetchone()
    assert err["source_key"] == "s:orphan" and err["error"] == "study atn:no_such_dataset missing or quarantined"
    assert db.execute("select count(*) n from canonical.event").fetchone()["n"] == 1


def test_database_rejection_falls_back_to_row_by_row(db, monkeypatch):
    from animalcentral import mapping
    from animalcentral.mappers import atn

    def mapper(key, payload):
        m = atn.map_event(key, payload)
        if key == "s:bad":  # passes the mapper, violates the event -> deployment foreign key
            m.event[0]["deployment_uid"] = "atn:no-such-deployment"
        return m

    monkeypatch.setitem(mapping.MAPPERS, "atn", [("dataset", atn.map_dataset), ("event", mapper)])
    _seed_atn(db, [("s:1", ROW), ("s:2", {**ROW, "time": "2002-01-13T05:00:00Z"}), ("s:bad", ROW)])
    assert map_source(db, "atn") == (3, 1)
    assert {r["uid"] for r in db.execute("select uid from canonical.event")} == {"atn:s:1", "atn:s:2"}
    err = db.execute("select source_key, error from raw.mapping_error").fetchone()
    assert err["source_key"] == "s:bad" and "ForeignKeyViolation" in err["error"]


def test_remap_deletes_the_stale_event_of_a_newly_quarantined_key(db):
    _seed_atn(db, [("s:1", ROW), ("s:2", {**ROW, "time": "2002-01-13T05:00:00Z"})])
    map_source(db, "atn")
    put_records(db, "atn", "event", [("s:2", {**ROW, "time": "garbage"})], None)
    db.commit()
    assert map_source(db, "atn") == (2, 1)
    assert [r["uid"] for r in db.execute("select uid from canonical.event")] == ["atn:s:1"]


def test_finalize_grows_time_end_but_keeps_filled_values(db):
    _seed_atn(db, [("s:1", ROW)])
    map_source(db, "atn")
    first = db.execute("select time_end, time_start from canonical.study").fetchone()
    put_records(db, "atn", "event", [("s:3", {**ROW, "time": "2003-01-01T00:00:00Z"})], None)
    db.commit()
    map_source(db, "atn")
    second = db.execute("select time_end, time_start from canonical.study").fetchone()
    assert second["time_end"] > first["time_end"] and second["time_start"] == first["time_start"]
