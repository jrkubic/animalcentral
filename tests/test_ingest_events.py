"""ingest_events for the ATN and OBIS connectors, against the test DB with mocked HTTP."""
import functools
import re

import pytest

from animalcentral.connectors import atn, obis
from animalcentral.http import Http
from animalcentral.ops import get_cursor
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
