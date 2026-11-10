import httpx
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
    waits = []
    with pytest.raises(HttpError) as err:
        Http(sleep=waits.append, retries=2).get(URL)
    assert err.value.status == 503
    assert waits == [1, 2]


@pytest.mark.parametrize("status", [429, 503])
def test_honours_numeric_retry_after(httpx_mock, status):
    httpx_mock.add_response(url=URL, status_code=status, headers={"Retry-After": "7"})
    httpx_mock.add_response(url=URL, text="ok")
    waits = []
    assert Http(sleep=waits.append).get(URL).text == "ok"
    assert waits == [7]


def test_retry_after_is_capped_at_60s(httpx_mock):
    httpx_mock.add_response(url=URL, status_code=429, headers={"Retry-After": "3600"})
    httpx_mock.add_response(url=URL, text="ok")
    waits = []
    Http(sleep=waits.append).get(URL)
    assert waits == [60]


def test_non_numeric_retry_after_falls_back_to_backoff(httpx_mock):
    httpx_mock.add_response(url=URL, status_code=503, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})
    httpx_mock.add_response(url=URL, text="ok")
    waits = []
    Http(sleep=waits.append).get(URL)
    assert waits == [1]


def test_connect_error_is_retried(httpx_mock):
    httpx_mock.add_exception(httpx.ConnectError("refused"), url=URL)
    httpx_mock.add_response(url=URL, text="ok")
    waits = []
    assert Http(sleep=waits.append).get(URL).text == "ok"
    assert waits == [1]


def test_timeout_is_retried_only_once(httpx_mock):
    httpx_mock.add_exception(httpx.ReadTimeout("slow"), url=URL)
    httpx_mock.add_exception(httpx.ReadTimeout("slow"), url=URL)
    waits = []
    with pytest.raises(HttpError):
        Http(sleep=waits.append, retries=4).get(URL)
    assert waits == [1]


def test_non_transport_request_error_is_not_retried(httpx_mock):
    httpx_mock.add_exception(httpx.TooManyRedirects("loop"), url=URL)
    waits = []
    with pytest.raises(HttpError):
        Http(sleep=waits.append).get(URL)
    assert waits == []


def test_404_raises_immediately_with_status(httpx_mock):
    httpx_mock.add_response(url=URL, status_code=404, text="no rows")
    waits = []
    with pytest.raises(HttpError) as err:
        Http(sleep=waits.append).get(URL)
    assert err.value.status == 404
    assert waits == []


def test_throttle_waits_between_calls(httpx_mock):
    httpx_mock.add_response(url=URL, text="a")
    httpx_mock.add_response(url=URL, text="b")
    waits = []
    http = Http(sleep=waits.append, min_interval=5.0)
    http.get(URL)
    http.get(URL)
    assert waits and waits[0] > 4.0
