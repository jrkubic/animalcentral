import re

from animalcentral.connectors import atn
from animalcentral.http import Http

CATALOG_CSV = """datasetID,title,institution,minLongitude,maxLongitude,minLatitude,maxLatitude,minTime,maxTime,infoUrl
,,,degrees_east,degrees_east,degrees_north,degrees_north,UTC,UTC,
allDatasets,"* The List of All Active Datasets in this ERDDAP *",,,,,,,,
stanford_import_ssm_public,"IOOS ATN Trackline Database",ATN,-179.9715,179.9558,-82.44846,73.478,2002-01-12T05:00:00Z,2018-01-29T17:55:00Z,https://atn.ioos.us
"""

INFO_CSV = """Row Type,Variable Name,Attribute Name,Data Type,Value
attribute,NC_GLOBAL,license,String,"Free to use, no warranty"
attribute,NC_GLOBAL,citation,String,Stanford Block Lab
variable,time,,double,
variable,latitude,,float,
variable,longitude,,float,
variable,genus,,String,
variable,species,,String,
variable,topp_id,,int,
attribute,time,units,String,seconds since 1970-01-01T00:00:00Z
"""

ROWS_CSV = """time,latitude,longitude,genus,species,topp_id
UTC,degrees_north,degrees_east,,,
2002-01-12T05:00:00Z,34.5798,-76.423,Thunnus,thynnus,5102357
2002-01-13T05:00:00Z,34.574512,-76.514244,Thunnus,thynnus,5102357
"""


def http():
    return Http(sleep=lambda s: None)


def test_parse_erddap_csv_skips_units_row():
    rows = atn.parse_erddap_csv(ROWS_CSV)
    assert len(rows) == 2 and rows[0]["topp_id"] == "5102357"


def test_fetch_catalog_drops_alldatasets(httpx_mock):
    httpx_mock.add_response(url=re.compile(r".*/tabledap/allDatasets\.csv.*"), text=CATALOG_CSV)
    rows = atn.fetch_catalog(http())
    assert [r["datasetID"] for r in rows] == ["stanford_import_ssm_public"]


def test_fetch_info_reads_globals_and_variables(httpx_mock):
    httpx_mock.add_response(url=re.compile(r".*/info/stanford_import_ssm_public/index\.csv"), text=INFO_CSV)
    info = atn.fetch_info(http(), "stanford_import_ssm_public")
    assert info["attrs"]["license"] == "Free to use, no warranty"
    assert info["variables"] == ["time", "latitude", "longitude", "genus", "species", "topp_id"]


def test_events_url_requests_known_columns_and_encodes_bbox():
    url = atn.events_url("d1", ["time", "latitude", "longitude", "genus", "species", "topp_id", "depth"],
                         (-82.0, 24.0, -65.0, 46.0))
    assert url.startswith("https://atn.ioos.us/erddap/tabledap/d1.csv?time,latitude,longitude,genus,species,topp_id&")
    assert "longitude%3E=-82.0" in url and "latitude%3C=46.0" in url and "depth" not in url


def test_fetch_events_404_means_no_rows(httpx_mock):
    httpx_mock.add_response(url=re.compile(r".*/tabledap/d1\.csv.*"), status_code=404, text="no matching results")
    assert atn.fetch_events(http(), "d1", ["time", "latitude", "longitude"]) == []


def test_event_key_is_stable():
    row = {"time": "t", "latitude": "1", "longitude": "2"}
    assert atn.event_key("d1", row) == atn.event_key("d1", dict(reversed(list(row.items()))))


def test_bbox_overlap_handles_missing_and_wrapped():
    assert atn.overlaps({"minLongitude": "-179.9", "maxLongitude": "179.9", "minLatitude": "-80",
                         "maxLatitude": "70"}, (-82, 24, -65, 46))
    assert not atn.overlaps({"minLongitude": "-170", "maxLongitude": "-160", "minLatitude": "60",
                             "maxLatitude": "70"}, (-82, 24, -65, 46))
    assert atn.overlaps({"minLongitude": "NaN"}, (-82, 24, -65, 46))


def test_event_key_ignores_non_identity_columns():
    row = {"time": "t", "latitude": "1", "longitude": "2", "topp_id": "5"}
    assert atn.event_key("d1", row) == atn.event_key("d1", {**row, "error_radius": "500", "common_name": "x"})
    assert atn.event_key("d1", row) != atn.event_key("d1", {**row, "topp_id": "6"})
    assert atn.event_key("d1", row).startswith("d1:")
