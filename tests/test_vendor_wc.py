from datetime import datetime, timezone
from pathlib import Path

import pytest

from animalcentral.vendors import wc

FIXTURES = Path(__file__).parent / "fixtures" / "vendors"
UTC = timezone.utc


def parse(name):
    return wc.parse((FIXTURES / name).read_bytes().decode("utf-8"))


@pytest.mark.parametrize("text, expected", [
    ("04:03:00 21-Sep-2016", datetime(2016, 9, 21, 4, 3, tzinfo=UTC)),
    ("03:18:01.82 21-Sep-2016", datetime(2016, 9, 21, 3, 18, 1, 820000, tzinfo=UTC)),
    ("16:43:14.254000 07-May-2024", datetime(2024, 5, 7, 16, 43, 14, 254000, tzinfo=UTC)),
    ("6:05:09 7-may-2024", datetime(2024, 5, 7, 6, 5, 9, tzinfo=UTC)),
])
def test_dates_with_and_without_fractional_seconds(text, expected):
    assert wc.parse_date(text) == expected


@pytest.mark.parametrize("text", ["2016-09-21 04:03:00", "04:03:00 21-Foo-2016", "", None])
def test_bad_dates_raise(text):
    with pytest.raises(ValueError):
        wc.parse_date(text)


def test_old_file_with_comma_lines_crlf_and_lower_case_ellipse_columns():
    out = parse("wc-2016-Locations.csv")
    assert out.rows == 7
    assert out.skipped == {"User row (typed-in location)": 1, "Mote row (receiver location)": 1, "no position": 1}
    first, a, z, zero = out.fixes
    assert first == {"tag": "111111", "ts": datetime(2016, 7, 2, 11, 15, 42, tzinfo=UTC), "lon": -75.2955,
                     "lat": 35.2101, "sensor": "argos", "lc": "2", "error_m": 377.0, "fix_type": "Argos",
                     "extras": {"deploy_id": "LH2016_A", "instr": "SPOT", "semi_major_m": 1021.0,
                                "semi_minor_m": 140.0, "orientation_deg": 96.0}}
    assert a["lc"] == "A" and a["error_m"] == 1520
    assert z["lc"] == "Z" and z["error_m"] is None and z["extras"]["comment"] == "Lon > 4 deviations from mean"
    assert zero["error_m"] == 2950  # a 0 radius means none: fall back to the semi-major axis


def test_2024_file_title_case_fastgps_and_deploy_id_fallback():
    out = parse("wc-2024-1-Locations.csv")
    assert out.rows == 5 and not out.skipped
    gps6, gps_blank, argos_a, argos_b, no_ptt = out.fixes
    assert gps6["sensor"] == "gps" and gps6["lc"] is None and gps6["fix_type"] == "FastGPS"
    assert gps6["ts"] == datetime(2024, 8, 14, 8, 12, 44, 254000, tzinfo=UTC) and gps6["extras"]["satellites"] == 6
    assert "satellites" not in gps_blank["extras"]  # 2016-17 FastGPS rows leave Quality blank
    assert argos_a["lc"] == "A" and argos_a["error_m"] is None  # no ellipse on this A row
    # Title Case ellipse columns are found too
    assert argos_b["lc"] == "B" and argos_b["error_m"] == 2210 and argos_b["extras"]["semi_major_m"] == 8120
    assert no_ptt["tag"] == "LH2024_C"


def test_a_file_without_the_columns_is_rejected():
    with pytest.raises(ValueError, match="no header"):
        wc.parse("DeployID,Ptt,Instr,RecordType,MsgCount\nx,1,SPOT,DS,3\n")  # an -Argos.csv, not Locations
