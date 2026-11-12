"""ingest_events for the ATN, OBIS and Movebank connectors, against the test DB with mocked HTTP."""
import functools
from datetime import date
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


# --- big studies are fetched one calendar month at a time ----------------------------------------

# May to July 2019; the last fix is 2019-07-20, so only May ended more than 30 days before it (closed).
BIG = {**MB_STUDY, "number_of_deployed_locations": "900000",
       "timestamp_first_deployed_location": "2019-05-01 12:00:00.000",
       "timestamp_last_deployed_location": "2019-07-20 08:00:00.000"}
MB_HEADER_ONLY = MB_EVENTS.split("\n", 1)[0] + "\n"


def mb_month_url(study_id, yyyymm):
    return re.compile(rf"https://www\.movebank\.org/.*study_id={study_id}&.*timestamp_start={yyyymm}01000000000.*")


def windows_requested(httpx_mock):
    return [r.url.params.get("timestamp_start", "")[:6] for r in httpx_mock.get_requests()]


def months(httpx_mock, study_id, *yyyymm, text=MB_HEADER_ONLY, **kw):
    for ym in yyyymm:
        httpx_mock.add_response(url=mb_month_url(study_id, ym), text=text, **kw)


def test_month_windows_cover_first_to_last_month():
    ws = movebank.month_windows("2019-11-15 10:00:00.000", "2020-02-03 00:00:00.000", today=date(2026, 1, 1))
    assert [w.label for w in ws] == ["2019-11", "2019-12", "2020-01", "2020-02"]
    assert (ws[0].start, ws[0].end) == ("20191101000000000", "20191130235959999")
    assert ws[3].end == "20200229235959999"  # leap year
    # closed only once a month ended 30 days before the last fix (2020-01-04): late batch uploads still count
    assert [w.closed for w in ws] == [True, True, False, False]
    assert movebank.month_windows("", "2020-02-03 00:00:00.000") == []
    assert movebank.month_windows("2021-01-01", "2020-01-01") == []


def test_month_windows_rein_in_junk_dates():
    today = date(2026, 11, 12)
    ws = movebank.month_windows("1970-01-01 00:00:00.000", "2099-12-31 00:00:00.000", today=today)
    assert ws[0].label == "1978-01" and ws[-1].label == "2026-11"  # no 1970s or future months
    assert [w.label for w in ws if not w.closed] == ["2026-10", "2026-11"]  # recent months stay open


def test_movebank_big_study_is_fetched_month_by_month(db, httpx_mock):
    seed_studies(db, [BIG])
    months(httpx_mock, "42", "201905", text=MB_EVENTS)
    months(httpx_mock, "42", "201906", "201907")
    assert movebank.ingest_events(db, http(), None, window_over=250_000) == 2
    assert windows_requested(httpx_mock) == ["201905", "201906", "201907"]
    assert httpx_mock.get_requests()[0].url.params["timestamp_end"] == "20190531235959999"
    assert get_cursor(db, movebank.SOURCE, "events:42:2019-05") == "done"
    assert get_cursor(db, movebank.SOURCE, "events:42:2019-06") is None  # within 30 days of the last fix
    assert get_cursor(db, movebank.SOURCE, "events:42:2019-07") is None
    assert get_cursor(db, movebank.SOURCE, "events:42") == BIG["timestamp_last_deployed_location"]


def test_movebank_rerun_fetches_only_open_and_new_months(db, httpx_mock):
    seed_studies(db, [BIG])
    months(httpx_mock, "42", "201905", "201906", "201907")
    movebank.ingest_events(db, http(), None, window_over=250_000)
    seed_studies(db, [{**BIG, "timestamp_last_deployed_location": "2019-08-25 00:00:00.000"}])
    months(httpx_mock, "42", "201906", "201907", "201908")
    movebank.ingest_events(db, http(), None, window_over=250_000)
    assert windows_requested(httpx_mock) == ["201905", "201906", "201907", "201906", "201907", "201908"]
    assert get_cursor(db, movebank.SOURCE, "events:42:2019-06") == "done"
    assert get_cursor(db, movebank.SOURCE, "events:42:2019-07") is None


def test_movebank_failed_month_keeps_the_study_open(db, httpx_mock):
    seed_studies(db, [BIG])
    months(httpx_mock, "42", "201905", status_code=400, text="bad request")
    months(httpx_mock, "42", "201906", "201907")
    skips = Skips()
    movebank.ingest_events(db, http(), None, window_over=250_000, skips=skips)
    assert windows_requested(httpx_mock) == ["201905", "201906", "201907"]  # one bad month does not stop the rest
    assert get_cursor(db, movebank.SOURCE, "events:42:2019-05") is None
    assert get_cursor(db, movebank.SOURCE, "events:42") is None
    assert skips.counts() == {"http_error": 1} and "42 2019-05" in skips.items[0][1]


def test_movebank_study_stops_after_three_failed_months_in_a_row(db, httpx_mock):
    seed_studies(db, [{**BIG, "timestamp_first_deployed_location": "2019-01-01 00:00:00.000"}])
    months(httpx_mock, "42", "201901", "201902", "201903", status_code=400, text="bad request")
    skips = Skips()
    movebank.ingest_events(db, http(), None, window_over=250_000, skips=skips)
    assert windows_requested(httpx_mock) == ["201901", "201902", "201903"]  # April to July never asked for
    assert skips.counts() == {"http_error": 3} and get_cursor(db, movebank.SOURCE, "events:42") is None


def test_movebank_study_stops_at_once_when_access_is_refused(db, httpx_mock):
    seed_studies(db, [BIG])
    months(httpx_mock, "42", "201905", status_code=403, text="forbidden")
    movebank.ingest_events(db, http(), None, window_over=250_000)
    assert windows_requested(httpx_mock) == ["201905"]


def test_movebank_big_study_license_is_accepted_once_and_reused(db, httpx_mock):
    seed_studies(db, [BIG])
    months(httpx_mock, "42", "201905", text=MB_LICENSE)
    months(httpx_mock, "42", "201905", text=MB_EVENTS)
    months(httpx_mock, "42", "201906", "201907")
    assert movebank.ingest_events(db, http(), None, window_over=250_000, accept_licenses=True) == 2
    md5 = hashlib.md5(MB_LICENSE.encode("utf-8")).hexdigest()
    reqs = httpx_mock.get_requests()
    assert "license-md5" not in reqs[0].url.params
    assert all(r.url.params["license-md5"] == md5 for r in reqs[1:])
    assert len(licenses(db)) == 1


def test_movebank_big_study_without_license_stops_after_one_request(db, httpx_mock):
    seed_studies(db, [BIG])
    months(httpx_mock, "42", "201905", text=MB_LICENSE)
    skips = Skips()
    movebank.ingest_events(db, http(), None, window_over=250_000, skips=skips)
    assert len(httpx_mock.get_requests()) == 1 and skips.counts() == {"license": 1}


def test_movebank_big_study_without_dates_is_skipped(db, httpx_mock):
    seed_studies(db, [{**BIG, "timestamp_first_deployed_location": ""}])
    skips = Skips()
    assert movebank.ingest_events(db, http(), None, window_over=250_000, skips=skips) == 0
    assert skips.counts() == {"size": 1} and httpx_mock.get_requests() == []


def test_movebank_limit_stops_inside_a_windowed_study(db, httpx_mock):
    seed_studies(db, [BIG])
    months(httpx_mock, "42", "201905", text=MB_EVENTS)
    assert movebank.ingest_events(db, http(), None, window_over=250_000, limit=1) == 1
    assert windows_requested(httpx_mock) == ["201905"]
    assert get_cursor(db, movebank.SOURCE, "events:42:2019-05") is None
    assert get_cursor(db, movebank.SOURCE, "events:42") is None


def test_movebank_limit_used_up_exactly_at_a_month_boundary_keeps_the_study_open(db, httpx_mock):
    seed_studies(db, [BIG])
    months(httpx_mock, "42", "201905", text=MB_EVENTS)  # 2 fixes in the box: exactly the limit
    assert movebank.ingest_events(db, http(), None, window_over=250_000, limit=2) == 2
    assert windows_requested(httpx_mock) == ["201905"]
    assert get_cursor(db, movebank.SOURCE, "events:42:2019-05") == "done"  # May itself is complete
    assert get_cursor(db, movebank.SOURCE, "events:42") is None  # June and July were never fetched


def test_movebank_last_fix_in_the_future_never_completes_the_study(db, httpx_mock):
    seed_studies(db, [{**MB_STUDY, "timestamp_last_deployed_location": "2099-12-31 00:00:00.000"}])
    httpx_mock.add_response(url=mb_url("42"), text=MB_EVENTS)
    assert movebank.ingest_events(db, http(), None) == 2
    assert get_cursor(db, movebank.SOURCE, "events:42") is None  # fetched again next run


def test_movebank_stored_license_is_reused(db, httpx_mock):
    seed_studies(db, [MB_STUDY])
    db.execute("insert into ops.accepted_license (source, study_id, md5, terms) values ('movebank', '42', 'abc', 't')")
    db.commit()
    httpx_mock.add_response(url=mb_url("42"), text=MB_EVENTS)
    assert movebank.ingest_events(db, http(), None, accept_licenses=False) == 2
    (req,) = httpx_mock.get_requests()
    assert req.url.params["license-md5"] == "abc"


def test_movebank_changed_license_must_be_accepted_again(db, httpx_mock):
    seed_studies(db, [MB_STUDY])
    db.execute("insert into ops.accepted_license (source, study_id, md5, terms) values ('movebank', '42', 'old', 't')")
    db.commit()
    httpx_mock.add_response(url=mb_url("42"), text=MB_LICENSE)
    skips = Skips()
    assert movebank.ingest_events(db, http(), None, accept_licenses=False, skips=skips) == 0
    assert skips.counts() == {"license": 1}
    assert licenses(db)[0]["md5"] == "old"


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
