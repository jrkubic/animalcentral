"""ingest_events for the ATN, OBIS and Movebank connectors, against the test DB with mocked HTTP."""
import functools
import hashlib
import re

import pytest

from animalcentral.connectors import atn, movebank, obis
from animalcentral.http import Http
from animalcentral.ops import Skips, get_cursor
from animalcentral.raw import put_records

pytestmark = pytest.mark.db

STANFORD = {
    "datasetID": "stanford_import_ssm_public", "minLongitude": "-179.9715", "maxLongitude": "179.9558",
    "minLatitude": "-82.44846", "maxLatitude": "73.478", "maxTime": "2018-01-29T17:55:00Z",
    "attrs": {"license": "Free"}, "variables": ["latitude", "longitude", "time", "genus", "species", "topp_id"],
}
# Live catalog entry with no position variables: ERDDAP answers 400 to a lat/lon constraint.
CONTACTS = {
    "datasetID": "ioos_atn_contacts", "minLongitude": "NaN", "maxLongitude": "NaN", "minLatitude": "NaN",
    "maxLatitude": "NaN", "maxTime": "", "attrs": {},
    "variables": ["event_id", "contact_name", "contact_email", "institution"],
}
ROWS_CSV = """time,latitude,longitude,genus,species,topp_id
UTC,degrees_north,degrees_east,,,
2002-01-12T05:00:00Z,34.5798,-76.423,Thunnus,thynnus,5102357
2002-01-13T05:00:00Z,34.574512,-76.514244,Thunnus,thynnus,5102357
"""
STANFORD_URL = re.compile(r".*/tabledap/stanford_import_ssm_public\.csv\?.*")


def http():
    return Http(sleep=lambda s: None)


def seed(db, source, datasets):
    put_records(db, source, "dataset", datasets, None)
    db.commit()


def count(db, source, kind):
    return db.execute("select count(*) as n from raw.record where source = %s and kind = %s",
                      (source, kind)).fetchone()["n"]


def test_atn_skips_dataset_without_positions(db, httpx_mock):
    seed(db, "atn", [("ioos_atn_contacts", CONTACTS), ("stanford_import_ssm_public", STANFORD)])
    httpx_mock.add_response(url=STANFORD_URL, text=ROWS_CSV)
    assert atn.ingest_events(db, http(), None) == 2
    (req,) = httpx_mock.get_requests()
    assert "stanford_import_ssm_public" in str(req.url)
    assert count(db, "atn", "event") == 2


def test_atn_http_error_on_one_dataset_does_not_stop_the_run(db, httpx_mock):
    broken = {**STANFORD, "datasetID": "atn_broken"}
    seed(db, "atn", [("atn_broken", broken), ("stanford_import_ssm_public", STANFORD)])
    httpx_mock.add_response(url=re.compile(r".*/tabledap/atn_broken\.csv\?.*"), status_code=400,
                            text="Unrecognized constraint variable=longitude")
    httpx_mock.add_response(url=STANFORD_URL, text=ROWS_CSV)
    assert atn.ingest_events(db, http(), None) == 2
    assert get_cursor(db, "atn", "events:atn_broken") is None
    assert get_cursor(db, "atn", "events:stanford_import_ssm_public") == STANFORD["maxTime"]


def test_atn_limited_run_does_not_set_cursor(db, httpx_mock):
    seed(db, "atn", [("stanford_import_ssm_public", STANFORD)])
    httpx_mock.add_response(url=STANFORD_URL, text=ROWS_CSV)
    httpx_mock.add_response(url=STANFORD_URL, text=ROWS_CSV)
    assert atn.ingest_events(db, http(), None, limit=1) == 1
    assert get_cursor(db, "atn", "events:stanford_import_ssm_public") is None
    assert atn.ingest_events(db, http(), None) == 2  # the full run fetches it again
    assert get_cursor(db, "atn", "events:stanford_import_ssm_public") == STANFORD["maxTime"]
    assert atn.ingest_events(db, http(), None) == 0  # unchanged since: skipped, no request
    assert len(httpx_mock.get_requests()) == 2
    assert count(db, "atn", "event") == 2


def test_atn_empty_max_time_is_never_stored(db, httpx_mock):
    seed(db, "atn", [("stanford_import_ssm_public", {**STANFORD, "maxTime": ""})])
    httpx_mock.add_response(url=STANFORD_URL, text=ROWS_CSV)
    httpx_mock.add_response(url=STANFORD_URL, text=ROWS_CSV)
    assert atn.ingest_events(db, http(), None) == 2
    assert get_cursor(db, "atn", "events:stanford_import_ssm_public") is None
    assert atn.ingest_events(db, http(), None) == 2
    assert len(httpx_mock.get_requests()) == 2


CATALOG_CSV = """datasetID,title,institution,minLongitude,maxLongitude,minLatitude,maxLatitude,minTime,maxTime,infoUrl
,,,degrees_east,degrees_east,degrees_north,degrees_north,UTC,UTC,
allDatasets,"* The List of All Active Datasets in this ERDDAP *",,,,,,,,
ioos_atn_contacts,"ATN contacts",ATN,NaN,NaN,NaN,NaN,,,https://atn.ioos.us
"""
INFO_CSV = """Row Type,Variable Name,Attribute Name,Data Type,Value
variable,event_id,,String,
"""


def test_atn_catalog_empty_max_time_is_never_stored(db, httpx_mock):
    for _ in range(2):
        httpx_mock.add_response(url=re.compile(r".*/tabledap/allDatasets\.csv.*"), text=CATALOG_CSV)
        httpx_mock.add_response(url=re.compile(r".*/info/ioos_atn_contacts/index\.csv"), text=INFO_CSV)
    assert atn.ingest_catalog(db, http(), None) == 1
    assert get_cursor(db, "atn", "info:ioos_atn_contacts") is None
    assert atn.ingest_catalog(db, http(), None) == 1  # info fetched again


OBIS_DS = {"id": "d1", "title": "T", "extent": "POLYGON((-77 38,-76 38,-76 39,-77 39,-77 38))",
           "updated": "2026-09-23T12:22:13.447Z"}
OCC_URL = re.compile(r"https://api\.obis\.org/v3/occurrence.*")


def occ_pages(httpx_mock):
    """Five occurrences served in pages of two (iter_occurrences is patched to page_size=2)."""
    for ids in (["a", "b"], ["c", "d"], ["e"]):
        httpx_mock.add_response(url=OCC_URL, json={"results": [{"id": i, "dataset_id": "d1"} for i in ids]})


@pytest.fixture
def small_pages(monkeypatch):
    monkeypatch.setattr(obis, "iter_occurrences", functools.partial(obis.iter_occurrences, page_size=2))


def test_obis_limited_run_does_not_set_cursor(db, httpx_mock, small_pages):
    seed(db, obis.SOURCE, [("d1", OBIS_DS)])
    httpx_mock.add_response(url=OCC_URL, json={"results": [{"id": "a"}, {"id": "b"}]})
    httpx_mock.add_response(url=OCC_URL, json={"results": [{"id": "c"}, {"id": "d"}]})
    assert obis.ingest_events(db, http(), None, limit=3) == 3
    assert get_cursor(db, obis.SOURCE, "events:d1") is None
    _, second = httpx_mock.get_requests()
    assert second.url.params["after"] == "b"
    occ_pages(httpx_mock)
    assert obis.ingest_events(db, http(), None) == 5  # the full run pages through it again
    assert get_cursor(db, obis.SOURCE, "events:d1") == OBIS_DS["updated"]
    assert count(db, obis.SOURCE, "occurrence") == 5


def test_obis_empty_updated_is_never_stored(db, httpx_mock, small_pages):
    seed(db, obis.SOURCE, [("d1", {**OBIS_DS, "updated": None})])
    occ_pages(httpx_mock)
    assert obis.ingest_events(db, http(), None) == 5
    assert get_cursor(db, obis.SOURCE, "events:d1") is None
    occ_pages(httpx_mock)
    assert obis.ingest_events(db, http(), None) == 5


MB_STUDY = {"id": "42", "name": "Osprey (synthetic fixture)", "license_type": "CC_BY", "i_have_download_access": "true",
            "is_test": "false", "main_location_long": "-75.1", "main_location_lat": "39.2",
            "number_of_deployed_locations": "4", "timestamp_last_deployed_location": "2019-09-01 12:00:00.000"}
MB_EVENTS = (
    "event_id,timestamp,location_long,location_lat,individual_local_identifier,tag_local_identifier,"
    "individual_taxon_canonical_name,sensor_type_id,argos_lc\n"
    "101,2019-05-01 12:00:00.000,-75.1,39.2,osprey-1,tag-9,Pandion haliaetus,653,\n"
    "102,2019-05-01 13:00:00.000,,,osprey-1,tag-9,Pandion haliaetus,653,\n"
    "103,2019-05-09 13:00:00.000,-58.0,-3.1,osprey-1,tag-9,Pandion haliaetus,653,\n"
    "104,2019-05-02 12:00:00.000,-75.3,39.0,osprey-1,tag-9,Pandion haliaetus,653,\n"
)
MB_LICENSE = "<html><body>License terms: cite the study owner (synthetic fixture)</body></html>"


def mb_url(study_id):
    return re.compile(rf"https://www\.movebank\.org/movebank/service/direct-read\?.*study_id={study_id}&.*")


def seed_studies(db, studies):
    put_records(db, movebank.SOURCE, "study", [(s["id"], s) for s in studies], None)
    db.commit()


def licenses(db):
    return db.execute("select study_id, md5, terms from ops.accepted_license").fetchall()


def test_movebank_limited_run_does_not_set_cursor(db, httpx_mock):
    seed_studies(db, [MB_STUDY])
    httpx_mock.add_response(url=mb_url("42"), text=MB_EVENTS)
    httpx_mock.add_response(url=mb_url("42"), text=MB_EVENTS)
    assert movebank.ingest_events(db, http(), None, limit=1) == 1
    assert get_cursor(db, movebank.SOURCE, "events:42") is None
    assert movebank.ingest_events(db, http(), None) == 2  # the full run fetches it again
    assert get_cursor(db, movebank.SOURCE, "events:42") == MB_STUDY["timestamp_last_deployed_location"]
    assert movebank.ingest_events(db, http(), None) == 0  # unchanged since: skipped, no request
    assert len(httpx_mock.get_requests()) == 2
    assert count(db, movebank.SOURCE, "event") == 2


def test_movebank_empty_marker_is_never_stored(db, httpx_mock):
    seed_studies(db, [{**MB_STUDY, "timestamp_last_deployed_location": ""}])
    httpx_mock.add_response(url=mb_url("42"), text=MB_EVENTS)
    httpx_mock.add_response(url=mb_url("42"), text=MB_EVENTS)
    assert movebank.ingest_events(db, http(), None) == 2
    assert get_cursor(db, movebank.SOURCE, "events:42") is None
    assert movebank.ingest_events(db, http(), None) == 2
    assert len(httpx_mock.get_requests()) == 2


def test_movebank_license_is_skipped_without_accept(db, httpx_mock):
    seed_studies(db, [MB_STUDY])
    httpx_mock.add_response(url=mb_url("42"), text=MB_LICENSE)
    assert movebank.ingest_events(db, http(), None, accept_licenses=False) == 0
    assert licenses(db) == []
    assert count(db, movebank.SOURCE, "event") == 0
    assert get_cursor(db, movebank.SOURCE, "events:42") is None
    (req,) = httpx_mock.get_requests()
    assert "license-md5" not in req.url.params


def test_movebank_license_is_stored_when_accepted(db, httpx_mock):
    seed_studies(db, [MB_STUDY])
    httpx_mock.add_response(url=mb_url("42"), text=MB_LICENSE)
    httpx_mock.add_response(url=mb_url("42"), text=MB_EVENTS)
    assert movebank.ingest_events(db, http(), None, accept_licenses=True) == 2
    md5 = hashlib.md5(MB_LICENSE.encode("utf-8")).hexdigest()
    assert licenses(db) == [{"study_id": "42", "md5": md5, "terms": MB_LICENSE}]
    assert httpx_mock.get_requests()[1].url.params["license-md5"] == md5
    assert count(db, movebank.SOURCE, "event") == 2
    payload = db.execute("select payload from raw.record where source = 'movebank' and source_key = '101'"
                         ).fetchone()["payload"]
    assert payload["study_id"] == "42" and payload["license"] == "CC_BY"


def test_movebank_http_error_on_one_study_does_not_stop_the_run(db, httpx_mock):
    seed_studies(db, [{**MB_STUDY, "id": "41"}, MB_STUDY])
    httpx_mock.add_response(url=mb_url("41"), status_code=400, text="bad request")
    httpx_mock.add_response(url=mb_url("42"), text=MB_EVENTS)
    assert movebank.ingest_events(db, http(), None) == 2
    assert get_cursor(db, movebank.SOURCE, "events:41") is None
    assert get_cursor(db, movebank.SOURCE, "events:42") == MB_STUDY["timestamp_last_deployed_location"]


def test_movebank_unexpected_response_on_one_study_does_not_stop_the_run(db, httpx_mock):
    seed_studies(db, [{**MB_STUDY, "id": "41"}, MB_STUDY])
    httpx_mock.add_response(url=mb_url("41"), text="<html>down for maintenance (synthetic fixture)</html>")
    httpx_mock.add_response(url=mb_url("42"), text=MB_EVENTS)
    assert movebank.ingest_events(db, http(), None) == 2
    assert get_cursor(db, movebank.SOURCE, "events:41") is None
    assert get_cursor(db, movebank.SOURCE, "events:42") == MB_STUDY["timestamp_last_deployed_location"]


def test_movebank_limit_exactly_equal_to_clipped_rows_still_sets_cursor(db, httpx_mock):
    seed_studies(db, [MB_STUDY])
    httpx_mock.add_response(url=mb_url("42"), text=MB_EVENTS)
    assert movebank.ingest_events(db, http(), None, limit=2) == 2  # both in-box rows fit: not truncated
    assert get_cursor(db, movebank.SOURCE, "events:42") == MB_STUDY["timestamp_last_deployed_location"]


def test_movebank_logs_studies_skipped_for_size(db, httpx_mock, caplog):
    seed_studies(db, [{**MB_STUDY, "id": "50", "number_of_deployed_locations": "900000"}, MB_STUDY])
    httpx_mock.add_response(url=mb_url("42"), text=MB_EVENTS)
    with caplog.at_level("WARNING"):
        movebank.ingest_events(db, http(), None, max_locations=250_000)
    assert "1 Movebank studies skipped for size" in caplog.text and "50 (900000)" in caplog.text
    assert len(httpx_mock.get_requests()) == 1  # the big study was never requested


# --- skips are reported to the caller, not only logged -------------------------------------------

def test_atn_reports_skipped_datasets(db, httpx_mock):
    broken = {**STANFORD, "datasetID": "atn_broken"}
    seed(db, "atn", [("ioos_atn_contacts", CONTACTS), ("atn_broken", broken), ("stanford_import_ssm_public", STANFORD)])
    httpx_mock.add_response(url=re.compile(r".*/tabledap/atn_broken\.csv\?.*"), status_code=400, text="bad")
    httpx_mock.add_response(url=STANFORD_URL, text=ROWS_CSV)
    skips = Skips()
    assert atn.ingest_events(db, http(), None, skips=skips) == 2
    assert skips.counts() == {"not_tracks": 1, "http_error": 1}
    assert [d for k, d in skips.items if k == "not_tracks"] == ["ioos_atn_contacts"]
    assert "atn_broken" in [d for k, d in skips.items if k == "http_error"][0]


def test_movebank_reports_skipped_studies(db, httpx_mock):
    seed_studies(db, [
        {**MB_STUDY, "id": "40"},  # needs a license
        {**MB_STUDY, "id": "41"},  # HTTP error
        {**MB_STUDY, "id": "43"},  # unexpected response
        {**MB_STUDY, "id": "50", "number_of_deployed_locations": "900000"},  # too big
        MB_STUDY,
    ])
    httpx_mock.add_response(url=mb_url("40"), text=MB_LICENSE)
    httpx_mock.add_response(url=mb_url("41"), status_code=400, text="bad request")
    httpx_mock.add_response(url=mb_url("43"), text="<html>down for maintenance</html>")
    httpx_mock.add_response(url=mb_url("42"), text=MB_EVENTS)
    skips = Skips()
    assert movebank.ingest_events(db, http(), None, skips=skips, max_locations=250_000) == 2
    assert skips.counts() == {"license": 1, "size": 1, "unexpected_response": 1, "http_error": 1}
    assert ("license", "40") in skips.items and ("size", "50 (900000)") in skips.items


def test_atn_catalog_survives_a_failing_info_page(db, httpx_mock):
    csv = CATALOG_CSV + 'atn_good,"Good",ATN,-76,-75,30,31,2019-01-01T00:00:00Z,2019-02-01T00:00:00Z,x\n'
    httpx_mock.add_response(url=re.compile(r".*/tabledap/allDatasets\.csv.*"), text=csv)
    httpx_mock.add_response(url=re.compile(r".*/info/ioos_atn_contacts/index\.csv"), status_code=500, text="oops")
    httpx_mock.add_response(url=re.compile(r".*/info/atn_good/index\.csv"), text=INFO_CSV)
    skips = Skips()
    assert atn.ingest_catalog(db, Http(retries=0, sleep=lambda s: None), None, skips=skips) == 1
    assert count(db, "atn", "dataset") == 1
    assert skips.counts() == {"http_error": 1} and "ioos_atn_contacts" in skips.items[0][1]
    assert get_cursor(db, "atn", "info:ioos_atn_contacts") is None


def test_movebank_license_acceptance_survives_a_later_rollback(db, httpx_mock, monkeypatch):
    seed_studies(db, [MB_STUDY])
    httpx_mock.add_response(url=mb_url("42"), text=MB_LICENSE)
    httpx_mock.add_response(url=mb_url("42"), text=MB_EVENTS)

    def boom(*a, **k):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(movebank, "put_records", boom)
    with pytest.raises(RuntimeError):
        movebank.ingest_events(db, http(), None, accept_licenses=True)
    db.rollback()
    assert len(licenses(db)) == 1
