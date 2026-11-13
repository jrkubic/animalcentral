import hashlib
import re

import pytest

from animalcentral.connectors import movebank
from animalcentral.http import Http

API = re.compile(r"https://www\.movebank\.org/movebank/service/direct-read.*")
LICENSE = "<html><body>License terms: cite the study owner (synthetic fixture)</body></html>"
LICENSE_BYTES = LICENSE.encode("utf-8")
MAINTENANCE = "<html><body>Movebank is down for maintenance (synthetic fixture)</body></html>"
EVENTS = (
    "event_id,timestamp,location_long,location_lat,individual_local_identifier,tag_local_identifier,"
    "individual_taxon_canonical_name,sensor_type_id,argos_lc\n"
    "101,2019-05-01 12:00:00.000,-75.1,39.2,osprey-1,tag-9,Pandion haliaetus,653,\n"
    "102,2019-05-01 13:00:00.000,,,osprey-1,tag-9,Pandion haliaetus,653,\n"
    "103,2019-05-09 13:00:00.000,-58.0,-3.1,osprey-1,tag-9,Pandion haliaetus,653,\n"
)


def http():
    return Http(sleep=lambda s: None)


def test_fetch_events_accepts_license_when_allowed(httpx_mock):
    httpx_mock.add_response(url=API, text=LICENSE)
    httpx_mock.add_response(url=API, text=EVENTS)
    accepted = []
    rows = list(movebank.fetch_events(http(), "42", accept_license=True,
                                      on_accept=lambda md5, t: accepted.append(md5)))
    assert len(rows) == 3
    md5 = hashlib.md5(LICENSE_BYTES).hexdigest()  # over the bytes Movebank sent
    assert accepted == [md5]
    assert httpx_mock.get_requests()[1].url.params["license-md5"] == md5


def test_fetch_events_refuses_license_by_default(httpx_mock):
    httpx_mock.add_response(url=API, text=LICENSE)
    with pytest.raises(movebank.LicenseNotAccepted):
        movebank.fetch_events(http(), "42", accept_license=False, on_accept=lambda *a: None)


def test_fetch_events_empty_body_means_no_events(httpx_mock):
    httpx_mock.add_response(url=API, text="  \n")
    accepted = []
    rows = movebank.fetch_events(http(), "42", accept_license=True, on_accept=lambda *a: accepted.append(a))
    assert list(rows) == []
    assert accepted == [] and len(httpx_mock.get_requests()) == 1  # no license call


def test_fetch_events_unexpected_page_raises(httpx_mock):
    httpx_mock.add_response(url=API, text=MAINTENANCE)
    with pytest.raises(movebank.MovebankUnexpectedResponse, match=r"42.*down for maintenance"):
        movebank.fetch_events(http(), "42", accept_license=True, on_accept=lambda *a: None)


def test_fetch_events_records_the_acceptance_before_sending_it(httpx_mock):
    # Once the md5 is sent, Movebank may hold the acceptance even if the reply is lost or odd: record it first.
    httpx_mock.add_response(url=API, text=LICENSE)
    httpx_mock.add_response(url=API, text=MAINTENANCE)
    accepted = []
    with pytest.raises(movebank.MovebankUnexpectedResponse):
        movebank.fetch_events(http(), "42", accept_license=True, on_accept=lambda md5, t: accepted.append(md5))
    assert accepted == [hashlib.md5(LICENSE_BYTES).hexdigest()]


def test_license_md5_is_over_raw_bytes(httpx_mock):
    terms = "License terms: cite the study owner, Soci\u00e9t\u00e9 (synthetic fixture)".encode("latin-1")
    httpx_mock.add_response(url=API, content=terms, headers={"content-type": "text/html; charset=iso-8859-1"})
    httpx_mock.add_response(url=API, text=EVENTS)
    accepted = []
    list(movebank.fetch_events(http(), "42", accept_license=True, on_accept=lambda md5, t: accepted.append(md5)))
    assert accepted == [hashlib.md5(terms).hexdigest()]
    assert httpx_mock.get_requests()[1].url.params["license-md5"] == accepted[0]


def test_parse_csv_is_lazy():
    rows = movebank.parse_csv(EVENTS)
    assert iter(rows) is rows  # an iterator: dicts exist only while clip_rows looks at them


def test_clip_rows_drops_empty_and_outside():
    rows = movebank.parse_csv(EVENTS)
    assert [r["event_id"] for r in movebank.clip_rows(rows, (-82, 24, -65, 46))] == ["101"]


@pytest.mark.parametrize("study, expected", [
    ({"i_have_download_access": "true", "is_test": "false", "main_location_long": "-75", "main_location_lat": "39",
      "number_of_deployed_locations": "1000"}, True),
    ({"i_have_download_access": "false", "is_test": "false", "main_location_long": "-75",
      "main_location_lat": "39"}, False),
    ({"i_have_download_access": "true", "is_test": "false", "main_location_long": "10",
      "main_location_lat": "50"}, False),
    ({"i_have_download_access": "true", "is_test": "true", "main_location_long": "-75",
      "main_location_lat": "39"}, False),
    ({"i_have_download_access": "true", "is_test": "false", "main_location_long": "-75", "main_location_lat": "39",
      "number_of_deployed_locations": "9000000"}, False),
])
def test_selected_for_events(study, expected):
    assert movebank.selected_for_events(study, (-82, 24, -65, 46), 2_000_000) is expected
