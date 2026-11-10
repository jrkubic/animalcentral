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
