"""Air temperature at each fix, from Open-Meteo's historical weather API
(https://open-meteo.com/en/docs/historical-weather-api).

GET https://archive-api.open-meteo.com/v1/archive?latitude=a,b&longitude=c,d&start_date=&end_date=&hourly=
temperature_2m&timezone=GMT returns hourly 2 m air temperature for each place over the dates: a JSON object for one
place, a list for several. Reanalysis (ERA5 and ERA5-Land) back to 1940, completed with forecast models for the last
few days, which the reanalysis replaces about five days later; a stored value is not looked up again. A bad request
is HTTP 400 with {"error": true, "reason": "..."}. No key; free for non-commercial use, about 10,000 calls a day,
where a request counts as more than one for many places or more than two weeks. Verified (2026-12-23): both answer
shapes, the error, and values up to the current day.

The temperature is the model's for a grid cell (about 9 to 25 km) at 2 m, not what the animal felt: it may be in shade
or water. Fixes are looked up by 0.1 degree cell, each fix's value interpolated between the hours either side of it.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import psycopg

from animalcentral.http import Http, HttpError

BASE = "https://archive-api.open-meteo.com/v1/archive"
CELL = 0.1  # degrees: fixes in one cell share a lookup
PLACES = 50  # places per request
GAP = timedelta(days=3)  # a cell's fixes this close in time share one request's date range

# The team's unflagged fixes in a time window with no temperature yet, or one looked up for another time or place.
NEEDED_SQL = """
select e.uid, e.ts, ST_X(e.geom) as lon, ST_Y(e.geom) as lat
from canonical.event e
left join env.fix_temperature t on t.event_uid = e.uid
where e.study_uid = %(study)s and e.sensor_type not in ('acoustic', 'deployment') and cardinality(e.qc_flags) = 0
  and e.ts >= %(start)s and e.ts < %(end)s
  and (t.event_uid is null or t.ts <> e.ts or t.lon <> ST_X(e.geom) or t.lat <> ST_Y(e.geom))
order by e.ts, e.uid
"""
UPSERT = """
insert into env.fix_temperature (event_uid, ts, lon, lat, temp_c) values (%s, %s, %s, %s, %s)
on conflict (event_uid) do update set ts = excluded.ts, lon = excluded.lon, lat = excluded.lat,
  temp_c = excluded.temp_c, fetched_at = now()
"""


class TemperatureError(RuntimeError):
    """Open-Meteo answered something unexpected."""


@dataclass(frozen=True)
class Needed:
    uid: str
    ts: datetime
    lon: float
    lat: float


Cell = tuple[float, float]  # lon, lat of the cell's centre


def cell(lon: float, lat: float) -> Cell:
    return round(round(lon / CELL) * CELL, 1), round(round(lat / CELL) * CELL, 1)


def plan(fixes: list[Needed]) -> list[tuple[date, date, list[Cell]]]:
    """Requests covering the fixes: (first day, last day, cells), each cell's fixes split into date ranges wherever
    GAP passes without one, cells with the same range asked together, PLACES at a time."""
    by_cell: dict[Cell, list[date]] = {}
    for f in fixes:
        by_cell.setdefault(cell(f.lon, f.lat), []).append(f.ts.astimezone(timezone.utc).date())
    by_range: dict[tuple[date, date], list[Cell]] = {}
    for c, days in by_cell.items():
        days.sort()
        first = last = days[0]
        for d in days[1:] + [None]:
            if d is not None and d - last <= GAP:
                last = d
                continue
            by_range.setdefault((first, last), []).append(c)
            if d is not None:
                first = last = d
    return [(first, last, cells[i:i + PLACES]) for (first, last), cells in sorted(by_range.items())
            for i in range(0, len(cells), PLACES)]


Series = tuple[list[datetime], list[float | None]]


def fetch(http: Http, cells: list[Cell], first: date, last: date) -> dict[Cell, Series]:
    """{cell: (hours, temperatures)} for the cells over first..last (UTC)."""
    params = {"latitude": ",".join(f"{lat:.1f}" for _, lat in cells),
              "longitude": ",".join(f"{lon:.1f}" for lon, _ in cells), "start_date": first.isoformat(),
              "end_date": last.isoformat(), "hourly": "temperature_2m", "timezone": "GMT"}
    try:
        body = http.get(BASE, params=params).json()
    except HttpError as exc:
        raise TemperatureError(f"Open-Meteo refused {first}..{last} for {len(cells)} places: {exc}") from None
    answers = body if isinstance(body, list) else [body]
    if len(answers) != len(cells):
        raise TemperatureError(f"Open-Meteo answered {len(answers)} places for {len(cells)}")
    out = {}
    for c, answer in zip(cells, answers):
        try:
            hourly = answer["hourly"]
            times = [datetime.fromisoformat(t).replace(tzinfo=timezone.utc) for t in hourly["time"]]
            temps = [None if v is None else float(v) for v in hourly["temperature_2m"]]
        except (KeyError, TypeError, ValueError) as exc:
            raise TemperatureError(f"Open-Meteo's answer has no hourly temperature ({type(exc).__name__})") from None
        out[c] = (times, temps)
    return out


def at(series: Series, ts: datetime) -> float | None:
    """The temperature at ts, between the hours either side of it; None outside the series or next to a gap."""
    times, temps = series
    if not times:
        return None
    step = (ts - times[0]) / timedelta(hours=1)
    i = math.floor(step)
    if i < 0 or i >= len(times):
        return None
    if i == len(times) - 1 or step == i:
        return temps[i]
    a, b = temps[i], temps[i + 1]
    if a is None or b is None:
        return None
    return a + (b - a) * (step - i)


def needed(conn: psycopg.Connection, study_uid: str, start: datetime, end: datetime) -> list[Needed]:
    return [Needed(r["uid"], r["ts"], r["lon"], r["lat"])
            for r in conn.execute(NEEDED_SQL, {"study": study_uid, "start": start, "end": end})]


def store(conn: psycopg.Connection, rows: list[tuple[Needed, float]]) -> int:
    """Not committed."""
    with conn.cursor() as cur:
        cur.executemany(UPSERT, [(f.uid, f.ts, f.lon, f.lat, round(t, 2)) for f, t in rows])
    return len(rows)


def match(fixes: list[Needed], found: dict[Cell, Series]) -> tuple[list[tuple[Needed, float]], int]:
    """(fix, temperature) for each fix whose cell came back with a value at its time, and how many had none."""
    rows, missing = [], 0
    for f in fixes:
        series = found.get(cell(f.lon, f.lat))
        value = at(series, f.ts) if series else None
        if value is None:
            missing += 1
        else:
            rows.append((f, value))
    return rows, missing
