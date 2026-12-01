from datetime import datetime, timezone
from pathlib import Path

import pytest

from animalcentral.vendors import lotek

FIXTURES = Path(__file__).parent / "fixtures" / "vendors"
UTC = timezone.utc
HEADER = "Device ID,Date & Time [GMT],Date & Time [Local],Latitude,Longitude,Altitude,Fix Status,DOP"


def parse(name):
    return lotek.parse((FIXTURES / name).read_bytes().decode("utf-8-sig"))


def test_web_service_csv_drops_rows_without_a_fix():
    out = parse("lotek-webservice.csv")
    assert out.rows == 5 and out.skipped == {"no fix": 1, "position 0,0": 1}
    first, kf, ls = out.fixes
    assert first == {"tag": "45001", "ts": datetime(2024, 9, 14, 13, 0, 12, tzinfo=UTC), "lon": -76.5023456,
                     "lat": 35.4012345, "sensor": "gps", "lc": None, "error_m": None, "fix_type": "3D-V Fix",
                     "extras": {"device_name": "Osprey A", "fix_status": "3D-V Fix", "dop": 1.8,
                                "altitude_m": 512.4, "temp_c": 24.0, "main_v": 3.52, "backup_v": 3.6}}
    # LiteTrack statuses are padded and carry the satellite count
    assert kf["fix_type"] == "4 or more SV KF (6 SVs)" and kf["extras"]["satellites"] == 6
    assert ls["ts"] == datetime(2024, 9, 15, 17, 0, 44, tzinfo=UTC) and ls["extras"]["satellites"] == 4


def test_day_first_dates_are_detected_per_file():
    out = parse("lotek-dayfirst.csv")
    assert [f["ts"] for f in out.fixes] == [datetime(2024, 3, 19, 12, tzinfo=UTC),
                                            datetime(2024, 4, 3, 12, 20, tzinfo=UTC)]


def test_a_file_mixing_day_first_and_month_first_is_rejected():
    text = f"{HEADER}\n1,19/3/2024 12:00,,10,10,0,3D Fix,1\n1,3/19/2024 12:00,,10,10,0,3D Fix,1\n"
    with pytest.raises(ValueError, match="day-first and month-first"):
        lotek.parse(text)


@pytest.mark.parametrize("value, expected", [
    ("2024-09-14 13:00:12", datetime(2024, 9, 14, 13, 0, 12, tzinfo=UTC)),
    ("2024-09-14T13:00:12Z", datetime(2024, 9, 14, 13, 0, 12, tzinfo=UTC)),
    ("45549.5", datetime(2024, 9, 14, 12, tzinfo=UTC)),  # an Excel serial, as Excel re-saves them
    ("12/20/2016 2:00", datetime(2016, 12, 20, 2, tzinfo=UTC)),
])
def test_other_date_shapes(value, expected):
    out = lotek.parse(f"{HEADER}\n1,{value},,10,10,0,3D Fix,1\n")
    assert out.fixes[0]["ts"] == expected


def test_bad_dates_are_counted_not_fatal():
    out = lotek.parse(f"{HEADER}\n1,yesterday,,10,10,0,3D Fix,1\n1,2024-09-14 13:00,,10,10,0,3D Fix,1\n")
    assert out.skipped == {"bad date": 1} and len(out.fixes) == 1


def test_older_gmt_lmt_layout():
    out = parse("lotek-gmt-lmt.csv")
    assert out.rows == 3 and out.skipped == {"no fix": 1}  # Nav = NoFix
    first, second = out.fixes
    # the first Latitude/Longitude pair is the fix; the file repeats the names further right
    assert (first["tag"], first["lat"], first["lon"]) == ("7001", 44.1, -109.5)
    assert first["ts"] == datetime(2015, 12, 9, 17, 30, 38, tzinfo=UTC)  # DD.MM.YYYY, GMT columns
    assert first["fix_type"] == "3D" and first["extras"]["validated"] == "Yes" and first["extras"]["satellites"] == 6
    assert second["ts"] == datetime(2015, 12, 13, 6, 0, 2, tzinfo=UTC)


def test_collar_download_takes_the_tag_from_the_preamble():
    out = parse("lotek-lifecycle.csv")
    assert [f["tag"] for f in out.fixes] == ["100777", "100777"]
    assert out.fixes[0]["ts"] == datetime(2017, 12, 19, 8, 1, tzinfo=UTC) and out.fixes[0]["extras"]["satellites"] == 6


def test_a_file_without_any_device_id_is_rejected():
    with pytest.raises(ValueError, match="Device ID"):
        lotek.parse("Date & Time [GMT],Latitude,Longitude\n2024-09-14 13:00,10,10\n")


AMBIGUOUS = f"{HEADER}\n1,3/4/2024 12:00,,10,10,0,3D Fix,1\n1,5/6/2024 12:00,,10,10,0,3D Fix,1\n"


def test_ambiguous_dates_fail_instead_of_guessing():
    with pytest.raises(ValueError, match="day or the month.*--date-order"):
        lotek.parse(AMBIGUOUS)


@pytest.mark.parametrize("order, first", [("dmy", datetime(2024, 4, 3, 12, tzinfo=UTC)),
                                          ("mdy", datetime(2024, 3, 4, 12, tzinfo=UTC))])
def test_the_date_order_can_be_given(order, first):
    assert lotek.parse(AMBIGUOUS, date_order=order).fixes[0]["ts"] == first


def test_a_given_date_order_that_the_file_contradicts_is_an_error():
    with pytest.raises(ValueError, match="day-first"):
        lotek.parse(f"{HEADER}\n1,19/3/2024 12:00,,10,10,0,3D Fix,1\n", date_order="mdy")


@pytest.mark.parametrize("value, expected", [
    ("45549.5000115", datetime(2024, 9, 14, 12, 0, 1, tzinfo=UTC)),  # 43200.99 s: rounded, not cut to 12:00:00
    ("9/14/2024 1:00:12 PM", datetime(2024, 9, 14, 13, 0, 12, tzinfo=UTC)),
    ("9/14/2024 12:30:00 AM", datetime(2024, 9, 14, 0, 30, tzinfo=UTC)),
    ("9/14/2024 12:05 pm", datetime(2024, 9, 14, 12, 5, tzinfo=UTC)),
    ("9/14/24 13:00", datetime(2024, 9, 14, 13, tzinfo=UTC)),
    ("12/31/69 23:00", datetime(2069, 12, 31, 23, tzinfo=UTC)),  # 2-digit years: 00-69 are 20xx
    ("12/31/70 23:00", datetime(1970, 12, 31, 23, tzinfo=UTC)),
])
def test_excel_rounding_am_pm_and_two_digit_years(value, expected):
    assert lotek.parse(f"{HEADER}\n1,{value},,10,10,0,3D Fix,1\n").fixes[0]["ts"] == expected


def test_an_am_pm_hour_above_12_is_a_bad_date():
    assert lotek.parse(f"{HEADER}\n1,12/14/2024 13:00 PM,,10,10,0,3D Fix,1\n").skipped == {"bad date": 1}
