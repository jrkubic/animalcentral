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


OTN_DATASET = {"id": "ds-good", "title": "Good", "url": "https://example.test/ipt", "intellectualrights": "CC-BY 4.0",
               "citation": "x", "extent": "POLYGON((-77 38,-76 38,-76 39,-77 39,-77 38))", "contacts": []}


def test_malformed_postgis_geometry_is_quarantined_not_fatal(db):
    put_records(db, "obis_otn", "dataset", [
        ("ds-good", OTN_DATASET),
        ("ds-bad", {**OTN_DATASET, "id": "ds-bad", "extent": "POLYGON((0 0,1 0,1 1,0 1))"}),  # ring not closed
    ], None)
    db.commit()
    assert map_source(db, "obis_otn") == (1, 1)
    assert [r["uid"] for r in db.execute("select uid from canonical.study")] == ["obis_otn:ds-good"]
    err = db.execute("select source_key from raw.mapping_error").fetchone()
    assert err["source_key"] == "ds-bad"


BLANK_DATASET = {**DATASET, "minLongitude": "", "maxLongitude": "", "minLatitude": "", "maxLatitude": ""}


def test_catalog_batches_are_finalized_before_each_commit(db, monkeypatch):
    import psycopg
    from psycopg.rows import dict_row
    from animalcentral import mapping
    from animalcentral.mappers import atn
    from tests.conftest import TEST_URL

    put_records(db, "atn", "dataset", [("d1", {**BLANK_DATASET, "datasetID": "d1"}),
                                       ("d2", {**BLANK_DATASET, "datasetID": "d2"})], None)
    put_records(db, "atn", "event", [("d1:1", {**ROW, "dataset_id": "d1"}), ("d2:1", {**ROW, "dataset_id": "d2"})], None)
    db.commit()
    map_source(db, "atn")
    seen = []

    def spy(key, payload):
        if key == "d2":  # batch 1 (d1) is committed by now: a second connection sees only committed data
            with psycopg.connect(TEST_URL, row_factory=dict_row) as other:
                seen.append(other.execute("select taxa, footprint is not null f from canonical.study "
                                          "where uid = 'atn:d1'").fetchone())
        return atn.map_dataset(key, payload)

    monkeypatch.setitem(mapping.MAPPERS, "atn", [("dataset", spy), ("event", atn.map_event)])
    map_source(db, "atn", batch_size=1)
    assert seen == [{"taxa": ["Thunnus thynnus"], "f": True}]


def test_finalize_is_scoped_to_its_source(db):
    from animalcentral.mappers import movebank
    put_records(db, "atn", "dataset", [("stanford_import_ssm_public", DATASET)], None)
    put_records(db, "atn", "event", [("s:1", ROW)], None)
    put_records(db, "movebank", "study", [("7", {"id": "7", "name": "mb", "i_have_download_access": "true"})], None)
    put_records(db, "movebank", "event", [("e1", {
        "event_id": "e1", "timestamp": "2019-05-01 12:00:00.000", "location_long": "-75", "location_lat": "39",
        "individual_local_identifier": "a", "tag_local_identifier": "t", "individual_taxon_canonical_name": "Pandion haliaetus",
        "sensor_type_id": "653", "study_id": "7"})], None)
    db.commit()
    map_source(db, "movebank")
    db.execute("update canonical.study set taxa = '{}' where source = 'movebank'")
    db.commit()
    map_source(db, "atn")  # must not refill the movebank study
    assert db.execute("select taxa from canonical.study where source = 'movebank'").fetchone()["taxa"] == []


def test_finalize_keeps_filled_footprint_grows_time_end_and_skips_unchanged_rows(db):
    from animalcentral.mapping import FINALIZE_SQL
    _seed_atn(db, [("s:1", ROW)])
    map_source(db, "atn")
    db.execute("update canonical.study set footprint = ST_GeomFromText('POINT(0 0)', 4326), "
               "time_end = time_end - interval '1 day'")
    db.commit()
    db.execute(FINALIZE_SQL, {"source": "atn"})
    db.commit()
    row = db.execute("select ST_AsText(footprint) f, time_end >= (select max(ts) from canonical.event) ok, "
                     "xmin::text x from canonical.study").fetchone()
    assert row["f"] == "POINT(0 0)" and row["ok"]
    db.execute(FINALIZE_SQL, {"source": "atn"})  # nothing would change now: the row is not rewritten
    db.commit()
    assert db.execute("select xmin::text x from canonical.study").fetchone()["x"] == row["x"]


def test_quarantined_study_is_deleted_with_its_events(db):
    _seed_atn(db, [("s:1", ROW)])
    map_source(db, "atn")
    put_records(db, "atn", "dataset", [("stanford_import_ssm_public", {**DATASET, "minLongitude": "oops"})], None)
    db.commit()
    ok, failed = map_source(db, "atn")
    assert db.execute("select count(*) n from canonical.study").fetchone()["n"] == 0
    assert db.execute("select count(*) n from canonical.event").fetchone()["n"] == 0
    assert failed == 2  # the study, and its event ("study ... missing")


def test_otn_study_taxa_are_filled_from_occurrences_and_listed_by_the_species_api(db):
    put_records(db, "obis_otn", "dataset", [("ds-good", OTN_DATASET)], None)
    put_records(db, "obis_otn", "occurrence", [
        ("o1", {"dataset_id": "ds-good", "organismID": "a1", "scientificName": "Carcharodon carcharias",
                "eventDate": "2020-06-01T12:00:00Z", "decimalLongitude": -76.5, "decimalLatitude": 38.5,
                "samplingProtocol": "acoustic telemetry"}),
    ], None)
    db.commit()
    map_source(db, "obis_otn")
    assert db.execute("select taxa from canonical.study").fetchone()["taxa"] == ["Carcharodon carcharias"]
    species = db.execute("select distinct t as name from canonical.study, unnest(taxa) as t").fetchall()
    assert [r["name"] for r in species] == ["Carcharodon carcharias"]


MB_STUDY = {"id": "77", "name": "Cats", "license_type": "CC_0", "main_location_lat": "36.0",
            "main_location_long": "-78.9", "taxon_ids": "Felis catus", "i_have_download_access": "true",
            "i_can_see_data": "true", "is_test": "false"}
MB_EVENT = {"event_id": "1", "timestamp": "2014-06-29 00:05:35.000", "location_lat": "36.01",
            "location_long": "-78.90", "individual_local_identifier": "Anubis", "tag_local_identifier": "t1",
            "individual_taxon_canonical_name": "", "sensor_type_id": "653", "argos_lc": "",
            "study_id": "77", "license": "CC_0"}


def test_unnamed_events_take_the_species_of_a_single_taxon_study(db):
    # Found in the first live run: 17% of Movebank fixes carry no per-event species, so the species filter
    # never matched them. A study that lists exactly one taxon names its unnamed events and individuals.
    put_records(db, "movebank", "study", [("77", MB_STUDY), ("78", {**MB_STUDY, "id": "78",
                "taxon_ids": "Lynx rufus,Pekania pennanti"})], None)
    put_records(db, "movebank", "event", [
        ("1", MB_EVENT),
        ("2", {**MB_EVENT, "event_id": "2", "timestamp": "2014-06-29 01:00:00.000",
               "individual_taxon_canonical_name": "Felis silvestris"}),
        ("3", {**MB_EVENT, "event_id": "3", "study_id": "78", "individual_local_identifier": "Bob"}),
        ("4", {**MB_EVENT, "event_id": "4", "individual_local_identifier": "Tom"}),  # an individual with no named events
    ], None)
    db.commit()
    map_source(db, "movebank")
    names = {r["source_record_id"]: r["scientific_name"]
             for r in db.execute("select source_record_id, scientific_name from canonical.event")}
    assert names == {"1": "Felis catus", "2": "Felis silvestris", "3": None, "4": "Felis catus"}  # never overwrites; ambiguous stays null
    ind = {r["source_individual_id"]: r["scientific_name"]
           for r in db.execute("select source_individual_id, scientific_name from canonical.individual")}
    assert ind["Bob"] is None and ind["Tom"] == "Felis catus"
