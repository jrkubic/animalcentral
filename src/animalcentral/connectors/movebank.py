"""Movebank REST (direct-read) connector. Needs a free movebank.org account.

Downloading a study's events may first return its license terms. They are accepted only when
--accept-licenses is given, and each acceptance is stored in ops.accepted_license.
"""
from __future__ import annotations

import csv
import hashlib
import io
import logging
from itertools import islice
from typing import Callable, Iterable, Iterator

from animalcentral.config import MOVEBANK_API, PILOT_BBOX, in_bbox
from animalcentral.http import Http, HttpError
from animalcentral.mappers.common import to_float
from animalcentral.ops import Skips, get_cursor, set_cursor
from animalcentral.raw import put_records

log = logging.getLogger(__name__)
SOURCE = "movebank"
CHUNK = 10_000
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


class MovebankUnexpectedResponse(RuntimeError):
    """Movebank answered with something that is neither event data, an empty body nor license terms."""


def parse_csv(text: str) -> Iterator[dict[str, str]]:
    """Lazily parse CSV text, so a large study is never held as a list of dicts."""
    yield from csv.DictReader(io.StringIO(text))


def _has_column(text: str, column: str) -> bool:
    end = text.find("\n")
    first = (text if end < 0 else text[:end]).lstrip("\ufeff")
    return column in [c.strip().strip('"') for c in first.split(",")]


def fetch_studies(http: Http) -> list[dict[str, str]]:
    text = http.get(MOVEBANK_API, params={"entity_type": "study", "attributes": ",".join(STUDY_ATTRS)}).text
    return list(parse_csv(text))


def _classify(text: str) -> str:
    """'data', 'blank', 'license' or 'other'. Movebank answers every download, even CC_0, with a license page first."""
    if _has_column(text, "event_id"):
        return "data"
    if not text.strip():
        return "blank"
    if "license terms" in text.lower():
        return "license"
    return "other"


def _unexpected(study_id: str, text: str, what: str) -> MovebankUnexpectedResponse:
    snippet = " ".join(text[:400].split())[:200]
    return MovebankUnexpectedResponse(f"Movebank study {study_id}: {what}: {snippet!r}")


def fetch_events(http: Http, study_id: str, *, accept_license: bool,
                 on_accept: Callable[[str, str], None]) -> Iterator[dict[str, str]]:
    """Return the study's event rows lazily. The HTTP work and the response checks happen before this returns."""
    params = {"entity_type": "event", "study_id": study_id, "attributes": ",".join(EVENT_ATTRS)}
    resp = http.get(MOVEBANK_API, params=params)
    text, kind = resp.text, _classify(resp.text)
    if kind == "license":
        if not accept_license:
            raise LicenseNotAccepted(study_id)
        md5 = hashlib.md5(resp.content).hexdigest()  # over the bytes Movebank sent, not decoded text
        terms = text
        resp = http.get(MOVEBANK_API, params={**params, "license-md5": md5})
        text, kind = resp.text, _classify(resp.text)
        if kind == "license":
            raise _unexpected(study_id, text, "license page again after accepting")
        if kind == "other":
            raise _unexpected(study_id, text, "unexpected response after accepting the license")
        on_accept(md5, terms)  # only now is the acceptance known to have worked
    elif kind == "other":
        raise _unexpected(study_id, text, "unexpected response")
    if kind == "blank":
        return iter(())
    return parse_csv(text)


def clip_rows(rows: Iterable[dict], bbox) -> Iterator[dict]:
    for r in rows:
        lon, lat = to_float(r.get("location_long")), to_float(r.get("location_lat"))
        if lon is not None and lat is not None and in_bbox(lon, lat, bbox):
            yield r


def selected_for_events(s: dict, bbox, max_locations: int) -> bool:
    if str(s.get("i_have_download_access")).lower() != "true" or str(s.get("is_test")).lower() == "true":
        return False
    lon, lat = to_float(s.get("main_location_long")), to_float(s.get("main_location_lat"))
    if lon is None or lat is None or not in_bbox(lon, lat, bbox):
        return False
    n = to_float(s.get("number_of_deployed_locations"))
    return n is None or n <= max_locations


def ingest_catalog(conn, http: Http, run_id: int, *, skips: Skips | None = None) -> int:
    studies = fetch_studies(http)
    put_records(conn, SOURCE, "study", [(s["id"], s) for s in studies], run_id)
    conn.commit()
    return len(studies)


def ingest_events(conn, http: Http, run_id: int, *, bbox=PILOT_BBOX, limit: int | None = None,
                  accept_licenses: bool = False, max_locations: int = 250_000,
                  skips: Skips | None = None) -> int:
    """Fetch events for studies selected from the catalog.

    Studies are selected by their main location only: a study whose main location is outside the box
    is never fetched, even if some of its fixes fall inside.
    """
    studies = [r["payload"] for r in conn.execute(
        "select payload from raw.record where source = %s and kind = 'study' order by source_key", (SOURCE,))]
    skips = Skips() if skips is None else skips
    total, needs_license = 0, []
    too_big = [(s["id"], s.get("number_of_deployed_locations")) for s in studies
               if selected_for_events(s, bbox, float("inf")) and not selected_for_events(s, bbox, max_locations)]
    for s in (s for s in studies if selected_for_events(s, bbox, max_locations)):
        sid, marker = s["id"], s.get("timestamp_last_deployed_location") or ""
        if marker and get_cursor(conn, SOURCE, f"events:{sid}") == marker:
            continue  # unchanged since the last complete fetch (an empty marker never counts)

        def remember(md5: str, terms: str, sid: str = sid) -> None:
            conn.execute(
                "insert into ops.accepted_license (source, study_id, md5, terms) values (%s, %s, %s, %s) "
                "on conflict (source, study_id) do update set md5 = excluded.md5, terms = excluded.terms, "
                "accepted_at = now()", (SOURCE, sid, md5, terms))
            conn.commit()  # Movebank has recorded the acceptance; a later rollback must not forget it

        try:
            rows = fetch_events(http, sid, accept_license=accept_licenses, on_accept=remember)
        except LicenseNotAccepted:
            needs_license.append(sid)
            skips.add("license", sid)
            continue
        except (HttpError, MovebankUnexpectedResponse) as exc:
            log.warning("movebank study %s: skipped, %s", sid, exc)
            skips.add("unexpected_response" if isinstance(exc, MovebankUnexpectedResponse) else "http_error",
                      f"{sid}: {exc}")
            continue
        clipped = clip_rows(rows, bbox)
        kept = clipped if limit is None else islice(clipped, max(0, limit - total))
        ctx = {"study_id": sid, "license": s.get("license_type") or ""}
        while chunk := list(islice(kept, CHUNK)):  # never hold a whole study's rows at once
            total += put_records(conn, SOURCE, "event", [(r["event_id"], {**r, **ctx}) for r in chunk], run_id)
        truncated = limit is not None and next(clipped, None) is not None  # rows left over: the limit cut the fetch
        if marker and not truncated:  # only a complete fetch advances the cursor
            set_cursor(conn, SOURCE, f"events:{sid}", marker)
        conn.commit()
        if limit is not None and total >= limit:
            break
    if needs_license:
        log.warning("%d Movebank studies need their license accepted (rerun with --accept-licenses): %s",
                    len(needs_license), ", ".join(needs_license[:20]))
    for i, n in too_big:
        skips.add("size", f"{i} ({n})")
    if too_big:
        log.warning("%d Movebank studies skipped for size (over %d locations each): %s", len(too_big), max_locations,
                    ", ".join(f"{i} ({n})" for i, n in too_big[:20]))
    return total
