"""Environmental data near a team's animals (issue #22), from the team file's [environment.<source>] tables.

fire         NASA FIRMS active fire detections (firms.py), asked for in boxes around the animals' fixes.
smoke        NOAA HMS smoke plumes (hms.py): whole days over North America.
temperature  Open-Meteo air temperature at each fix (temperature.py), for heat rules; fixes without one are looked
             up, those of the last CATCH_UP days live.

`watch` runs pull() every cycle, as its `environment` step before `alerts`, so a fire rule sees this cycle's
detections. A live pull asks for today and the days since a day before its cursor (today and yesterday the first
time), so a watch that was stopped catches up, for up to CATCH_UP days; `animalcentral environment --start --end`
loads history. Detections and plumes are facts about the world, stored once for every team (env.fire, env.smoke);
the fire alert rule reads them (alerts.py).

One failing request does not stop the others: what came is stored, the failures are reported, and a source with a
failure keeps its cursor, so the next cycle asks again. The FIRMS key travels in the URL, so every error text is
redacted before it is stored or shown.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping

import psycopg

from animalcentral.environment import firms, hms, temperature
from animalcentral.feeds.common import Secrets
from animalcentral.http import Http
from animalcentral.ops import get_cursor, set_cursor
from animalcentral.team import FIRE_MARGIN_KM, Team

SOURCE = "team"  # ops.cursor source, as for the feeds
FIRE_CURSOR = "environment:{study}:fire"  # the last day pulled, per team: the boxes follow the team's animals
SMOKE_CURSOR = "environment:smoke"  # {"last": day, "etags": {day: ETag}}: plumes are not per team
CATCH_UP = 10  # days a live pull goes back at most; older gaps are for `animalcentral environment --start`
RECENT = 7  # days: a window starting this recently asks FIRMS for NRT, without asking what it holds
NEARBY = timedelta(days=1)  # fixes this far either side of a window decide where to look
LAST_SEEN = timedelta(days=7)  # an animal with no fix in the window is looked for at its last fix, if this recent
KM_PER_DEGREE = 111.32
Box = tuple[float, float, float, float]  # west, south, east, north


class EnvError(RuntimeError):
    """A source failed (its text is redacted), or the team file asks for none."""


@dataclass
class Pulled:
    """What one source brought: records stored, notes, and the requests that failed (redacted)."""
    source: str
    records: int = 0
    notes: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def line(self) -> str:
        what = {"fire": "detections", "smoke": "plumes", "temperature": "fixes"}[self.source]
        out = f"{self.source}: {self.records} {what}"
        if self.notes:
            out += f" ({'; '.join(self.notes)})"
        if self.failures:
            out += f"; FAILED {len(self.failures)}: {'; '.join(self.failures)}"
        return out


def utc_day(ts: datetime) -> date:
    return ts.astimezone(timezone.utc).date()


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time(), tzinfo=timezone.utc)


def days(first: date, last: date) -> list[date]:
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


def live_days(cursor: str | None, today: date) -> list[date]:
    """Today and the days since a day before the cursor (the last day pulled), at most CATCH_UP back."""
    try:
        last = date.fromisoformat(cursor) if cursor else None
    except ValueError:  # an unreadable cursor counts as none
        last = None
    first = today - timedelta(days=1) if last is None else min(last, today) - timedelta(days=1)
    return days(max(first, today - timedelta(days=CATCH_UP)), today)


def pad(box: Box, km: float) -> Box:
    """The box widened by km on every side, within the world."""
    w, s, e, n = box
    dy = km / KM_PER_DEGREE
    widest = min(89.0, max(abs(s), abs(n)) + dy)  # degrees of longitude shrink towards the poles
    dx = min(180.0, km / (KM_PER_DEGREE * math.cos(math.radians(widest))))
    return max(-180.0, w - dx), max(-90.0, s - dy), min(180.0, e + dx), min(90.0, n + dy)


def merge(boxes: list[Box]) -> list[Box]:
    """Overlapping boxes joined into one, until none overlap, so a herd is one request, not one per animal."""
    out = sorted(boxes)
    joined = True
    while joined:
        joined = False
        for i in range(len(out)):
            for j in range(i + 1, len(out)):
                a, b = out[i], out[j]
                if a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]:
                    out[i] = (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))
                    del out[j]
                    joined = True
                    break
            if joined:
                break
    return sorted(out)


# Where each of the team's animals was around a window: the extent of its fixes from a day before to a day after,
# or, for one with none then, its last fix in the week before. QC-flagged fixes are left out (one speed outlier
# would stretch the box across a sea). A track that crosses the antimeridian gets a box around the world.
AREA_SQL = """
select e.deployment_uid, min(ST_X(e.geom)) as w, min(ST_Y(e.geom)) as s, max(ST_X(e.geom)) as e,
       max(ST_Y(e.geom)) as n
from canonical.event e
where e.study_uid = %(study)s and e.sensor_type not in ('acoustic', 'deployment') and cardinality(e.qc_flags) = 0
  and e.ts >= %(start)s and e.ts < %(end)s
group by 1
"""
LAST_SQL = """
select distinct on (e.deployment_uid) e.deployment_uid, ST_X(e.geom) as lon, ST_Y(e.geom) as lat
from canonical.event e join canonical.deployment d on d.uid = e.deployment_uid
where e.study_uid = %(study)s and e.sensor_type not in ('acoustic', 'deployment') and cardinality(e.qc_flags) = 0
  and e.ts >= %(since)s and e.ts < %(start)s and (d.deploy_off is null or d.deploy_off > %(start)s)
order by e.deployment_uid, e.ts desc
"""


def areas(conn: psycopg.Connection, team: Team, first: date, last: date, margin_km: float) -> list[Box]:
    """The boxes to ask for fires in, for the days first..last: around the animals' fixes then, widened by margin_km
    and merged where they overlap."""
    start, end = _midnight(first) - NEARBY, _midnight(last) + timedelta(days=1) + NEARBY
    params = {"study": f"team:{team.id}", "start": start, "end": end, "since": start - LAST_SEEN}
    found = {r["deployment_uid"]: (r["w"], r["s"], r["e"], r["n"]) for r in conn.execute(AREA_SQL, params)}
    for r in conn.execute(LAST_SQL, params):
        found.setdefault(r["deployment_uid"], (r["lon"], r["lat"], r["lon"], r["lat"]))
    return merge([pad(b, margin_km) for b in found.values()])


def margin_km(team: Team) -> float:
    """[environment.fire] margin_km, widened to the farthest fire rule: fires outside the boxes are never fetched."""
    rules = [r.distance_km for r in team.alerts if r.kind == "fire" and r.distance_km]
    return max([team.environment["fire"].get("margin_km", FIRE_MARGIN_KM), *rules])


def _runs(wanted: list[date], satellite: str, available: dict[str, tuple[date, date]] | None
          ) -> list[tuple[str, date, int]]:
    """(FIRMS source, first day, days) requests covering the days: at most DAY_RANGE days each, one source each."""
    runs: list[tuple[str, date, int]] = []
    for day in wanted:
        source = firms.source_for(satellite, day, available)
        if runs and runs[-1][0] == source and runs[-1][2] < firms.DAY_RANGE and \
                runs[-1][1] + timedelta(days=runs[-1][2]) == day:
            runs[-1] = (source, runs[-1][1], runs[-1][2] + 1)
        else:
            runs.append((source, day, 1))
    return runs


def pull_fire(conn: psycopg.Connection, team: Team, client: firms.Firms, wanted: list[date], today: date,
              redact, history: bool = False) -> Pulled:
    out = Pulled("fire")
    if not wanted:
        return out
    settings = team.environment["fire"]
    available = None
    # History only: the older days may be in the SP archive alone. A live pull's days (CATCH_UP at most) are all still
    # NRT, so it never depends on data_availability answering.
    if history and wanted[0] < today - timedelta(days=RECENT):
        try:
            available = client.availability()
        except Exception as exc:
            out.failures.append(f"data_availability: {redact(str(exc))}")
            return out
    margin, boxes_for, requests, bad = margin_km(team), {}, 0, 0
    for satellite in settings["satellites"]:
        for source, first, n in _runs(wanted, satellite, available):
            key = (first, n)
            if key not in boxes_for:
                boxes_for[key] = areas(conn, team, first, first + timedelta(days=n - 1), margin)
                conn.commit()  # no transaction stays open while FIRMS answers
            for box in boxes_for[key]:
                requests += 1
                try:
                    found, skipped = client.area(source, box, first, n)
                    out.records += firms.store(conn, found)
                    conn.commit()
                    bad += skipped
                except firms.FirmsError as exc:
                    out.failures.append(redact(str(exc)))
                    if "refused the key" in str(exc):  # every request would fail the same way
                        return out
                except Exception as exc:
                    conn.rollback()
                    out.failures.append(f"{source} {first.isoformat()}+{n}d: {redact(str(exc))}")
    if not any(boxes_for.values()):
        out.notes.append("no fixes to look around")
    else:
        out.notes.append(f"{requests} requests, {wanted[0].isoformat()} to {wanted[-1].isoformat()}")
    if bad:
        out.notes.append(f"{bad} rows unreadable")
    return out


def pull_smoke(conn: psycopg.Connection, http: Http, wanted: list[date], etags: dict[str, str], redact
               ) -> tuple[Pulled, dict[str, str]]:
    """The days' plume files, each only when it changed since its ETag. Returns the ETags now known."""
    out, known = Pulled("smoke"), dict(etags)
    unchanged, missing, bad = 0, [], 0
    for day in wanted:
        try:
            data, etag = hms.fetch(http, day, etags.get(day.isoformat()))
            if data is None:
                if etag is None:
                    missing.append(day.isoformat())
                else:
                    unchanged += 1
                continue
            plumes, skipped = hms.parse(data, day)
            out.records += hms.store(conn, day, plumes)
            conn.commit()
            bad += skipped
            if etag:
                known[day.isoformat()] = etag
        except Exception as exc:
            conn.rollback()
            out.failures.append(f"{day.isoformat()}: {redact(str(exc))}")
    if unchanged:
        out.notes.append(f"{unchanged} days unchanged")
    if missing:
        out.notes.append(f"no file yet for {', '.join(missing)}")
    if bad:
        out.notes.append(f"{bad} placemarks unreadable")
    return out, known


def pull_temperature(conn: psycopg.Connection, team: Team, http: Http, first: date, last: date, redact) -> Pulled:
    """The temperature at the team's fixes of the days first..last that have none yet."""
    out = Pulled("temperature")
    fixes = temperature.needed(conn, f"team:{team.id}", _midnight(first), _midnight(last) + timedelta(days=1))
    conn.commit()  # no transaction stays open while Open-Meteo answers
    requests, missing = temperature.plan(fixes), 0
    for start, end, cells in requests:
        inside = set(cells)
        wanted = [f for f in fixes if temperature.cell(f.lon, f.lat) in inside and start <= utc_day(f.ts) <= end]
        try:
            rows, unknown = temperature.match(wanted, temperature.fetch(http, cells, start, end))
            out.records += temperature.store(conn, rows)
            conn.commit()
            missing += unknown
        except Exception as exc:
            conn.rollback()
            out.failures.append(f"{start.isoformat()} to {end.isoformat()}: {redact(str(exc))}")
    if requests:
        out.notes.append(f"{len(requests)} requests")
    if missing:
        out.notes.append(f"{missing} fixes with no value yet")
    return out


def _fire_client(team: Team, http: Http, secrets: Secrets, env: Mapping[str, str]) -> firms.Firms:
    name = team.environment["fire"]["map_key_env"]
    key = env.get(name)
    if not key:
        raise EnvError(f"fire: set {name} in the environment (a FIRMS map key, free from {firms.KEY_URL})")
    secrets.add(key)
    return firms.Firms(key, name, http)


def make_http() -> Http:
    # No redirects: the FIRMS key is in the URL, and must go nowhere but FIRMS.
    return Http(min_interval=0.5, retries=2, timeout=90, follow_redirects=False)


def pull(conn: psycopg.Connection, team: Team, *, now: datetime, start: date | None = None,
         end: date | None = None, env: Mapping[str, str] | None = None, http: Http | None = None) -> list[Pulled]:
    """Pull every [environment.<source>] the team file has: live (from the cursors; `watch`), or the days start..end
    (history; cursors untouched). Returns one Pulled per source; failures are in them, not raised."""
    env = os.environ if env is None else env
    today = utc_day(now)
    secrets = Secrets()
    own = http is None
    http = http or make_http()
    http.redact = secrets.redact
    results = []
    try:
        if "fire" in team.environment:
            key = FIRE_CURSOR.format(study=team.id)
            wanted = days(start, end or today) if start else live_days(get_cursor(conn, SOURCE, key), today)
            conn.commit()
            try:
                result = pull_fire(conn, team, _fire_client(team, http, secrets, env), wanted, today, secrets.redact,
                                   history=start is not None)
            except EnvError as exc:
                result = Pulled("fire", failures=[str(exc).removeprefix("fire: ")])
            if start is None and not result.failures:
                set_cursor(conn, SOURCE, key, today.isoformat())
                conn.commit()
            results.append(result)
        if "smoke" in team.environment:
            state = _load(get_cursor(conn, SOURCE, SMOKE_CURSOR))
            conn.commit()
            wanted = days(start, end or today) if start else live_days(state.get("last"), today)
            result, etags = pull_smoke(conn, http, wanted, state.get("etags", {}) if start is None else {},
                                       secrets.redact)
            if start is None:
                keep = {d.isoformat() for d in days(today - timedelta(days=CATCH_UP), today)}
                state = {"last": today.isoformat() if not result.failures else state.get("last"),
                         "etags": {d: t for d, t in etags.items() if d in keep}}
                set_cursor(conn, SOURCE, SMOKE_CURSOR, json.dumps(state, sort_keys=True))
                conn.commit()
            results.append(result)
        if "temperature" in team.environment:  # no cursor: whatever fixes have none yet
            first = start or today - timedelta(days=CATCH_UP)
            results.append(pull_temperature(conn, team, http, first, end or today, secrets.redact))
    finally:
        if own:
            http.close()
    return results


def _load(text: str | None) -> dict[str, Any]:
    try:
        value = json.loads(text) if text else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}
