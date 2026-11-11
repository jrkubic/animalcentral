"""ATN (IOOS Animal Telemetry Network) via ERDDAP at atn.ioos.us.

Each dataset is one deployment (atn_*) or a multi-animal product (stanford_import_ssm_public).
Events are requested with row-level lat/lon constraints, because dataset bounding boxes that
cross the antimeridian span nearly all longitudes.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
from urllib.parse import quote

import psycopg

from animalcentral.config import ATN_ERDDAP, PILOT_BBOX
from animalcentral.http import Http, HttpError
from animalcentral.mappers.common import to_float
from animalcentral.ops import Skips, get_cursor, set_cursor
from animalcentral.raw import put_records

log = logging.getLogger(__name__)

CATALOG_VARS = "datasetID,title,institution,minLongitude,maxLongitude,minLatitude,maxLatitude,minTime,maxTime,infoUrl"
WANTED_VARS = ["time", "latitude", "longitude", "type", "location_class", "error_radius", "ptt",
               "genus", "species", "common_name", "topp_id"]
# Datasets without these (e.g. ioos_atn_contacts) reject the lat/lon constraint with HTTP 400.
POSITION_VARS = {"time", "latitude", "longitude"}
# The identity of an event row; other columns may change with WANTED_VARS without changing the key.
KEY_FIELDS = ("time", "latitude", "longitude", "topp_id", "ptt", "type", "location_class")


def parse_erddap_csv(text: str) -> list[dict[str, str]]:
    """ERDDAP .csv: header row, then a units row, then data."""
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return []
    header = rows[0]
    return [dict(zip(header, r)) for r in rows[2:] if r]


def fetch_catalog(http: Http) -> list[dict[str, str]]:
    text = http.get(f"{ATN_ERDDAP}/tabledap/allDatasets.csv?{CATALOG_VARS}").text
    return [r for r in parse_erddap_csv(text) if r["datasetID"] != "allDatasets"]


def fetch_info(http: Http, dataset_id: str) -> dict:
    text = http.get(f"{ATN_ERDDAP}/info/{dataset_id}/index.csv").text
    attrs: dict[str, str] = {}
    variables: list[str] = []
    for row in csv.DictReader(io.StringIO(text)):
        if row["Row Type"] == "variable":
            variables.append(row["Variable Name"])
        elif row["Row Type"] == "attribute" and row["Variable Name"] == "NC_GLOBAL":
            attrs[row["Attribute Name"]] = row["Value"]
    return {"attrs": attrs, "variables": variables}


def events_url(dataset_id: str, variables: list[str], bbox=PILOT_BBOX) -> str:
    cols = [v for v in WANTED_VARS if v in variables]
    x0, y0, x1, y1 = (float(v) for v in bbox)
    constraints = quote(f"&longitude>={x0}&longitude<={x1}&latitude>={y0}&latitude<={y1}", safe="&=")
    return f"{ATN_ERDDAP}/tabledap/{dataset_id}.csv?{','.join(cols)}{constraints}"


def fetch_events(http: Http, dataset_id: str, variables: list[str], bbox=PILOT_BBOX) -> list[dict[str, str]]:
    try:
        text = http.get(events_url(dataset_id, variables, bbox)).text
    except HttpError as exc:
        if exc.status == 404:  # ERDDAP's answer to "no rows match"
            return []
        raise
    return parse_erddap_csv(text)


def event_key(dataset_id: str, row: dict) -> str:
    ident = {k: row.get(k, "") for k in KEY_FIELDS}
    digest = hashlib.sha1(json.dumps(ident, sort_keys=True).encode("utf-8")).hexdigest()[:20]
    return f"{dataset_id}:{digest}"


def overlaps(p: dict, bbox) -> bool:
    vals = [to_float(p.get(k)) for k in ("minLongitude", "minLatitude", "maxLongitude", "maxLatitude")]
    if any(v is None for v in vals):
        return True  # unknown extent: let the row-level query decide
    x0, y0, x1, y1 = vals
    return not (x1 < bbox[0] or x0 > bbox[2] or y1 < bbox[1] or y0 > bbox[3])


def ingest_catalog(conn: psycopg.Connection, http: Http, run_id: int, *, skips: Skips | None = None) -> int:
    skips = Skips() if skips is None else skips
    n = 0
    for row in fetch_catalog(http):
        ds, marker = row["datasetID"], row.get("maxTime") or ""
        if marker and get_cursor(conn, "atn", f"info:{ds}") == marker:
            continue
        try:
            info = fetch_info(http, ds)
        except (HttpError, KeyError) as exc:  # one bad info page must not block the datasets after it
            log.warning("atn %s: catalog entry skipped, %s", ds, exc)
            skips.add("http_error", f"{ds}: {exc!r}" if isinstance(exc, KeyError) else f"{ds}: {exc}")
            continue
        put_records(conn, "atn", "dataset", [(ds, {**row, **info})], run_id)
        if marker:
            set_cursor(conn, "atn", f"info:{ds}", marker)
        conn.commit()
        n += 1
    return n


def ingest_events(conn, http: Http, run_id: int, *, bbox=PILOT_BBOX, limit: int | None = None,
                  accept_licenses: bool = False, skips: Skips | None = None) -> int:
    skips = Skips() if skips is None else skips
    datasets = conn.execute(
        "select source_key, payload from raw.record where source = 'atn' and kind = 'dataset' order by source_key"
    ).fetchall()
    total = 0
    for d in datasets:
        ds, p = d["source_key"], d["payload"]
        if not POSITION_VARS.issubset(p.get("variables") or []):
            log.info("atn %s: not a track dataset (no time/latitude/longitude columns)", ds)
            skips.add("not_tracks", ds)
            continue
        if not overlaps(p, bbox):
            continue
        marker = p.get("maxTime") or ""
        if marker and get_cursor(conn, "atn", f"events:{ds}") == marker:
            continue
        attrs = p.get("attrs", {})
        ctx = {"dataset_id": ds, "animal_id": attrs.get("animal_id", ""),
               "animal_scientific_name": attrs.get("animal_scientific_name", ""),
               "license": attrs.get("license", ""), "deploy_on": attrs.get("deployment_start_datetime", "")}
        try:
            fetched = fetch_events(http, ds, p.get("variables", []), bbox)
        except HttpError as exc:
            log.warning("atn %s: skipped, %s", ds, exc)
            skips.add("http_error", f"{ds}: {exc}")
            continue
        rows = fetched if limit is None else fetched[: max(0, limit - total)]
        put_records(conn, "atn", "event", [(event_key(ds, r), {**r, **ctx}) for r in rows], run_id)
        if marker and len(rows) == len(fetched):  # a cut-short dataset is fetched again next run
            set_cursor(conn, "atn", f"events:{ds}", marker)
        conn.commit()
        total += len(rows)
        log.info("atn %s: %d rows in pilot box", ds, len(rows))
        if limit is not None and total >= limit:
            break
    return total
