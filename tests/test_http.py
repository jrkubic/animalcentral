import pytest

from animalcentral.http import Http, HttpError

URL = "https://x.test/a"


def make(**kw):
    return Http(sleep=lambda s: None, **kw)


def test_returns_successful_response(httpx_mock):
    httpx_mock.add_response(url=URL, text="ok")
    assert make().get(URL).text == "ok"


def test_retries_on_503_then_succeeds(httpx_mock):
    httpx_mock.add_response(url=URL, status_code=503)
    httpx_mock.add_response(url=URL, text="ok")
    assert make().get(URL).text == "ok"


def test_gives_up_after_retries(httpx_mock):
    for _ in range(3):
        httpx_mock.add_response(url=URL, status_code=503)
    with pytest.raises(HttpError) as err:
        make(retries=2).get(URL)
    assert err.value.status == 503


def test_404_raises_immediately_with_status(httpx_mock):
    httpx_mock.add_response(url=URL, status_code=404, text="no rows")
    with pytest.raises(HttpError) as err:
        make().get(URL)
    assert err.value.status == 404


def test_throttle_waits_between_calls(httpx_mock):
    httpx_mock.add_response(url=URL, text="a")
    httpx_mock.add_response(url=URL, text="b")
    waits = []
    http = Http(sleep=waits.append, min_interval=5.0)
    http.get(URL)
    http.get(URL)
    assert waits and waits[0] > 4.0
