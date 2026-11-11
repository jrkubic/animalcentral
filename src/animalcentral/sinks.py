"""Where canonical events go. v1 has the CSV export; phase 2 adds a ThingsBoard sink
(one device per deployment, events posted as telemetry) that implements the same protocol."""
from __future__ import annotations

import csv
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Protocol, TextIO

# (exported column name, key in the event row). Movebank attribute names where one exists.
EXPORT_COLUMNS = [
    ("event-id", "uid"), ("timestamp", "ts"), ("location-long", "lon"), ("location-lat", "lat"),
    ("sensor-type", "sensor_type"), ("individual-taxon-canonical-name", "scientific_name"),
    ("individual-local-identifier", "individual_id"), ("tag-local-identifier", "tag_id"),
    ("study-name", "study_title"), ("animalcentral:source", "source"),
    ("animalcentral:source-record-id", "source_record_id"), ("animalcentral:location-quality", "loc_quality"),
    ("animalcentral:location-error-m", "loc_error_m"), ("animalcentral:qc-flags", "qc_flags"),
    ("animalcentral:duplicate-of", "dup_of"), ("license", "license"), ("citation", "citation"),
]


class Sink(Protocol):
    def write(self, events: Iterable[Mapping[str, Any]]) -> int: ...

    def close(self) -> None: ...


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]  # Movebank style, UTC
    if isinstance(value, (list, tuple)):
        return "|".join(str(v) for v in value)
    return str(value)


class CsvSink:
    """Writes the header on construction, then rows on each write(). May be written to repeatedly."""

    def __init__(self, stream: TextIO):
        self._writer = csv.writer(stream, lineterminator=chr(10))
        self._writer.writerow([name for name, _ in EXPORT_COLUMNS])

    def write(self, events: Iterable[Mapping[str, Any]]) -> int:
        n = 0
        for e in events:
            self._writer.writerow([_cell(e.get(key)) for _, key in EXPORT_COLUMNS])
            n += 1
        return n

    def close(self) -> None:
        """Nothing to release: the caller owns the stream."""

    def __enter__(self) -> "CsvSink":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
