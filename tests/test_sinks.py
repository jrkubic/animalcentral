import csv
import io
from datetime import datetime, timezone

from animalcentral.sinks import EXPORT_COLUMNS, CsvSink

ROW = {"uid": "atn:k", "ts": datetime(2020, 6, 1, 12, 0, 5, 250000, tzinfo=timezone.utc), "lon": -75.0,
       "lat": 35.0, "sensor_type": "argos", "scientific_name": "Caretta caretta", "individual_id": "a1",
       "tag_id": "t1", "study_title": "S", "source": "atn", "source_record_id": "k", "loc_quality": "2",
       "loc_error_m": None, "qc_flags": ["speed", "duplicate"], "dup_of": "x", "license": "CC-BY",
       "citation": "Cite"}


def test_csv_sink_writes_movebank_style_header_and_rows():
    buf = io.StringIO()
    assert CsvSink(buf).write([ROW]) == 1
    rows = list(csv.reader(io.StringIO(buf.getvalue())))
    assert rows[0] == [name for name, _ in EXPORT_COLUMNS]
    record = dict(zip(rows[0], rows[1]))
    assert record["timestamp"] == "2020-06-01 12:00:05.250"
    assert record["animalcentral:qc-flags"] == "speed|duplicate"
    assert record["license"] == "CC-BY" and record["animalcentral:location-error-m"] == ""


def test_csv_sink_writes_header_even_when_empty():
    buf = io.StringIO()
    assert CsvSink(buf).write([]) == 0
    assert buf.getvalue().startswith("event-id,timestamp")


def test_csv_sink_converts_timestamps_to_utc():
    from datetime import timedelta
    row = {**ROW, "ts": datetime(2020, 6, 1, 8, 0, tzinfo=timezone(timedelta(hours=-4)))}
    buf = io.StringIO()
    CsvSink(buf).write([row])
    assert list(csv.DictReader(io.StringIO(buf.getvalue())))[0]["timestamp"] == "2020-06-01 12:00:00.000"


def test_csv_sink_header_written_once_across_writes():
    buf = io.StringIO()
    sink = CsvSink(buf)
    sink.write([ROW])
    sink.write([ROW, ROW])
    sink.close()
    lines = buf.getvalue().splitlines()
    assert len(lines) == 4 and sum(line.startswith("event-id,") for line in lines) == 1


def test_csv_sink_is_a_context_manager_and_leaves_stream_open():
    buf = io.StringIO()
    with CsvSink(buf) as sink:
        sink.write([ROW])
    assert not buf.closed and buf.getvalue().count(chr(10)) == 2
