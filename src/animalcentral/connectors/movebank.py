"""Movebank REST (direct-read) connector. Needs a free movebank.org account.

Downloading a study's events may first return its license terms. They are accepted only when
--accept-licenses is given, and each acceptance is stored in ops.accepted_license.
"""
from __future__ import annotations

import calendar
import csv
import hashlib
import io
import logging
from datetime import date, timedelta
from itertools import islice
from typing import Callable, Iterable, Iterator, NamedTuple

from animalcentral.config import MOVEBANK_API, PILOT_BBOX, in_bbox
from animalcentral.http import Http, HttpError
from animalcentral.mappers.common import to_float
from animalcentral.ops import Skips, get_cursor, set_cursor
from animalcentral.raw import put_records

log = logging.getLogger(__name__)
SOURCE = "movebank"
CHUNK = 10_000
MAX_FAILED_MONTHS = 3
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


class Window(NamedTuple):
    """One calendar month of a study, in Movebank's yyyyMMddHHmmssSSS form (both ends inclusive)."""
    label: str  # "YYYY-MM"
    start: str
    end: str
    closed: bool  # ended well before the study's last fix, so it is not expected to gain fixes


EARLIEST = date(1978, 1, 1)  # Argos began in 1978; earlier first timestamps are tag defaults, not data
SETTLE = timedelta(days=30)  # tags upload in batches: a month counts as closed this long after the last fix


def _day(ts: str) -> date | None:
    try:
        return date(int(ts[:4]), int(ts[5:7]), int(ts[8:10]))
    except (TypeError, ValueError):
        return None


def month_windows(first: str, last: str, today: date | None = None) -> list[Window]:
    """Calendar months from the month of `first` to the month of `last` (catalog timestamps, 'YYYY-MM-DD ...').

    Months only cover the study's deployed fixes: events outside that range are not fetched. Junk dates are
    reined in: nothing before 1978, nothing after today. A month is closed once it ended SETTLE before the last
    fix (or today, if the last fix claims to be in the future), so late batch uploads are still picked up.
    """
    start, end = _day(first), _day(last)
    if start is None or end is None:
        return []
    today = today or date.today()
    start, end = max(start, EARLIEST), min(end, today)
    settled = end - SETTLE
    y, m, out = start.year, start.month, []
    while (y, m) <= (end.year, end.month):
        days = calendar.monthrange(y, m)[1]
        out.append(Window(f"{y:04d}-{m:02d}", f"{y:04d}{m:02d}01000000000", f"{y:04d}{m:02d}{days:02d}235959999",
                          date(y, m, days) < settled))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def fetch_events(http: Http, study_id: str, *, accept_license: bool, on_accept: Callable[[str, str], None],
                 window: Window | None = None, license_md5: str | None = None) -> Iterator[dict[str, str]]:
    """Return the study's event rows lazily. The HTTP work and the response checks happen before this returns.

    license_md5 is a license accepted earlier. If Movebank still answers with terms, they have changed and
    must be accepted again.
    """
    params = {"entity_type": "event", "study_id": study_id, "attributes": ",".join(EVENT_ATTRS)}
    if window is not None:
        params.update(timestamp_start=window.start, timestamp_end=window.end)
    resp = http.get(MOVEBANK_API, params={**params, "license-md5": license_md5} if license_md5 else params)
    text, kind = resp.text, _classify(resp.text)
    if kind == "license":
        if not accept_license:
            raise LicenseNotAccepted(study_id)
        md5 = hashlib.md5(resp.content).hexdigest()  # over the bytes Movebank sent, not decoded text
        # Recorded before sending: once the md5 reaches Movebank the acceptance may be on the account even if
        # the response is lost or odd, and every acceptance must be in ops.accepted_license.
        on_accept(md5, text)
        resp = http.get(MOVEBANK_API, params={**params, "license-md5": md5})
        text, kind = resp.text, _classify(resp.text)
        if kind == "license":
            raise _unexpected(study_id, text, "license page again after accepting")
        if kind == "other":
            raise _unexpected(study_id, text, "unexpected response after accepting the license")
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
                  accept_licenses: bool = False, max_locations: int = 10_000_000, window_over: int = 250_000,
                  skips: Skips | None = None) -> int:
    """Fetch events for studies selected from the catalog.

    Studies are selected by their main location only: a study whose main location is outside the box
    is never fetched, even if some of its fixes fall inside. Studies with more than `window_over`
    deployed locations are fetched one calendar month at a time (see month_windows); closed months are
    remembered, so a rerun only fetches recent and new ones. A study stops after MAX_FAILED_MONTHS failed
    months in a row, or at once on 401/403. Studies over `max_locations` are skipped.
    """
    studies = [r["payload"] for r in conn.execute(
        "select payload from raw.record where source = %s and kind = 'study' order by source_key", (SOURCE,))]
    accepted = {r["study_id"]: r["md5"] for r in conn.execute(
        "select study_id, md5 from ops.accepted_license where source = %s", (SOURCE,))}
    skips = Skips() if skips is None else skips
    total, needs_license = 0, []
    too_big = [(s["id"], s.get("number_of_deployed_locations")) for s in studies
               if selected_for_events(s, bbox, float("inf")) and not selected_for_events(s, bbox, max_locations)]
    for s in (s for s in studies if selected_for_events(s, bbox, max_locations)):
        sid, marker = s["id"], s.get("timestamp_last_deployed_location") or ""
        if marker and get_cursor(conn, SOURCE, f"events:{sid}") == marker:
            continue  # unchanged since the last complete fetch (an empty marker never counts)
        n = to_float(s.get("number_of_deployed_locations"))
        windows: list[Window | None] = [None]
        if n is not None and n > window_over:
            windows = month_windows(s.get("timestamp_first_deployed_location") or "", marker)
            if not windows:
                skips.add("size", f"{sid} ({s.get('number_of_deployed_locations')}, no dates to split by)")
                continue

        def remember(md5: str, terms: str, sid: str = sid) -> None:
            conn.execute(
                "insert into ops.accepted_license (source, study_id, md5, terms) values (%s, %s, %s, %s) "
                "on conflict (source, study_id) do update set md5 = excluded.md5, terms = excluded.terms, "
                "accepted_at = now()", (SOURCE, sid, md5, terms))
            conn.commit()  # Movebank has recorded the acceptance; a later rollback must not forget it
            accepted[sid] = md5

        # A last fix in the future is a tag default: never let it mark the study as fully fetched.
        complete = _day(marker) is None or _day(marker) <= date.today()
        failed_in_a_row = 0
        for i, w in enumerate(windows):
            done_key = f"events:{sid}:{w.label}" if w else None
            if done_key and get_cursor(conn, SOURCE, done_key) == "done":
                continue
            where = f"{sid} {w.label}" if w else sid
            try:
                rows = fetch_events(http, sid, accept_license=accept_licenses, on_accept=remember, window=w,
                                    license_md5=accepted.get(sid))
            except LicenseNotAccepted:
                needs_license.append(sid)
                skips.add("license", sid)
                complete = False
                break
            except (HttpError, MovebankUnexpectedResponse) as exc:
                log.warning("movebank study %s: skipped, %s", where, exc)
                skips.add("unexpected_response" if isinstance(exc, MovebankUnexpectedResponse) else "http_error",
                          f"{where}: {exc}")
                complete = False
                failed_in_a_row += 1
                if getattr(exc, "status", None) in (401, 403) or failed_in_a_row >= MAX_FAILED_MONTHS:
                    log.warning("movebank study %s: giving up for this run", sid)
                    break
                continue
            failed_in_a_row = 0
            clipped = clip_rows(rows, bbox)
            kept = clipped if limit is None else islice(clipped, max(0, limit - total))
            ctx = {"study_id": sid, "license": s.get("license_type") or ""}
            got = 0
            while chunk := list(islice(kept, CHUNK)):  # never hold a whole study's rows at once
                got += put_records(conn, SOURCE, "event", [(r["event_id"], {**r, **ctx}) for r in chunk], run_id)
            total += got
            truncated = limit is not None and next(clipped, None) is not None  # rows left over: the limit cut it
            if truncated:
                complete = False
            elif done_key and w.closed:
                set_cursor(conn, SOURCE, done_key, "done")
            conn.commit()
            if w:
                log.info("movebank study %s: %d fixes in the box", where, got)
            if limit is not None and total >= limit:
                if i < len(windows) - 1:
                    complete = False  # later months were never fetched
                break
        if marker and complete:  # only a complete fetch advances the cursor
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
