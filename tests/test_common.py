from datetime import datetime, timezone

import pytest

from animalcentral.config import bbox_wkt, in_bbox
from animalcentral.mappers.common import Mapped, contact, envelope_wkt, parse_ts, point_wkt, to_float

UTC = timezone.utc


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("2011-06-18T03:37:50Z", datetime(2011, 6, 18, 3, 37, 50, tzinfo=UTC)),
        ("2008-08-14 18:00:00.000", datetime(2008, 8, 14, 18, 0, 0, tzinfo=UTC)),
        ("2020-10-02 22:07:21", datetime(2020, 10, 2, 22, 7, 21, tzinfo=UTC)),
        ("2020-10-02T18:07:21-04:00", datetime(2020, 10, 2, 22, 7, 21, tzinfo=UTC)),
    ],
)
def test_parse_ts_normalises_to_utc(raw, expected):
    assert parse_ts(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "NaN", "nan"])
def test_parse_ts_blank_is_none(raw):
    assert parse_ts(raw) is None


def test_parse_ts_rejects_time_ranges():
    with pytest.raises(ValueError):
        parse_ts("2020-10-02/2020-10-03")


def test_to_float():
    assert to_float("1029") == 1029.0
    assert to_float(12) == 12.0
    assert to_float("NaN") is None
    assert to_float("") is None
    assert to_float(None) is None


def test_point_wkt_validates_ranges():
    assert point_wkt(-76.5, 38.9) == "POINT(-76.5 38.9)"
    assert point_wkt("-76.5", "38.9") == "POINT(-76.5 38.9)"
    with pytest.raises(ValueError):
        point_wkt(-200, 10)
    with pytest.raises(ValueError):
        point_wkt(None, 10)


def test_envelope_wkt():
    assert envelope_wkt(-70, 40, -60, 45) == "POLYGON((-70.0 40.0,-60.0 40.0,-60.0 45.0,-70.0 45.0,-70.0 40.0))"
    assert envelope_wkt(-70, 40, -70, 40) == "POINT(-70.0 40.0)"
    assert envelope_wkt(None, 40, -60, 45) is None


def test_contact():
    assert contact("Peter Boveng", "peter@noaa.gov") == "Peter Boveng <peter@noaa.gov>"
    assert contact("", "a@b.org") == "a@b.org"
    assert contact(None, None) is None


def test_mapped_extend():
    a = Mapped(study=[{"uid": "s1"}])
    a.extend(Mapped(event=[{"uid": "e1"}]))
    assert a.study == [{"uid": "s1"}] and a.event == [{"uid": "e1"}]


def test_pilot_bbox_helpers():
    assert in_bbox(-76.4, 34.6)
    assert not in_bbox(-163.0, 66.6)
    assert bbox_wkt((-1, -2, 3, 4)) == "POLYGON((-1 -2,3 -2,3 4,-1 4,-1 -2))"
