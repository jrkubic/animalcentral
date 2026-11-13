import json
from datetime import datetime, timezone
from pathlib import Path

from animalcentral.vendors import kineis

FIXTURES = Path(__file__).parent / "fixtures" / "vendors"
UTC = timezone.utc
TEXT = (FIXTURES / "kineis-bulk.json").read_text(encoding="utf-8")


def test_one_fix_per_location_with_revisions_and_repeats_collapsed():
    out = kineis.parse(TEXT)
    assert out.rows == 6
    assert out.skipped == {"older Doppler revision": 1, "repeated location": 1, "no location": 1, "position 0,0": 1}
    gps, doppler, b, other = out.fixes  # sorted by tag, then time
    assert gps == {"tag": "286541", "ts": datetime(2025, 8, 10, 15, 10, 18, 1000, tzinfo=UTC), "lon": -69.95123,
                   "lat": 41.55123, "sensor": "gps", "lc": None, "error_m": None, "fix_type": "GPS",
                   "extras": {"device_uid": "70412", "device_msg_uid": "59220647342112783", "speed_mps": 1.2,
                              "heading_deg": 67.5, "altitude_m": 0.0}}
    # revision 2 of location 501 replaces revision 1
    assert (doppler["lat"], doppler["lon"], doppler["lc"], doppler["error_m"]) == (41.51, -69.91, "1", 900.0)
    assert doppler["sensor"] == "argos" and doppler["fix_type"] == "Doppler"
    assert doppler["extras"]["doppler_revision"] == 2 and doppler["extras"]["doppler_loc_id"] == "501"
    # a datetime without Z is UTC; a zero radius is no estimate; classes are upper-cased
    assert b["ts"] == datetime(2025, 8, 10, 19, 2, 0, 500000, tzinfo=UTC) and b["error_m"] is None and b["lc"] == "B"
    # no deviceRef: the deviceUid is the tag; no dopplerDatetime: the epoch milliseconds are used
    assert other["tag"] == "70499" and other["ts"] == datetime(2025, 8, 10, 23, tzinfo=UTC)


def test_message_ids_above_2_53_keep_every_digit():
    ids = {f["extras"].get("device_msg_uid") for f in kineis.parse(TEXT).fixes}
    assert "59220647342112783" in ids and "59220647342112799" in ids
    assert float(59220647342112783) != 59220647342112783  # what a float-based reader would have stored


def test_pages_and_bare_lists_are_accepted():
    page = json.loads(TEXT)
    n = len(kineis.parse(TEXT).fixes)
    assert len(kineis.parse(json.dumps([page, {"contents": []}])).fixes) == n
    assert len(kineis.parse(json.dumps(page["contents"])).fixes) == n


def test_a_revision_resent_with_a_later_acquisition_is_a_repeat_not_an_older_revision():
    page = json.loads(TEXT)
    again = dict(page["contents"][1], deviceMsgUid=1, dopplerAcqDatetime="2025-08-10T16:25:00.000Z")
    out = kineis.parse(json.dumps({"contents": page["contents"] + [again]}))
    assert out.skipped["older Doppler revision"] == 1 and out.skipped["repeated location"] == 2


def test_a_bad_date_skips_that_location_not_the_file():
    page = json.loads(TEXT)
    page["contents"][2]["dopplerDatetime"] = "yesterday"  # location 502; its message's GPS fix is a repeat anyway
    page["contents"][0]["gpsLocDatetime"] = "not a date"  # the first GPS fix: the repeat on message 3 still has it
    out = kineis.parse(json.dumps(page))
    assert out.skipped["bad date"] == 2
    assert [f["fix_type"] for f in out.fixes] == ["GPS", "Doppler", "Doppler"]
