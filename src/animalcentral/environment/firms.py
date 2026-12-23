"""NASA FIRMS active fire detections, from the area API (https://firms.modaps.eosdis.nasa.gov/api/area/).

GET /api/area/csv/{MAP_KEY}/{SOURCE}/{west,south,east,north}/{DAY_RANGE}/{DATE} returns the detections of DATE ..
DATE + DAY_RANGE - 1 (1 to 5 days) inside the box, as CSV. SOURCE is a satellite plus _NRT (near real time: posted
within about 3 hours of a pass, and for the US and Canada real-time and ultra-real-time detections within minutes,
swapped for NRT ones within 6 hours) or _SP (standard processing, the archive, which runs months behind).
/api/data_availability/csv/{MAP_KEY}/ALL says which dates each source holds. The key is free (by email), allows
5,000 requests per 10 minutes, and goes in the URL path, so every error text is redacted.

Verified (2026-12-23): the CSV columns, against FIRMS's public 24 h files for NOAA-20, NOAA-21 and MODIS; Suomi NPP's
file has been empty since 2026-11-12. UNVERIFIED, for want of a key: the area API's own answers (it adds an
`instrument` column, which is not read), the data_availability CSV (data_id, min_date, max_date), and a refused key
(HTTP 400, "Invalid MAP_KEY.", as the API answers a made-up key), all from FIRMS's API pages.
"""
from __future__ import annotations

import csv
import hashlib
import io
from dataclasses import dataclass
from datetime import date, datetime, timezone

import psycopg

from animalcentral.http import Http, HttpError
from animalcentral.team import iso_z

BASE = "https://firms.modaps.eosdis.nasa.gov/api"
KEY_URL = "https://firms.modaps.eosdis.nasa.gov/api/map_key/"
DAY_RANGE = 5  # the most days one area request may ask for
NAMES = {"VIIRS_NOAA20": "VIIRS NOAA-20", "VIIRS_NOAA21": "VIIRS NOAA-21", "VIIRS_SNPP": "VIIRS S-NPP",
         "MODIS": "MODIS"}
MODIS_PLATFORMS = {"A": "Aqua", "AQUA": "Aqua", "T": "Terra", "TERRA": "Terra"}
VIIRS_CONFIDENCE = {"l": "low", "n": "nominal", "h": "high", "low": "low", "nominal": "nominal", "high": "high"}
REQUIRED = {"latitude", "longitude", "acq_date", "acq_time", "confidence"}


class FirmsError(RuntimeError):
    """FIRMS refused the key or answered something that is not its CSV. Raised with redacted text."""


@dataclass(frozen=True)
class Detection:
    uid: str
    source: str
    satellite: str
    ts: datetime
    lon: float
    lat: float
    confidence: str
    frp: float | None
    daynight: str | None
    version: str | None


def confidence(value: str, modis: bool) -> str | None:
    """low | nominal | high. VIIRS gives the word or its first letter; MODIS a percentage (FIRMS's classes: under 30
    low, under 80 nominal, else high)."""
    value = (value or "").strip().lower()
    if not modis:
        return VIIRS_CONFIDENCE.get(value)
    try:
        pct = float(value)
    except ValueError:
        return None
    return "low" if pct < 30 else "nominal" if pct < 80 else "high"


def _number(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def parse(text: str, source: str) -> tuple[list[Detection], int]:
    """(detections, rows that could not be read) from one area answer. Raises FirmsError for anything but the CSV
    (FIRMS answers some refusals with a line of text)."""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    header = {(h or "").strip().lower() for h in reader.fieldnames or []}
    if not REQUIRED <= header:
        first = text.strip().splitlines()[0][:120] if text.strip() else "an empty answer"
        raise FirmsError(f"{source}: not FIRMS CSV: {first}")
    satellite = source.removesuffix("_NRT").removesuffix("_SP")
    modis = satellite == "MODIS"
    found, bad = [], 0
    for raw in reader:
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
        lat, lon = _number(row.get("latitude")), _number(row.get("longitude"))
        level = confidence(row.get("confidence", ""), modis)
        try:
            ts = datetime.strptime(f"{row['acq_date']} {row['acq_time'].zfill(4)}", "%Y-%m-%d %H%M").replace(
                tzinfo=timezone.utc)
        except ValueError:
            ts = None
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180) or ts is None or not level:
            bad += 1
            continue
        name = NAMES[satellite]
        if modis:
            platform = row.get("satellite", "")
            name = f"MODIS {MODIS_PLATFORMS.get(platform.upper(), platform)}".strip()
        uid = hashlib.md5(f"{name}|{iso_z(ts)}|{lat:.5f}|{lon:.5f}".encode()).hexdigest()
        found.append(Detection(uid, source, name, ts, lon, lat, level, _number(row.get("frp")),
                               row.get("daynight") or None, row.get("version") or None))
    return found, bad


class Firms:
    """The area API with one key. `http` must redact the key (its errors quote the URL)."""

    def __init__(self, key: str, key_env: str, http: Http):
        self.key, self.key_env, self.http = key, key_env, http

    def _get(self, path: str) -> str:
        try:
            return self.http.get(f"{BASE}/{path}").text
        except HttpError as exc:
            if exc.status in (400, 401, 403) and "map_key" in str(exc).lower():
                raise FirmsError(f"FIRMS refused the key, or its limit of 5,000 requests per 10 minutes was "
                                 f"reached (HTTP {exc.status}): check {self.key_env}") from None
            raise

    def availability(self) -> dict[str, tuple[date, date]]:
        """{source: (first day, last day)} that FIRMS holds."""
        found = {}
        for row in csv.DictReader(io.StringIO(self._get(f"data_availability/csv/{self.key}/ALL"))):
            try:
                found[row["data_id"].strip()] = (date.fromisoformat(row["min_date"].strip()),
                                                 date.fromisoformat(row["max_date"].strip()))
            except (KeyError, AttributeError, ValueError):
                continue
        return found

    def area(self, source: str, box: tuple[float, float, float, float], first: date, days: int
             ) -> tuple[list[Detection], int]:
        where = ",".join(f"{v:.4f}" for v in box)
        return parse(self._get(f"area/csv/{self.key}/{source}/{where}/{days}/{first.isoformat()}"), source)


def source_for(satellite: str, day: date, available: dict[str, tuple[date, date]] | None) -> str:
    """NRT while FIRMS still holds it for `day`, else the SP archive if it covers the day, else NRT (whose answer
    is then simply empty)."""
    if available is None:
        return f"{satellite}_NRT"
    nrt, sp = available.get(f"{satellite}_NRT"), available.get(f"{satellite}_SP")
    if nrt and day >= nrt[0]:
        return f"{satellite}_NRT"
    if sp and sp[0] <= day <= sp[1]:
        return f"{satellite}_SP"
    return f"{satellite}_NRT"


UPSERT = """
insert into env.fire (uid, source, satellite, ts, geom, confidence, frp, daynight, version)
values (%s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326), %s, %s, %s, %s)
on conflict (uid) do update set source = excluded.source, confidence = excluded.confidence, frp = excluded.frp,
  daynight = excluded.daynight, version = excluded.version, fetched_at = now()
"""


def store(conn: psycopg.Connection, detections: list[Detection]) -> int:
    """Insert or update (an SP copy replaces the NRT one of the same detection). Not committed."""
    with conn.cursor() as cur:
        cur.executemany(UPSERT, [(d.uid, d.source, d.satellite, d.ts, d.lon, d.lat, d.confidence, d.frp, d.daynight,
                                  d.version) for d in detections])
    return len(detections)
