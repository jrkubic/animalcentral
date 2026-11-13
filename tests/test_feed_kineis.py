import json
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from animalcentral.feeds.common import FeedError
from animalcentral.feeds.kineis import API, TOKEN_URL, Client
from animalcentral.vendors import kineis
from tests.feed_support import NOW, SECRETS, UTC, assert_no_secret, env, http, pulled, team

FIXTURES = Path(__file__).parent / "fixtures" / "vendors"
SETTINGS = {"username_env": "KINEIS_USER", "password_env": "KINEIS_PASSWORD"}
ENV = env(KINEIS_USER="USER", KINEIS_PASSWORD="PASSWORD")
BULK = f"{API}/retrieve-bulk"
ON = datetime(2025, 8, 1, tzinfo=UTC)
TOKENS = ["eyJ.first.jwt", "eyJ.second.jwt"]
FIXTURE = (FIXTURES / "kineis-bulk.json").read_text(encoding="utf-8")


def pages():
    """The fixture's messages split over two pages, as raw text (ids above 2^53 written as bare numbers)."""
    data = json.loads(FIXTURE, parse_int=str)
    first, second = data["contents"][:3], data["contents"][3:]

    def page(contents, more, cursor):
        # re-serialise, then unquote the big ids again: the server sends them as JSON numbers
        text = json.dumps({"contents": contents, "pageInfo": {"hasNextPage": more, "hasPreviousPage": False,
                                                              "endCursor": cursor}})
        for big in ("59220647342112783", "1229782859166781441"):
            text = text.replace(f'"{big}"', big)
        return text
    return page(first, True, "c1"), page(second, False, "c2")


def add_token(httpx_mock, token=TOKENS[0]):
    httpx_mock.add_response(url=TOKEN_URL, method="POST", json={"access_token": token, "expires_in": 300})


def client(*deployments):
    t = team(*(deployments or [("286541", "kineis", ON, None)]))
    return Client(t, SETTINGS, http(), env=ENV)


def bodies(httpx_mock):
    return [json.loads(r.content) for r in httpx_mock.get_requests(url=BULK)]


def test_token_then_pages_until_there_is_no_next_page(httpx_mock):
    one, two = pages()
    add_token(httpx_mock)
    httpx_mock.add_response(url=BULK, method="POST", text=one, match_headers={"Authorization": f"Bearer {TOKENS[0]}"})
    httpx_mock.add_response(url=BULK, method="POST", text=two)
    pull = client().pull(None, NOW)
    token = httpx_mock.get_requests(url=TOKEN_URL)[0]
    assert parse_qs(token.content.decode()) == {"grant_type": ["password"], "client_id": ["api-telemetry"],
                                                "username": [SECRETS["USER"]], "password": [SECRETS["PASSWORD"]]}
    first, second = bodies(httpx_mock)
    assert first == {"pagination": {"first": 1000}, "retrieveDoppler": True, "retrieveGpsLoc": True,
                     "retrieveMetadata": True, "deviceRefs": ["286541"], "fromDatetime": "2025-08-01T00:00:00.000Z",
                     "toDatetime": "2026-11-13T12:00:00.000Z", "datetimeFormat": "DATETIME"}
    assert second["pagination"] == {"first": 1000, "after": "c1"}
    assert [i.name for i in pull.inputs] == ["kineis:retrieve-bulk-286541.json"] and pull.vendor == "kineis"
    # per device: the newest message of 286541 (the fixture's last message has no deviceRef and moves nothing)
    assert json.loads(pull.cursor) == {"286541": "2025-08-10T21:00:00Z"}


def test_the_pages_parse_like_the_saved_response_with_big_ids_intact(httpx_mock):
    one, two = pages()
    add_token(httpx_mock)
    httpx_mock.add_response(url=BULK, method="POST", text=one)
    httpx_mock.add_response(url=BULK, method="POST", text=two)
    pulled = kineis.parse(client().pull(None, NOW).inputs[0].data.decode()).fixes
    assert pulled == kineis.parse(FIXTURE).fixes
    assert "59220647342112783" in {f["extras"].get("device_msg_uid") for f in pulled}


def test_the_window_starts_a_day_before_the_cursor(httpx_mock):
    add_token(httpx_mock)
    httpx_mock.add_response(url=BULK, method="POST", json={"contents": [], "pageInfo": {"hasNextPage": False}})
    pull = client().pull(json.dumps({"286541": "2026-11-12T08:30:15.250000Z"}), NOW)
    assert bodies(httpx_mock)[0]["fromDatetime"] == "2026-11-11T08:30:15.250Z"
    assert pull.inputs == [] and pull.cursor is None


def test_an_expired_token_is_renewed_once_mid_pull(httpx_mock):
    one, two = pages()
    add_token(httpx_mock)
    httpx_mock.add_response(url=BULK, method="POST", text=one)
    httpx_mock.add_response(url=BULK, method="POST", status_code=401, json={"code": "401", "msg": "expired"})
    add_token(httpx_mock, TOKENS[1])
    httpx_mock.add_response(url=BULK, method="POST", text=two, match_headers={"Authorization": f"Bearer {TOKENS[1]}"})
    assert len(client().pull(None, NOW).inputs) == 1
    assert [b["pagination"].get("after") for b in bodies(httpx_mock)] == [None, "c1", "c1"]


def test_a_401_after_renewing_is_a_credentials_message(httpx_mock):
    add_token(httpx_mock)
    httpx_mock.add_response(url=BULK, method="POST", status_code=401, text=f"denied {TOKENS[0]}")
    add_token(httpx_mock, TOKENS[1])
    httpx_mock.add_response(url=BULK, method="POST", status_code=401, text=f"denied {TOKENS[1]}")
    with pytest.raises(FeedError) as err:
        client().pull(None, NOW)
    assert "refused the credentials (HTTP 401): check KINEIS_USER and KINEIS_PASSWORD" in str(err.value)
    assert not any(t in str(err.value) for t in TOKENS)


@pytest.mark.parametrize("status", [400, 401])
def test_a_refused_token_request_says_which_variables_to_check(httpx_mock, status):
    httpx_mock.add_response(url=TOKEN_URL, method="POST", status_code=status,
                            json={"error": "invalid_grant", "error_description": f"bad {SECRETS['USER']}"})
    with pytest.raises(FeedError) as err:
        client().pull(None, NOW)
    assert str(err.value) == f"kineis: the login was refused (HTTP {status}): check KINEIS_USER and KINEIS_PASSWORD"
    assert_no_secret(str(err.value))


def test_server_errors_are_retried(httpx_mock):
    add_token(httpx_mock)
    httpx_mock.add_response(url=BULK, method="POST", status_code=503)
    httpx_mock.add_response(url=BULK, method="POST", text=FIXTURE)
    assert len(client().pull(None, NOW).inputs) == 1


def test_an_error_body_with_the_token_is_masked(httpx_mock):
    add_token(httpx_mock)
    httpx_mock.add_response(url=BULK, method="POST", status_code=400,
                            json={"origin": "api", "type": "BAD_REQUEST", "code": "400",
                                  "msg": f"bad header Bearer {TOKENS[0]} for {SECRETS['USER']}"})
    with pytest.raises(FeedError) as err:
        pulled(client())
    assert "BAD_REQUEST" in str(err.value) and TOKENS[0] not in str(err.value)
    assert_no_secret(str(err.value))


def test_paging_that_does_not_advance_fails(httpx_mock):
    add_token(httpx_mock)
    for _ in range(2):
        httpx_mock.add_response(url=BULK, method="POST",
                                json={"contents": [], "pageInfo": {"hasNextPage": True, "endCursor": "same"}})
    with pytest.raises(FeedError, match="no new endCursor"):
        pulled(client())


def test_no_kineis_deployments_asks_nothing(httpx_mock):
    pull = client(("45001", "lotek", ON, None)).pull(None, NOW)
    assert pull.inputs == [] and httpx_mock.get_requests() == []


def empty(httpx_mock, n):
    for _ in range(n):
        httpx_mock.add_response(url=BULK, method="POST", json={"contents": [], "pageInfo": {"hasNextPage": False}})


def test_a_device_added_later_gets_its_history(httpx_mock):
    add_token(httpx_mock)
    empty(httpx_mock, 2)
    t = (("A1", "kineis", datetime(2026, 1, 1, tzinfo=UTC), None), ("B2", "kineis", datetime(2026, 10, 1, tzinfo=UTC),
                                                                     None))
    client(*t).pull(json.dumps({"A1": "2026-11-13T11:00:00Z"}), NOW)
    asked = sorted((b["deviceRefs"], b["fromDatetime"]) for b in bodies(httpx_mock))
    assert asked == [(["A1"], "2026-11-12T11:00:00.000Z"), (["B2"], "2026-10-01T00:00:00.000Z")]


def test_devices_whose_windows_start_the_same_day_share_a_request(httpx_mock):
    add_token(httpx_mock)
    empty(httpx_mock, 1)
    t = (("A1", "kineis", ON, None), ("B2", "kineis", ON, None))
    client(*t).pull(json.dumps({"A1": "2026-11-13T11:00:00Z", "B2": "2026-11-13T02:00:00Z"}), NOW)
    assert [(b["deviceRefs"], b["fromDatetime"]) for b in bodies(httpx_mock)] == [
        (["A1", "B2"], "2026-11-12T02:00:00.000Z")]


def test_each_device_advances_its_own_cursor_and_a_failed_group_keeps_its_own(httpx_mock):
    add_token(httpx_mock)
    msg = {"deviceRef": "A1", "deviceUid": 1, "msgDatetime": "2026-11-13T10:00:00.000Z", "gpsLocLat": 41.5,
           "gpsLocLon": -70.0, "gpsLocDatetime": "2026-11-13T10:00:00.000Z"}
    t =(("A1", "kineis", ON, None), ("B2", "kineis", datetime(2026, 10, 1, tzinfo=UTC), None))

    def answer(request):
        import httpx
        refs = json.loads(request.content)["deviceRefs"]
        if refs == ["B2"]:
            return httpx.Response(400, text="unknown device B2")
        return httpx.Response(200, json={"contents": [msg], "pageInfo": {"hasNextPage": False}})
    httpx_mock.add_callback(answer, url=BULK, method="POST", is_reusable=True)
    pull = client(*t).pull(json.dumps({"A1": "2026-11-13T09:00:00Z"}), NOW)
    assert list(pull.failures) == ["devices B2"]
    assert json.loads(pull.cursor) == {"A1": "2026-11-13T10:00:00Z"}


def test_a_page_whose_messages_match_no_requested_device_is_a_warning(httpx_mock):
    add_token(httpx_mock)
    stray = {"deviceUid": 70499, "msgDatetime": "2026-11-13T10:00:00.000Z", "gpsLocLat": 41.5, "gpsLocLon": -70.0,
             "gpsLocDatetime": "2026-11-13T10:00:00.000Z"}  # no deviceRef
    httpx_mock.add_response(url=BULK, method="POST", json={"contents": [stray], "pageInfo": {"hasNextPage": False}})
    pull = client().pull(None, NOW)
    assert pull.cursor is None and len(pull.inputs) == 1
    assert pull.warnings == ["devices 286541: a page of 1 messages matched none of the devices asked for (deviceRef "
                             "missing or different); they are imported, but no cursor moved"]
