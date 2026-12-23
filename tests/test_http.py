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


def test_post_sends_body_and_headers(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", match_content=b"a=1&b=2", match_headers={"X-Thing": "v"},
                            text="ok")
    assert make().post(URL, content=b"a=1&b=2", headers={"X-Thing": "v"}).text == "ok"


def test_post_retries_on_503(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", status_code=503)
    httpx_mock.add_response(url=URL, method="POST", json={"ok": True})
    waits = []
    assert Http(sleep=waits.append).post(URL, json={"q": 1}).json() == {"ok": True}
    assert waits == [1]


def test_post_error_names_the_method_and_never_the_body(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", status_code=401, text="denied")
    with pytest.raises(HttpError) as err:
        make().post(URL, data={"password": "hunter2"})
    assert err.value.status == 401
    assert str(err.value).startswith("POST ") and "hunter2" not in str(err.value)


def test_redirect_is_refused_when_not_following(httpx_mock):
    # Feeds send keys in headers; a redirect to another host would carry them along.
    httpx_mock.add_response(url=URL, method="POST", status_code=302, headers={"Location": "https://elsewhere.test/"})
    with pytest.raises(HttpError, match="redirect"):
        make(follow_redirects=False).post(URL, content=b"x")


def test_not_modified_is_an_answer_not_a_redirect(httpx_mock):
    httpx_mock.add_response(url=URL, status_code=304)
    assert make(follow_redirects=False).get(URL, headers={"If-None-Match": '"v1"'}).status_code == 304
