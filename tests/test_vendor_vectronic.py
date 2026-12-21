from datetime import datetime, timezone
from pathlib import Path

import pytest

from animalcentral.vendors import detect, vectronic
from animalcentral.vendors import parse as parse_vendor

FIXTURES = Path(__file__).parent / "fixtures" / "vendors"
UTC = timezone.utc
REDUCED = ("No,CollarID,AnimalID,UTC_Date,UTC_Time,LMT_Date,LMT_Time,Origin,SCTS_Date,SCTS_Time,Latitude,Longitude,"
           "Height,DOP,FixType,3D_Error [m],Sats,Mort. Status,Activity,Main [V],Beacon [V],Temp [C]")


def text(name):
    return (FIXTURES / name).read_bytes().decode("utf-8-sig")


def test_the_full_gps_plus_x_layout():
    out = vectronic.parse(text("vectronic-gpsplusx.csv"))
    assert out.rows == 4 and out.skipped == {"no fix": 1}
    first, second, flat = out.fixes
    assert first == {"tag": "47123", "ts": datetime(2024, 3, 14, 18, 0, 12, tzinfo=UTC), "lon": -92.8765432,
                     "lat": 48.5123456, "sensor": "gps", "lc": None, "error_m": None, "fix_type": "val. GPS-3D",
                     "extras": {"animal_id": "W-01", "origin": "Iridium", "dop": 1.6, "altitude_m": 352.0,
                                "satellites": 6, "error_3d_m": 6.2, "mortality": "normal", "activity": 0.0,
                                "main_v": 3.61, "backup_v": 3.58, "temp_c": -4.5}}
    assert (second["fix_type"], second["extras"]["satellites"]) == ("GPS-3D", 4)
    # a 2D fix is a position all the same; the mortality status travels with it
    assert flat["fix_type"] == "GPS-2D" and flat["ts"] == datetime(2024, 3, 15, 6, 0, 5, tzinfo=UTC)
    assert flat["extras"]["mortality"] == "Mortality within radius" and "altitude_m" not in flat["extras"]


def test_the_reduced_layout():
    out = vectronic.parse(text("vectronic-reduced.csv"))
    assert [f["ts"] for f in out.fixes] == [datetime(2023, 11, 2, 6, 1, 2, tzinfo=UTC),
                                            datetime(2023, 11, 2, 12, 1, 15, tzinfo=UTC),
                                            datetime(2023, 11, 13, 6, 1, 9, tzinfo=UTC)]
    extras = out.fixes[0]["extras"]
    # N/A is no animal id, and 0 satellites is the export's "not given" for satellite-relayed fixes
    assert "animal_id" not in extras and "satellites" not in extras and "error_3d_m" not in extras
    assert (extras["origin"], extras["main_v"], extras["temp_c"]) == ("G", 3.66, 2.0)


def test_a_semicolon_file_with_decimal_commas_and_dotted_dates():
    header = REDUCED.replace(",", ";")
    row = "0;47123;W-01;14.03.2024;18:00:12;14.03.2024;19:00:12;I;14.03.2024;18:04:51;48,5123456;-92,8765432;352;1,6;" \
          "val. GPS-3D;6,2;6;normal;0;3,61;3,58;-4,5"
    (fix,) = vectronic.parse(f"{header}\n{row}\n").fixes
    assert (fix["ts"], fix["lat"], fix["lon"]) == (datetime(2024, 3, 14, 18, 0, 12, tzinfo=UTC), 48.5123456,
                                                   -92.8765432)
    assert (fix["extras"]["dop"], fix["extras"]["main_v"], fix["extras"]["temp_c"]) == (1.6, 3.61, -4.5)


def row(date, fix_type="val. GPS-3D", lat="47.9", lon="-91.6"):
    return f"0,51007,N/A,{date},6:01:02,,,G,,,{lat},{lon},431,1.8,{fix_type},0,0,1,0,3.66,0,2"


def test_ambiguous_dates_need_a_date_order():
    ambiguous = f"{REDUCED}\n{row('11/2/2023')}\n"
    with pytest.raises(ValueError, match="--date-order"):
        vectronic.parse(ambiguous)
    assert vectronic.parse(ambiguous, date_order="dmy").fixes[0]["ts"] == datetime(2023, 2, 11, 6, 1, 2, tzinfo=UTC)
    assert parse_vendor("vectronic", ambiguous, "mdy").fixes[0]["ts"] == datetime(2023, 11, 2, 6, 1, 2, tzinfo=UTC)


@pytest.mark.parametrize("fix_type", ["No Fix", "GPS-1 Sat", "GPS-2 Sat"])
def test_fixes_without_a_position_are_dropped(fix_type):
    out = vectronic.parse(f"{REDUCED}\n{row('11/13/2023', fix_type)}\n")
    assert out.fixes == [] and out.skipped == {"no fix": 1}


def test_rows_without_a_position_or_a_date_are_counted_not_fatal():
    out = vectronic.parse(f"{REDUCED}\n{row('11/13/2023', lat='', lon='')}\n{row('yesterday')}\n{row('11/13/2023')}\n")
    assert out.skipped == {"no position": 1, "bad date": 1} and len(out.fixes) == 1


def test_a_file_without_its_header_is_rejected():
    with pytest.raises(ValueError, match="export it with the header"):
        vectronic.parse(f"{row('11/13/2023')}\n")


@pytest.mark.parametrize("name", ["vectronic-gpsplusx.csv", "vectronic-reduced.csv"])
def test_exports_are_detected(name):
    assert detect(name, text(name)) == "vectronic"


def test_a_semicolon_export_and_a_mangled_degree_sign_are_detected():
    header = REDUCED.replace("Latitude,Longitude", "Latitude [Â°],Longitude [Â°]").replace(",", ";")
    assert detect("GPS_Collar47123_20240315.csv", f"{header}\n") == "vectronic"
