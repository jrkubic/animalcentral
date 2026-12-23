"""Environmental data (issue #22) without a database: reading FIRMS and HMS answers, and where and when to ask."""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from animalcentral import environment as env_data
from animalcentral.environment import firms, hms, temperature

FIXTURES = Path(__file__).parent / "fixtures" / "environment"
UTC = timezone.utc


def read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_viirs_rows_are_read_and_a_bad_row_is_counted():
    found, bad = firms.parse(read("firms-viirs-noaa21.csv"), "VIIRS_NOAA21_NRT")
    assert bad == 1 and len(found) == 4  # the last row has no latitude
    first = found[0]
    assert (first.ts, first.lon, first.lat) == (datetime(2026, 12, 22, 9, 30, tzinfo=UTC), -114.25569, 40.82339)
    assert (first.satellite, first.source, first.confidence, first.frp, first.daynight, first.version) == (
        "VIIRS NOAA-21", "VIIRS_NOAA21_NRT", "nominal", 0.92, "N", "2.0NRT")
    assert [d.confidence for d in found] == ["nominal", "nominal", "high", "low"]
    assert len({d.uid for d in found}) == 4


def test_modis_percentages_become_confidence_classes_and_name_the_platform():
    found, bad = firms.parse(read("firms-modis.csv"), "MODIS_SP")
    assert bad == 0 and [d.confidence for d in found] == ["low", "nominal", "high"]  # 0, 52, 100
    assert {d.satellite for d in found} == {"MODIS Aqua"} and found[0].source == "MODIS_SP"


def test_an_nrt_and_an_sp_copy_of_one_detection_share_a_uid():
    text = read("firms-viirs-noaa21.csv")
    nrt, _ = firms.parse(text, "VIIRS_NOAA21_NRT")
    sp, _ = firms.parse(text.replace("2.0NRT", "2"), "VIIRS_NOAA21_SP")
    assert [d.uid for d in nrt] == [d.uid for d in sp]


@pytest.mark.parametrize("value, modis, expected", [
    ("n", False, "nominal"), ("h", False, "high"), ("l", False, "low"), ("High", False, "high"), ("x", False, None),
    ("29", True, "low"), ("30", True, "nominal"), ("79.9", True, "nominal"), ("80", True, "high"), ("", True, None),
])
def test_confidence(value, modis, expected):
    assert firms.confidence(value, modis) == expected


def test_a_short_time_is_padded():
    text = "latitude,longitude,acq_date,acq_time,confidence,frp\n35.0,-75.0,2026-08-14,705,n,1.5\n"
    (d,), _ = firms.parse(text, "VIIRS_NOAA20_NRT")
    assert d.ts == datetime(2026, 8, 14, 7, 5, tzinfo=UTC) and d.daynight is None


@pytest.mark.parametrize("text", ["Invalid MAP_KEY.", "", "<html>busy</html>"])
def test_anything_but_firms_csv_is_an_error(text):
    with pytest.raises(firms.FirmsError, match="VIIRS_NOAA20_NRT: not FIRMS CSV"):
        firms.parse(text, "VIIRS_NOAA20_NRT")


def test_sources_follow_what_firms_holds():
    held = {"VIIRS_NOAA20_NRT": (date(2026, 10, 1), date(2026, 12, 23)),
            "VIIRS_NOAA20_SP": (date(2018, 4, 1), date(2026, 9, 30))}
    assert firms.source_for("VIIRS_NOAA20", date(2026, 12, 1), held) == "VIIRS_NOAA20_NRT"
    assert firms.source_for("VIIRS_NOAA20", date(2024, 8, 1), held) == "VIIRS_NOAA20_SP"
    assert firms.source_for("VIIRS_NOAA20", date(2010, 8, 1), held) == "VIIRS_NOAA20_NRT"  # held nowhere: empty
    assert firms.source_for("VIIRS_NOAA20", date(2024, 8, 1), None) == "VIIRS_NOAA20_NRT"


def test_requests_cover_the_days_five_at_most_and_one_source_each():
    held = {"MODIS_NRT": (date(2026, 10, 3), date(2026, 12, 23)), "MODIS_SP": (date(2000, 11, 1), date(2026, 10, 2))}
    wanted = env_data.days(date(2026, 9, 28), date(2026, 10, 9))
    assert env_data._runs(wanted, "MODIS", held) == [
        ("MODIS_SP", date(2026, 9, 28), 5), ("MODIS_NRT", date(2026, 10, 3), 5), ("MODIS_NRT", date(2026, 10, 8), 2)]


def test_live_pulls_ask_for_today_and_back_to_a_day_before_the_last():
    today = date(2026, 12, 23)
    assert env_data.live_days(None, today) == [date(2026, 12, 22), today]
    assert env_data.live_days("2026-12-23", today) == [date(2026, 12, 22), today]
    assert env_data.live_days("2026-12-20", today) == env_data.days(date(2026, 12, 19), today)
    assert env_data.live_days("2026-01-01", today)[0] == date(2026, 12, 13)  # at most CATCH_UP days back
    assert env_data.live_days("rubbish", today) == [date(2026, 12, 22), today]


def test_boxes_are_widened_and_merged():
    box = env_data.pad((-92.0, 48.0, -91.0, 48.5), 50)
    assert box[1] == pytest.approx(48.0 - 50 / 111.32) and box[3] == pytest.approx(48.5 + 50 / 111.32)
    assert box[0] < -92.0 - 50 / 111.32  # a degree of longitude is shorter than one of latitude up there
    near, far = (-92, 48, -91, 49), (-60, 10, -59, 11)
    assert env_data.merge([near, (-91.5, 48.5, -90, 50), far]) == [(-92, 48, -90, 50), far]
    # a chain: a overlaps b, b overlaps c, a does not overlap c
    assert env_data.merge([(0, 0, 2, 2), (4, 0, 6, 2), (1, 0, 5, 2)]) == [(0, 0, 6, 2)]


def test_boxes_stay_inside_the_world():
    w, s, e, n = env_data.pad((179.5, 89.5, 179.9, 89.9), 50)
    assert (e, n) == (180.0, 90.0) and -180.0 <= w < 179.5 and s < 89.5


def test_smoke_plumes_are_read_with_their_times_densities_and_satellites():
    plumes, bad = hms.parse(read("hms-smoke-20250815.kml").encode(), date(2025, 8, 15))
    assert bad == 1  # the Placemark with a Point and no Polygon
    light, medium, heavy, crafted = plumes
    assert [p.density for p in plumes] == ["light", "medium", "heavy", "medium"]  # the last from its style
    assert (light.start, light.end, light.satellite) == (
        datetime(2025, 8, 15, 12, 0, tzinfo=UTC), datetime(2025, 8, 15, 14, 20, tzinfo=UTC), "GOES-WEST")
    assert light.wkt.startswith("POLYGON((-") and light.wkt.endswith(")")
    # no times in the description: the whole day
    assert (crafted.start, crafted.end) == (datetime(2025, 8, 15, tzinfo=UTC), datetime(2025, 8, 16, tzinfo=UTC))
    assert crafted.satellite == "GOES-EAST" and [p.n for p in plumes] == [1, 2, 3, 4]


def test_an_unclosed_ring_is_closed_and_a_short_one_is_dropped():
    assert hms._ring("-76,34,0 -74,34,0 -74,36,0") == [(-76, 34), (-74, 34), (-74, 36), (-76, 34)]
    assert hms._ring("-76,34,0 -74,34,0") is None and hms._ring("-76,34 x,y -74,36 -76,34") is None


def test_hms_times_are_day_of_year_utc():
    assert hms._when("2025227 1200UTC", date(2025, 8, 15)) == datetime(2025, 8, 15, 12, tzinfo=UTC)
    assert hms._when("2026001 0005UTC", date(2026, 1, 1)) == datetime(2026, 1, 1, 0, 5, tzinfo=UTC)
    assert hms._when("noon", date(2025, 8, 15)) is None and hms._when(None, date(2025, 8, 15)) is None


def test_fixes_are_looked_up_by_cell_and_by_runs_of_days():
    t = datetime(2024, 7, 1, 6, tzinfo=UTC)
    fixes = [temperature.Needed("a", t, -91.81, 47.94), temperature.Needed("b", t + timedelta(days=1), -91.79, 47.86),
             temperature.Needed("c", t + timedelta(days=20), -91.8, 47.9),  # same cell, three weeks on: its own range
             temperature.Needed("d", t, -92.04, 48.12)]
    assert temperature.cell(-91.81, 47.94) == (-91.8, 47.9) and temperature.cell(-91.79, 47.86) == (-91.8, 47.9)
    assert temperature.plan(fixes) == [
        (date(2024, 7, 1), date(2024, 7, 1), [(-92.0, 48.1)]),
        (date(2024, 7, 1), date(2024, 7, 2), [(-91.8, 47.9)]),
        (date(2024, 7, 21), date(2024, 7, 21), [(-91.8, 47.9)])]
    many = [temperature.Needed(str(i), t, -100 + i, 40.0) for i in range(temperature.PLACES + 3)]
    assert [len(cells) for *_, cells in temperature.plan(many)] == [temperature.PLACES, 3]


def test_a_fix_gets_the_temperature_between_the_hours_either_side():
    t0 = datetime(2024, 7, 1, tzinfo=UTC)
    series = ([t0, t0 + timedelta(hours=1), t0 + timedelta(hours=2)], [10.0, 12.0, None])
    assert temperature.at(series, t0) == 10.0
    assert temperature.at(series, t0 + timedelta(minutes=45)) == pytest.approx(11.5)
    assert temperature.at(series, t0 + timedelta(minutes=90)) is None  # next to a missing hour
    assert temperature.at(series, t0 - timedelta(minutes=1)) is None
    assert temperature.at(series, t0 + timedelta(hours=3)) is None


def test_open_meteo_answers_for_one_place_and_for_several(httpx_mock):
    from animalcentral.http import Http
    http = Http(sleep=lambda s: None, retries=0)
    httpx_mock.add_response(text=read("open-meteo-2places.json"))
    found = temperature.fetch(http, [(-91.8, 47.9), (-92.0, 48.1)], date(2024, 7, 1), date(2024, 7, 1))
    request = httpx_mock.get_request()
    assert request.url.params["latitude"] == "47.9,48.1" and request.url.params["longitude"] == "-91.8,-92.0"
    assert request.url.params["hourly"] == "temperature_2m" and request.url.params["timezone"] == "GMT"
    times, temps = found[(-92.0, 48.1)]
    assert times[0] == datetime(2024, 7, 1, tzinfo=UTC) and len(times) == 24 and temps[:2] == [18.9, 16.8]
    httpx_mock.add_response(text=read("open-meteo-1place.json"))
    one = temperature.fetch(http, [(-91.8, 47.9)], date(2024, 7, 1), date(2024, 7, 1))
    assert one[(-91.8, 47.9)][1][:2] == [19.3, 18.1]


def test_open_meteo_errors_are_clear(httpx_mock):
    from animalcentral.http import Http
    http = Http(sleep=lambda s: None, retries=0)
    httpx_mock.add_response(status_code=400, json={"error": True, "reason": "Latitude must be in range of -90 to 90°."})
    with pytest.raises(temperature.TemperatureError, match="Open-Meteo refused 2024-07-01..2024-07-01 for 1 places: "
                                                           ".*Latitude must be in range"):
        temperature.fetch(http, [(0.0, 0.0)], date(2024, 7, 1), date(2024, 7, 1))
    httpx_mock.add_response(text=read("open-meteo-1place.json"))
    with pytest.raises(temperature.TemperatureError, match="answered 1 places for 2"):
        temperature.fetch(http, [(0.0, 0.0), (1.0, 1.0)], date(2024, 7, 1), date(2024, 7, 1))


def test_hms_urls_are_by_year_and_month():
    assert hms.url(date(2025, 8, 15)) == ("https://satepsanone.nesdis.noaa.gov/pub/FIRE/web/HMS/Smoke_Polygons/KML/"
                                          "2025/08/hms_smoke20250815.kml")
