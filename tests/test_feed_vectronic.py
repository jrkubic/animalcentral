import json
from datetime import datetime

import httpx
import pytest

from animalcentral.feeds.common import FeedError
from animalcentral.feeds.vectronic import BASE, Client, read_keys
from animalcentral.team_import import fix_key
from animalcentral.vendors import vectronic
from tests.feed_support import NOW, UTC, assert_no_secret, http, pulled, team

SETTINGS = {"keys_env": "VECTRONIC_KEYS"}
KEY = "6F1A" * 64  # 256 hex characters, as long as some real keys (others are 512)
OTHER_KEY = "B07C" * 64
ON = datetime(2026, 11, 1, tzinfo=UTC)


def keyx(collar, key):
    """A `.keyx` registration file, as Vectronic issues them ([COLLAR] inst/extdata)."""
    return (f'<?xml version="1.0" encoding="utf-8"?>\n<collarKey>\n\t<collar ID="{collar}">\n\t\t<comIDList>\n'
            f'\t\t\t<comID comType="Iridium">300434060000000</comID>\n\t\t</comIDList>\n\t\t<key>{key}</key>\n'
            f'\t\t<collarType>300</collarType>\n\t</collar>\n</collarKey>\n')


@pytest.fixture
def keys(tmp_path):
    folder = tmp_path / "keys"
    (folder / "2026").mkdir(parents=True)
    (folder / "Collar47123_Registration.keyx").write_text(keyx(47123, KEY), encoding="utf-8")
    (folder / "2026" / "Collar47124_Registration.KEYX").write_text(keyx(47124, OTHER_KEY), encoding="utf-8")
    return folder


def position(acquired, lat, lon, collar=47123, fix=5, received="2026-11-12T13:04:51", **extra):
    """A v3 `gps` position as the API sends it: no zone on times, and no key at all for a missing value."""
    p = {"idPosition": 59001121, "idCollar": collar, "acquisitionTime": acquired, "scts": received,
         "originCode": "I", "latitude": lat, "longitude": lon, "height": 352, "dop": 1.6, "idFixType": fix,
         "satCount": 6, "idMortalityStatus": 1, "activity": 0, "mainVoltage": 3.61, "backupVoltage": 3.58,
         "temperature": -4.5, "originCodeString": "Iridium", "mortalityModeString": "normal",
         "fixtypeString": "3D Validated with more than 4 Sats", **extra}
    return {k: v for k, v in p.items() if v is not None}


def gps_url(collar, key, after_scts, after_acquisition):
    return str(httpx.URL(f"{BASE}/{collar}/gps", params={"collarkey": key, "afterScts": after_scts,
                                                         "afterAcquisition": after_acquisition}))


def client(keys, *deployments):
    t = team(*(deployments or [("47123", "vectronic", ON, None)]))
    return Client(t, SETTINGS, http(), env={"VECTRONIC_KEYS": str(keys)})


def test_asks_each_collar_with_its_own_key_since_its_deployment(httpx_mock, keys):
    httpx_mock.add_response(url=gps_url(47123, KEY, "2026-11-01T00:00:00", "2026-11-01T00:00:00"),
                            json=[position("2026-11-12T13:00:12", 48.5123456, -92.8765432),
                                  position("2026-11-12T14:00:40", None, None, fix=0, received="2026-11-12T14:04:02"),
                                  position("2026-11-12T15:00:05", 48.4012, -92.9033, fix=3)])
    pull = client(keys).pull(None, NOW)
    assert [(i.name, i.explicit) for i in pull.inputs] == [("vectronic:47123.csv", True)]
    assert pull.vendor == "vectronic" and pull.note == "1 collars asked, 1 with positions"
    # the cursor is the newest receipt time, no-fix rows included: they were received too
    assert json.loads(pull.cursor) == {"47123": "2026-11-12T14:04:02Z"}
    out = vectronic.parse(pull.inputs[0].data.decode())
    assert out.skipped == {"no fix": 1}
    assert [(f["ts"], f["fix_type"]) for f in out.fixes] == [
        (datetime(2026, 11, 12, 13, 0, 12, tzinfo=UTC), "val. GPS-3D"),
        (datetime(2026, 11, 12, 15, 0, 5, tzinfo=UTC), "GPS-2D")]


def test_the_cursor_is_the_newest_receipt_time(httpx_mock, keys):
    httpx_mock.add_response(json=[position("2026-11-12T13:00:12", 48.5, -92.8, received="2026-11-12T13:04:51"),
                                  position("2026-11-02T09:00:00", 48.5, -92.8, received="2026-11-12T18:30:00")])
    pull = client(keys).pull(None, NOW)
    assert json.loads(pull.cursor) == {"47123": "2026-11-12T18:30:00Z"}  # an old fix that arrived late


def test_a_pulled_fix_and_the_same_fix_exported_get_one_key(httpx_mock, keys):
    httpx_mock.add_response(json=[position("2026-11-13T01:00:12", 48.5123456, -92.8765432)])
    pull = client(keys).pull(None, NOW)
    (pulled_fix,) = vectronic.parse(pull.inputs[0].data.decode()).fixes
    exported = ("No,CollarID,UTC_Date,UTC_Time,Latitude [°],Longitude [°],FixType,Main [V]\n"
                "1,47123,11/13/2026,1:00:12 AM,48.51235,-92.87654,val. GPS-3D,3.61\n")
    (exported_fix,) = vectronic.parse(exported).fixes
    assert fix_key("s", "vectronic", pulled_fix) == fix_key("s", "vectronic", exported_fix)
    assert pulled_fix["extras"]["main_v"] == 3.61 and pulled_fix["extras"]["mortality"] == "normal"


def test_the_window_starts_a_day_before_the_cursor_and_never_before_the_deployment(httpx_mock, keys):
    httpx_mock.add_response(url=gps_url(47123, KEY, "2026-11-09T06:00:00", "2026-11-01T00:00:00"), json=[])
    pull = client(keys).pull(json.dumps({"47123": "2026-11-10T06:00:00Z"}), NOW)
    assert pull.inputs == [] and pull.cursor is None


def test_keys_are_found_in_subfolders_and_a_single_file_works_too(keys):
    assert read_keys(keys) == ({"47123": KEY, "47124": OTHER_KEY}, [])
    assert read_keys(keys / "Collar47123_Registration.keyx") == ({"47123": KEY}, [])


def test_a_collar_without_a_key_fails_alone(httpx_mock, keys):
    httpx_mock.add_response(url=gps_url(47124, OTHER_KEY, "2026-11-01T00:00:00", "2026-11-01T00:00:00"),
                            json=[position("2026-11-12T13:00:12", 48.5, -92.8, collar=47124)])
    pull = client(keys, ("47124", "vectronic", ON, None), ("47999", "vectronic", ON, None)).pull(None, NOW)
    assert pull.failures == {"collar 47999": "no .keyx file for collar 47999 in what VECTRONIC_KEYS names"}
    assert [i.name for i in pull.inputs] == ["vectronic:47124.csv"]
    assert list(json.loads(pull.cursor)) == ["47124"]


def test_a_file_that_is_not_a_key_file_is_a_warning(keys):
    (keys / "notes.keyx").write_text("collar 47125: ask Tom for the key", encoding="utf-8")
    (keys / "empty.keyx").write_text('<?xml version="1.0"?><collarKey/>', encoding="utf-8")
    found, problems = read_keys(keys)
    assert set(found) == {"47123", "47124"}
    assert problems == ["empty.keyx: no collar ID and key in it", "notes.keyx: not a key file (ParseError)"]


def test_a_refused_key_says_which_variable_to_check_without_the_key(httpx_mock, keys):
    httpx_mock.add_response(status_code=403)  # a key that is not this collar's ([LIVE])
    with pytest.raises(FeedError) as err:
        pulled(client(keys))
    assert "collar 47123: the server refused the credentials (HTTP 403): check VECTRONIC_KEYS" in str(err.value)
    assert KEY not in str(err.value)


def test_a_key_echoed_in_an_error_is_masked(httpx_mock, keys):
    httpx_mock.add_response(status_code=400, text=f"bad request for collarkey={KEY}")
    with pytest.raises(FeedError) as err:
        pulled(client(keys))
    assert "400" in str(err.value) and KEY not in str(err.value) and "***" in str(err.value)
    assert_no_secret(str(err.value))


def test_a_missing_key_folder_fails_the_pull_without_naming_it(tmp_path):
    missing = tmp_path / "nowhere"
    with pytest.raises(FeedError) as err:
        client(missing).pull(None, NOW)
    assert str(err.value) == "vectronic: VECTRONIC_KEYS names a folder or file that does not exist"


def test_the_variable_must_be_set():
    with pytest.raises(FeedError, match="set VECTRONIC_KEYS in the environment"):
        Client(team(("47123", "vectronic", ON, None)), SETTINGS, http(), env={})


def test_a_response_that_is_not_a_list_fails(httpx_mock, keys):
    httpx_mock.add_response(json={"timestamp": "2026-11-13T12:00:00", "status": 400, "error": "Bad Request"})
    with pytest.raises(FeedError, match="did not return a list"):
        pulled(client(keys))


def test_ended_and_future_deployments_are_not_asked_for(httpx_mock, keys):
    ended = ("47123", "vectronic", datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 3, 1, tzinfo=UTC))
    future = ("47124", "vectronic", datetime(2027, 3, 1, tzinfo=UTC), None)
    pull = client(keys, ended, future).pull(json.dumps({"47123": "2026-04-01T00:00:00Z"}), NOW)
    assert pull.inputs == [] and pull.note == "no collar to ask" and httpx_mock.get_requests() == []
