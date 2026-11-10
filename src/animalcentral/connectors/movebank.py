"""Movebank REST (direct-read) connector. Needs a free movebank.org account.

Downloading a study's events may first return its license terms. They are accepted only when
--accept-licenses is given, and each acceptance is stored in ops.accepted_license.
"""
from __future__ import annotations

import csv
import hashlib
import io
import logging
from typing import Callable

from animalcentral.config import MOVEBANK_API, PILOT_BBOX, in_bbox
from animalcentral.http import Http, HttpError
from animalcentral.mappers.common import to_float
from animalcentral.ops import get_cursor, set_cursor
from animalcentral.raw import put_records

log = logging.getLogger(__name__)
SOURCE = "movebank"
STUDY_ATTRS = [
    "id", "name", "license_type", "main_location_lat", "main_location_long", "taxon_ids",
    "timestamp_first_deployed_location", "timestamp_last_deployed_location", "principal_investigator_name",
    "contact_person_name", "citation", "i_have_download_access", "i_can_see_data", "is_test",
    "number_of_deployed_locations",
]
EVENT_ATTRS = [
    "event_id", "timestamp", "location_long", "location_lat", "individual_local_identifier",
    "tag_local_identifier", "individual_taxon_canonical_name", "sensor_type_id", "argos_lc",
]


class LicenseNotAccepted(RuntimeError):
    pass


def parse_csv(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text)))


def _has_column(text: str, column: str) -> bool:
    first = text.split("\n", 1)[0]
    return column in [c.strip().strip('"') for c in first.split(",")]


def fetch_studies(http: Http) -> list[dict[str, str]]:
    text = http.get(MOVEBANK_API, params={"entity_type": "study", "attributes": ",".join(STUDY_ATTRS)}).text
    return parse_csv(text)


def fetch_events(http: Http, study_id: str, *, accept_license: bool,
                 on_accept: Callable[[str, str], None]) -> list[dict[str, str]]:
    params = {"entity_type": "event", "study_id": study_id, "attributes": ",".join(EVENT_ATTRS)}
    text = http.get(MOVEBANK_API, params=params).text
    if not _has_column(text, "event_id"):  # Movebank returned license terms instead of data
        if not accept_license:
            raise LicenseNotAccepted(study_id)
        md5 = hashlib.md5(text.encode("utf-8")).hexdigest()
        on_accept(md5, text)
        text = http.get(MOVEBANK_API, params={**params, "license-md5": md5}).text
        if not _has_column(text, "event_id"):
            raise RuntimeError(f"Movebank study {study_id}: license accepted but no data returned")
    return parse_csv(text)


def clip_rows(rows: list[dict], bbox) -> list[dict]:
    out = []
    for r in rows:
        lon, lat = to_float(r.get("location_long")), to_float(r.get("location_lat"))
        if lon is not None and lat is not None and in_bbox(lon, lat, bbox):
            out.append(r)
    return out


def selected_for_events(s: dict, bbox, max_locations: int) -> bool:
    if str(s.get("i_have_download_access")).lower() != "true" or str(s.get("is_test")).lower() == "true":
        return False
    lon, lat = to_float(s.get("main_location_long")), to_float(s.get("main_location_lat"))
    if lon is None or lat is None or not in_bbox(lon, lat, bbox):
        return False
    n = to_float(s.get("number_of_deployed_locations"))
    return n is None or n <= max_locations


def ingest_catalog(conn, http: Http, run_id: int) -> int:
    studies = fetch_studies(http)
    put_records(conn, SOURCE, "study", [(s["id"], s) for s in studies], run_id)
    conn.commit()
    return len(studies)


def ingest_events(conn, http: Http, run_id: int, *, bbox=PILOT_BBOX, limit: int | None = None,
                  accept_licenses: bool = False, max_locations: int = 2_000_000) -> int:
    studies = [r["payload"] for r in conn.execute(
        "select payload from raw.record where source = %s and kind = 'study' order by source_key", (SOURCE,))]
    total, needs_license = 0, []
    for s in (s for s in studies if selected_for_events(s, bbox, max_locations)):
        sid, marker = s["id"], s.get("timestamp_last_deployed_location") or ""
        if marker and get_cursor(conn, SOURCE, f"events:{sid}") == marker:
            continue  # unchanged since the last complete fetch (an empty marker never counts)

        def remember(md5: str, terms: str, sid: str = sid) -> None:
            conn.execute(
                "insert into ops.accepted_license (source, study_id, md5, terms) values (%s, %s, %s, %s) "
                "on conflict (source, study_id) do update set md5 = excluded.md5, terms = excluded.terms, "
                "accepted_at = now()", (SOURCE, sid, md5, terms))

        try:
            rows = fetch_events(http, sid, accept_license=accept_licenses, on_accept=remember)
        except LicenseNotAccepted:
            needs_license.append(sid)
            continue
        except HttpError as exc:
            log.warning("movebank study %s: skipped, %s", sid, exc)
            continue
        fetched = clip_rows(rows, bbox)
        rows = fetched if limit is None else fetched[: max(0, limit - total)]
        ctx = {"study_id": sid, "license": s.get("license_type") or ""}
        total += put_records(conn, SOURCE, "event", [(r["event_id"], {**r, **ctx}) for r in rows], run_id)
        if marker and len(rows) == len(fetched):  # only a complete fetch advances the cursor
            set_cursor(conn, SOURCE, f"events:{sid}", marker)
        conn.commit()
        if limit is not None and total >= limit:
            break
    if needs_license:
        log.warning("%d Movebank studies need their license accepted (rerun with --accept-licenses): %s",
                    len(needs_license), ", ".join(needs_license[:20]))
    return total
