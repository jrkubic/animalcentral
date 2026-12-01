from datetime import datetime, timezone
from pathlib import Path

import pytest

from animalcentral.vendors import argos

FIXTURES = Path(__file__).parent / "fixtures" / "vendors"
UTC = timezone.utc


def parse(name):
    return argos.parse((FIXTURES / name).read_bytes().decode("utf-8"))


def test_getcsv_keeps_one_fix_per_pass():
    out = parse("argos-getcsv.csv")
    # 8 message rows: 3 + 2 repeat their pass's location, one pass has no location
    assert out.rows == 8 and out.skipped == {"repeated message of a pass": 4, "no location": 1}
    two, a, b = out.fixes
    assert two == {"tag": "171001", "ts": datetime(2024, 6, 3, 10, 14, 58, tzinfo=UTC), "lon": -75.61234,
                   "lat": 36.91234, "sensor": "argos", "lc": "2", "error_m": 412.0, "fix_type": "Argos",
                   "extras": {"program": "12345", "satellite": "MA", "nb_messages": 3, "best_level_db": -128.0,
                              "latitude2": 37.8, "longitude2": -70.1, "semi_major_m": 1180.0, "semi_minor_m": 144.0,
                              "orientation_deg": 97.0, "hdop": 620.0}}
    assert a["lc"] == "A" and a["error_m"] is None and "semi_major_m" not in a["extras"]  # 0.0 means no estimate
    assert b["lc"] == "B" and b["lon"] == -75.5  # the primary solution, not latitude2/longitude2


def test_getcsv_without_a_header_is_rejected():
    body = (FIXTURES / "argos-getcsv.csv").read_text(encoding="utf-8").split("\n", 1)[1]
    with pytest.raises(ValueError, match="header"):
        argos.parse(body)


def test_diag_records():
    out = parse("argos-diag.txt")
    assert out.rows == 4 and out.skipped == {"no position": 1}  # the LC Z pass has '?' placeholders
    one, three, a = out.fixes
    assert one["tag"] == "1701" and one["ts"] == datetime(1999, 12, 15, 20, 17, 40, tzinfo=UTC)  # 2-digit year
    assert (one["lat"], one["lon"], one["lc"], one["error_m"]) == (35.096, -75.753, "1", None)
    assert one["extras"] == {"program": "12345", "iq": "50", "latitude2": 39.869, "longitude2": -67.647,
                             "nb_messages": 6, "best_level_db": -128.0, "pass_duration_s": 448.0, "nopc": 1,
                             "altitude_m": 0.0}
    # southern hemisphere, and a 0-360 longitude brought into -180..180
    assert three["ts"] == datetime(2009, 2, 3, 17, 47, 56, tzinfo=UTC)
    assert (three["lat"], three["lon"]) == (-33.385, pytest.approx(-75.75))
    # the older variant: LI instead of IQ, Dist track instead of NOPC, and a second program
    assert a["tag"] == "1702" and a["lc"] == "A" and a["extras"]["program"] == "54321" and a["extras"]["li"] == "-7"


@pytest.mark.parametrize("yy, year", [("78", 1978), ("99", 1999), ("00", 2000), ("25", 2025)])
def test_diag_two_digit_years(yy, year):
    text = f" 00001  Date : 01.07.{yy} 00:00:00  LC : 2  IQ : 00\n Lat1 : 10.000N  Lon1 : 20.000E  Lat2 : ? Lon2 : ?\n"
    assert parse_one(text)["ts"].year == year


def parse_one(text):
    (fix,) = argos.parse(text).fixes
    return fix


def test_a_bad_getcsv_date_skips_the_row_not_the_file():
    text = (FIXTURES / "argos-getcsv.csv").read_text(encoding="utf-8").replace("2024-06-03T10:14:58.000Z", "garbage")
    out = argos.parse(text)
    assert out.skipped["bad date"] == 3 and len(out.fixes) == 2  # the 3 messages of that pass
