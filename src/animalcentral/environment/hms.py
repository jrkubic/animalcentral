"""NOAA Hazard Mapping System smoke plumes (https://www.ospo.noaa.gov/products/land/hms.html), one KML file a day.

Analysts draw the plumes over North America from GOES imagery, several times a day, and the day's file is rewritten
each time (its Last-Modified and ETag change). Each Placemark is one plume: a Polygon, and a description reading
"Start Time: 2025227 1200UTC<br>End Time: 2025227 1420UTC<br>Density: Light<br>Satellite: GOES-WEST" (year, day of
year, UTC). No key. Verified against the files of 2025-08-15 (56 plumes) and 2026-12-22/23 (2026-12-23): one
Polygon per Placemark, no holes; a day's file is not there until its first analysis (404).

The polygons show smoke anywhere in the air column, as seen from above, not smoke at ground level.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import psycopg

from animalcentral.feeds.common import parse_xml
from animalcentral.http import Http, HttpError

BASE = "https://satepsanone.nesdis.noaa.gov/pub/FIRE/web/HMS/Smoke_Polygons/KML"
DESCRIPTION = re.compile(r"(Start Time|End Time|Density|Satellite):\s*([^<]+?)\s*(?:<|$)", re.I)
STYLE_DENSITY = re.compile(r"Smoke_(Light|Medium|Heavy)", re.I)


@dataclass(frozen=True)
class Plume:
    n: int  # its place in the day's file
    start: datetime
    end: datetime
    density: str  # light | medium | heavy
    satellite: str | None
    wkt: str  # POLYGON or MULTIPOLYGON, lon/lat


def url(day: date) -> str:
    return f"{BASE}/{day:%Y}/{day:%m}/hms_smoke{day:%Y%m%d}.kml"


def _when(text: str | None, day: date) -> datetime | None:
    """"2025227 1200UTC" (year, day of year, HHMM UTC)."""
    m = re.fullmatch(r"(\d{7})\s*(\d{3,4})\s*(?:UTC|Z)?", (text or "").strip(), re.I)
    if not m:
        return None
    try:
        return datetime.strptime(f"{m[1]} {m[2].zfill(4)}", "%Y%j %H%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _ring(text: str | None) -> list[tuple[float, float]] | None:
    """A KML coordinates string ("lon,lat[,alt] ...") as a closed ring, or None if it is not one."""
    points = []
    for item in (text or "").split():
        parts = item.split(",")
        try:
            points.append((float(parts[0]), float(parts[1])))
        except (IndexError, ValueError):
            return None
    if points and points[0] != points[-1]:
        points.append(points[0])
    if len(points) < 4 or not all(-180 <= x <= 180 and -90 <= y <= 90 for x, y in points):
        return None
    return points


def _rings_wkt(rings: list[list[tuple[float, float]]]) -> str:
    return "(" + ",".join("(" + ",".join(f"{x:.6f} {y:.6f}" for x, y in ring) + ")" for ring in rings) + ")"


def parse(data: bytes | str, day: date) -> tuple[list[Plume], int]:
    """(plumes, placemarks that could not be read) from a day's KML. A plume with no times in its description spans
    the whole day; with no density, the density comes from its style (#Smoke_Light_style)."""
    root = parse_xml(data)
    plumes, bad = [], 0
    for n, mark in enumerate(root.iterfind(".//{*}Placemark"), start=1):  # {*}: any namespace (find* only)
        polygons = []
        for polygon in mark.iterfind(".//{*}Polygon"):
            outer = _ring(polygon.findtext("{*}outerBoundaryIs/{*}LinearRing/{*}coordinates"))
            holes = [_ring(c.text) for c in polygon.findall("{*}innerBoundaryIs/{*}LinearRing/{*}coordinates")]
            if outer is not None:
                polygons.append([outer, *[h for h in holes if h is not None]])
        fields = {k.lower(): v for k, v in DESCRIPTION.findall(mark.findtext("{*}description") or "")}
        density = fields.get("density", "").lower()
        if density not in ("light", "medium", "heavy"):
            style = STYLE_DENSITY.search(mark.findtext("{*}styleUrl") or "")
            density = style[1].lower() if style else ""
        if not polygons or not density:
            bad += 1
            continue
        midnight = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
        start = _when(fields.get("start time"), day) or midnight
        end = _when(fields.get("end time"), day) or midnight + timedelta(days=1)
        wkt = f"POLYGON{_rings_wkt(polygons[0])}" if len(polygons) == 1 else \
            f"MULTIPOLYGON({','.join(_rings_wkt(p) for p in polygons)})"
        plumes.append(Plume(n, min(start, end), max(start, end), density, fields.get("satellite") or None, wkt))
    return plumes, bad


def fetch(http: Http, day: date, etag: str | None = None) -> tuple[bytes | None, str | None]:
    """(the day's KML, its ETag). (None, etag) when it has not changed since `etag`; (None, None) when there is no
    file for the day (yet)."""
    try:
        resp = http.get(url(day), headers={"If-None-Match": etag} if etag else None)
    except HttpError as exc:
        if exc.status == 404:
            return None, None
        raise
    if resp.status_code == 304:
        return None, etag
    return resp.content, resp.headers.get("ETag")


INSERT = """
insert into env.smoke (uid, day, start_ts, end_ts, density, satellite, geom)
select %(uid)s, %(day)s, %(start)s, %(end)s, %(density)s, %(satellite)s, g
from (select ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_GeomFromText(%(wkt)s, 4326)), 3)) as g) v
where not ST_IsEmpty(g)
"""


def store(conn: psycopg.Connection, day: date, plumes: list[Plume]) -> int:
    """Replace the day's plumes (a later analysis redraws them all). Not committed."""
    conn.execute("delete from env.smoke where day = %s", (day,))
    with conn.cursor() as cur:
        cur.executemany(INSERT, [{"uid": f"{day.isoformat()}:{p.n}", "day": day, "start": p.start, "end": p.end,
                                  "density": p.density, "satellite": p.satellite, "wkt": p.wkt} for p in plumes])
    return len(plumes)
