import re

from animalcentral.connectors import obis
from animalcentral.http import Http

OCC = re.compile(r"https://api\.obis\.org/v3/occurrence.*")


def http():
    return Http(sleep=lambda s: None)


def test_fetch_datasets(httpx_mock):
    httpx_mock.add_response(url=re.compile(r"https://api\.obis\.org/v3/dataset.*"),
                            json={"total": 1, "results": [{"id": "d1", "title": "T"}]})
    assert obis.fetch_datasets(http()) == [{"id": "d1", "title": "T"}]
    (req,) = httpx_mock.get_requests()
    assert req.url.params["nodeid"] == "68f83ea7-69a7-44fd-be77-3c3afd6f3cf8"


def test_iter_occurrences_pages_with_after(httpx_mock):
    httpx_mock.add_response(url=OCC, json={"results": [{"id": "a"}, {"id": "b"}]})
    httpx_mock.add_response(url=OCC, json={"results": [{"id": "c"}]})
    pages = list(obis.iter_occurrences(http(), "d1", page_size=2))
    assert [[r["id"] for r in p] for p in pages] == [["a", "b"], ["c"]]
    first, second = httpx_mock.get_requests()
    assert "after" not in first.url.params and second.url.params["after"] == "b"
    assert first.url.params["datasetid"] == "d1" and "POLYGON" in first.url.params["geometry"]


def test_extent_bbox():
    wkt = "POLYGON((-70.42767 42.84458,-59.03361 42.84458,-59.03361 47.03728,-70.42767 47.03728,-70.42767 42.84458))"
    assert obis.extent_bbox(wkt) == (-70.42767, 42.84458, -59.03361, 47.03728)
    assert obis.extent_bbox(None) is None
