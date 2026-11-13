import json
from datetime import datetime
from urllib.parse import parse_qs

import pytest

from animalcentral.feeds.common import FeedError
from animalcentral.feeds.lotek import BASE, Client
from animalcentral.vendors import lotek
from tests.feed_support import NOW, SECRETS, UTC, assert_no_secret, env, http, pulled, team

SETTINGS = {"username_env": "LOTEK_USER", "password_env": "LOTEK_PASSWORD"}
ENV = env(LOTEK_USER="USER", LOTEK_PASSWORD="PASSWORD")
LOGIN = f"{BASE}/user/login"
TOKEN = "tok-AbC123.lotek"
ON = datetime(2026, 11, 1, tzinfo=UTC)


def position(rec, lat, lon, device=45001, **extra):
    """A `gps` position, with the fields the open-source clients read ([COLLAR], [BCTW], [BIOHUB])."""
    return {"ChannelStatus": "", "UploadTimeStamp": rec, "Latitude": lat, "Longitude": lon, "Altitude": 512.4,
            "ECEFx": 0, "ECEFy": 0, "ECEFz": 0, "RxStatus": 0, "PDOP": 1.8, "MainV": 3.52, "BkUpV": 3.6,
            "Temperature": 24, "FixDuration": 30, "bHasTempVoltage": True, "DevName": "Osprey A", "DeltaTime": 0,
            "FixType": 3, "CEPRadius": 0, "CRC": 0, "DeviceID": device, "RecDateTime": rec, **extra}


def client(*deployments, **kw):
    t = team(*(deployments or [("45001", "lotek", ON, None)]))
    return Client(t, SETTINGS, http(), env=kw.get("env", ENV))


def gps_url(device, start, end):
    return httpx_url(f"{BASE}/gps", deviceId=device, dtStart=start, dtEnd=end)


def httpx_url(base, **params):
    import httpx
    return str(httpx.URL(base, params=params))


def add_login(httpx_mock, **kw):
    httpx_mock.add_response(url=LOGIN, method="POST", json={"access_token": TOKEN, "token_type": "bearer",
                                                            "userName": SECRETS["USER"]}, **kw)


def test_logs_in_then_asks_each_device_since_its_deployment(httpx_mock):
    add_login(httpx_mock)
    httpx_mock.add_response(url=gps_url("45001", "2026-11-01T00:00:00Z", "2026-11-13T12:00:00Z"),
                            match_headers={"Authorization": f"Bearer {TOKEN}"},
                            json=[position("2026-11-12T13:00:12", 35.4012345, -76.5023456),
                                  position("2026-11-12T14:00:09", 0, 0),  # no fix ([PNX])
                                  position("2026-11-12T15:00:31", 35.1012345, -76.9023456)])
    pull = client().pull(None, NOW)
    login = httpx_mock.get_requests(url=LOGIN)[0]
    assert parse_qs(login.content.decode()) == {"grant_type": ["password"], "username": [SECRETS["USER"]],
                                                "password": [SECRETS["PASSWORD"]]}
    assert [(i.name, i.explicit) for i in pull.inputs] == [("lotek:45001.csv", True)] and pull.vendor == "lotek"
    assert json.loads(pull.cursor) == {"45001": "2026-11-12T15:00:31Z"}
    assert pull.note == "1 devices asked, 1 with positions"


def test_positions_become_what_the_parser_makes_of_the_csv_export(httpx_mock):
    add_login(httpx_mock)
    httpx_mock.add_response(json=[position("2026-11-12T13:00:12", 35.4012345, -76.5023456, Temperature=-3.5)])
    pull = client().pull(None, NOW)
    fixes = lotek.parse(pull.inputs[0].data.decode()).fixes
    exported = ("Device Name,Device ID,Date & Time [GMT],Latitude,Longitude,Altitude,DOP,Temp [C],Main [V],Back [V]\n"
                "Osprey A,45001,2026-11-12T13:00:12,35.4012345,-76.5023456,512.4,1.8,-3.5,3.52,3.6\n")
    assert fixes == lotek.parse(exported).fixes
    assert fixes[0]["tag"] == "45001" and fixes[0]["ts"] == datetime(2026, 11, 12, 13, 0, 12, tzinfo=UTC)
    assert fixes[0]["extras"]["dop"] == 1.8 and fixes[0]["extras"]["temp_c"] == -3.5


def test_the_window_starts_a_day_before_the_cursor(httpx_mock):
    add_login(httpx_mock)
    httpx_mock.add_response(url=gps_url("45001", "2026-11-09T06:00:00Z", "2026-11-13T12:00:00Z"), json=[])
    pull = client().pull(json.dumps({"45001": "2026-11-10T06:00:00Z"}), NOW)
    assert pull.inputs == [] and pull.cursor is None


def test_the_cursor_never_moves_back(httpx_mock):
    add_login(httpx_mock)
    httpx_mock.add_response(json=[position("2026-11-09T07:00:00", 35.4, -76.5)])  # re-read through the overlap
    assert client().pull(json.dumps({"45001": "2026-11-10T06:00:00Z"}), NOW).cursor is None


def test_ended_deployments_are_not_asked_for(httpx_mock):
    ended = ("45002", "lotek", datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 3, 1, tzinfo=UTC))
    pull = client(ended).pull(json.dumps({"45002": "2026-04-01T00:00:00Z"}), NOW)
    assert pull.inputs == [] and httpx_mock.get_requests() == []  # no login either


@pytest.mark.parametrize("status", [400, 401])
def test_a_refused_login_says_which_variables_to_check(httpx_mock, status):
    httpx_mock.add_response(url=LOGIN, method="POST", status_code=status, json={"error": "invalid_grant"})
    with pytest.raises(FeedError) as err:
        client().pull(None, NOW)
    assert str(err.value) == f"lotek: the login was refused (HTTP {status}): check LOTEK_USER and LOTEK_PASSWORD"
    assert_no_secret(str(err.value))


@pytest.mark.parametrize("status", [401, 403])
def test_unauthorised_gives_a_clear_message_without_secrets(httpx_mock, status):
    add_login(httpx_mock)
    httpx_mock.add_response(status_code=status, text=f"token {TOKEN} for {SECRETS['USER']} expired")
    with pytest.raises(FeedError) as err:
        pulled(client())
    assert "refused the credentials" in str(err.value) and "check LOTEK_USER and LOTEK_PASSWORD" in str(err.value)
    assert TOKEN not in str(err.value)
    assert_no_secret(str(err.value))


def test_a_login_without_a_token_fails(httpx_mock):
    httpx_mock.add_response(url=LOGIN, method="POST", json={"error": "nope"})
    with pytest.raises(FeedError, match="without an access token"):
        client().pull(None, NOW)


def test_server_errors_are_retried_and_a_token_in_an_error_is_masked(httpx_mock):
    add_login(httpx_mock)
    httpx_mock.add_response(status_code=502)
    httpx_mock.add_response(status_code=400, text=f"bad request, Authorization: Bearer {TOKEN}")
    with pytest.raises(FeedError) as err:
        pulled(client())
    assert "400" in str(err.value) and TOKEN not in str(err.value) and "***" in str(err.value)


def test_a_response_that_is_not_a_list_fails(httpx_mock):
    add_login(httpx_mock)
    httpx_mock.add_response(json={"Message": "An error has occurred."})
    with pytest.raises(FeedError, match="did not return a list"):
        pulled(client())


def test_a_deployment_that_has_not_started_is_not_asked_for(httpx_mock):
    future = ("45009", "lotek", datetime(2027, 3, 1, tzinfo=UTC), None)
    pull = client(future).pull(None, NOW)
    assert pull.inputs == [] and httpx_mock.get_requests() == []  # never a window that ends before it starts


def test_one_failing_device_does_not_stop_the_others(httpx_mock):
    add_login(httpx_mock)
    httpx_mock.add_response(url=gps_url("45001", "2026-11-01T00:00:00Z", "2026-11-13T12:00:00Z"), status_code=404,
                            text="No device 45001")
    httpx_mock.add_response(url=gps_url("45002", "2026-11-01T00:00:00Z", "2026-11-13T12:00:00Z"),
                            json=[position("2026-11-12T13:00:12", 35.4, -76.5, device=45002)])
    pull = client(("45001", "lotek", ON, None), ("45002", "lotek", ON, None)).pull(None, NOW)
    assert list(pull.failures) == ["device 45001"] and "404" in pull.failures["device 45001"]
    assert [i.name for i in pull.inputs] == ["lotek:45002.csv"]
    assert json.loads(pull.cursor) == {"45002": "2026-11-12T13:00:12Z"}  # the failed device keeps its cursor


def test_a_fix_dated_in_the_future_cannot_push_the_cursor_past_now(httpx_mock):
    add_login(httpx_mock)
    httpx_mock.add_response(json=[position("2026-11-12T13:00:12", 35.4, -76.5),
                                  position("2031-01-01T00:00:00", 35.5, -76.5)])  # a glitched clock on the tag
    pull = client().pull(None, NOW)
    assert json.loads(pull.cursor) == {"45001": "2026-11-13T13:00:00Z"}  # now plus an hour of clock skew
    assert pull.warnings == ["45001: a fix is dated 2031-01-01T00:00:00Z, in the future; the cursor stops at "
                             "2026-11-13T13:00:00Z"]


def test_slash_dates_from_the_api_are_read_month_first_even_when_no_day_is_above_12(httpx_mock):
    add_login(httpx_mock)
    httpx_mock.add_response(json=[position("11/5/2026 1:00:00 PM", 35.4, -76.5),  # .NET's en-US default
                                  position("11/6/2026 2:00:00 AM", 35.5, -76.5)])
    pull = pulled(client())
    fixes = lotek.parse(pull.inputs[0].data.decode()).fixes
    assert [f["ts"] for f in fixes] == [datetime(2026, 11, 5, 13, tzinfo=UTC), datetime(2026, 11, 6, 2, tzinfo=UTC)]
