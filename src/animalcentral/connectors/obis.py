"""OTN acoustic detections, published to OBIS under the OTN-OBIS node."""
from __future__ import annotations

import logging
import re
from typing import Iterator

from animalcentral.config import OBIS_API, OTN_NODE_ID, PILOT_BBOX, bbox_wkt
from animalcentral.http import Http
from animalcentral.ops import Skips, get_cursor, set_cursor
from animalcentral.raw import put_records

log = logging.getLogger(__name__)
SOURCE = "obis_otn"
OCC_FIELDS = ",".join([
    "id", "dataset_id", "eventDate", "decimalLongitude", "decimalLatitude", "scientificName", "organismID",
    "catalogNumber", "coordinateUncertaintyInMeters", "samplingProtocol", "license", "locality",
])
_NUM = re.compile(r"-?\d+(?:\.\d+)?")


def fetch_datasets(http: Http) -> list[dict]:
    return http.get(f"{OBIS_API}/dataset", params={"nodeid": OTN_NODE_ID, "size": 1000}).json()["results"]


def iter_occurrences(http: Http, dataset_id: str, bbox=PILOT_BBOX, page_size: int = 10000) -> Iterator[list[dict]]:
    after = None
    while True:
        params = {"datasetid": dataset_id, "geometry": bbox_wkt(bbox), "size": page_size, "fields": OCC_FIELDS}
        if after:
            params["after"] = after
        page = http.get(f"{OBIS_API}/occurrence", params=params).json()["results"]
        if not page:
            return
        yield page
        if len(page) < page_size:
            return
        after = page[-1]["id"]


def extent_bbox(wkt: str | None) -> tuple[float, float, float, float] | None:
    if not wkt:
        return None
    nums = [float(n) for n in _NUM.findall(wkt)]
    xs, ys = nums[0::2], nums[1::2]
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _overlaps(ext, bbox) -> bool:
    if ext is None:
        return True
    return not (ext[2] < bbox[0] or ext[0] > bbox[2] or ext[3] < bbox[1] or ext[1] > bbox[3])


def ingest_catalog(conn, http: Http, run_id: int, *, skips: Skips | None = None) -> int:
    datasets = fetch_datasets(http)
    put_records(conn, SOURCE, "dataset", [(d["id"], d) for d in datasets], run_id)
    conn.commit()
    return len(datasets)


def ingest_events(conn, http: Http, run_id: int, *, bbox=PILOT_BBOX, limit: int | None = None,
                  accept_licenses: bool = False, skips: Skips | None = None) -> int:
    datasets = conn.execute(
        "select source_key, payload from raw.record where source = %s and kind = 'dataset' order by source_key",
        (SOURCE,),
    ).fetchall()
    total = 0
    for d in datasets:
        ds, p = d["source_key"], d["payload"]
        if not _overlaps(extent_bbox(p.get("extent")), bbox):
            continue
        marker = p.get("updated") or ""
        if marker and get_cursor(conn, SOURCE, f"events:{ds}") == marker:
            continue
        for page in iter_occurrences(http, ds, bbox):
            if limit is not None:
                page = page[: max(0, limit - total)]
            total += put_records(conn, SOURCE, "occurrence", [(r["id"], r) for r in page], run_id)
            conn.commit()
            if limit is not None and total >= limit:
                return total
        if marker:
            set_cursor(conn, SOURCE, f"events:{ds}", marker)
        conn.commit()
        log.info("obis_otn %s: done, %d occurrences so far", ds, total)
    return total
