"""Alerts (design §5): episodes computed from each deployment's history by the team file's [[alert]] rules.

An episode opens and may close. It is computed per rule and deployment from that deployment's own fixes inside its
deployment window, with fixes after `now` left out, so the same data always gives the same episodes (for fire and
heat rules, the same data includes the detections, plumes and temperatures stored by animalcentral.environment).
Geofence, stationary, cluster, fire and heat rules leave out QC-flagged fixes, whose positions are not to be trusted
(cluster rules use GPS fixes only: Argos error is larger than any useful cluster); silence and battery count them,
since a class B fix is a poor position but still proof that the tag transmits (and a voltage reading is a voltage
reading) (with 40% of turtle Argos fixes flagged B or Z, ignoring them made the demo's 48 h rule fire on tags that
were sending daily).
Team data is small, so this runs in Python over every fix each time.

evaluate() stores the episodes in ops.alert (one row per rule, deployment and opening time), deletes stored ones
that no longer follow from the data or the team file, and returns the transitions: episodes newly opened, newly
closed. notify() sends the transitions still to be sent to Notifiers (a webhook, the log). Whether a transition is
ever sent is decided by evaluate(); see its docstring. ThingsBoard alarms follow the open alerts instead (see
animalcentral.thingsboard).
"""
from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Protocol
from urllib.parse import urlsplit

import psycopg
from psycopg.types.json import Jsonb

from animalcentral.http import Http, HttpError
from animalcentral.mappers.team import deployment_uid
from animalcentral.team import CLUSTER_MIN_FIXES, CONFIDENCES, SMOKE_DENSITIES, AlertRule, Deployment, Team, iso_z

log = logging.getLogger(__name__)
EARTH_M = 6_371_008.8  # mean Earth radius (IUGG)
MIN_STATIONARY_FIXES = 3  # two Argos fixes can agree by chance; three over `hours` rarely do
DEFAULT_MAP_URL = "http://localhost:8090/"  # `animalcentral serve`; [notify] map_url overrides it


class AlertError(RuntimeError):
    """A rule cannot be evaluated (an invalid area), or a transition could not be sent."""


@dataclass(frozen=True)
class Fix:
    uid: str
    ts: datetime
    lon: float
    lat: float
    inside: bool = False  # geofence rules: the fix lies in the rule's area (PostGIS decides, see evaluate)
    flagged: bool = False  # carries QC flags: only silence and battery use it (see the module docstring)
    volts: float | None = None  # the main battery voltage with this fix, where reported (Lotek, Vectronic)
    sensor: str | None = None  # gps | argos | ...: cluster rules use GPS fixes only
    exposure: Exposure | None = None  # fire rules: the fire or smoke this fix was near (PostGIS decides, see _found)
    temp_c: float | None = None  # the air temperature at the fix (Open-Meteo), where looked up: heat rules


@dataclass(frozen=True)
class Exposure:
    """What made a fix count for a fire rule: the nearest qualifying detection, and/or the densest plume over it."""
    fire_km: float | None = None  # the nearest detection's distance
    fire_ts: datetime | None = None
    frp: float | None = None  # its fire radiative power, MW
    satellite: str | None = None
    fires: int = 0  # detections within distance_km and `hours`
    smoke: str | None = None  # light | medium | heavy
    smoke_start: datetime | None = None
    smoke_end: datetime | None = None


@dataclass(frozen=True)
class Episode:
    opened_at: datetime
    fix: Fix | None  # the fix that opened it (silence: the last fix before the gap; None when there never was one)
    closed_at: datetime | None = None
    close_reason: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


def haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance in metres between (lon, lat) points. On the mean sphere it is within 0.5% of the
    ellipsoidal geodesic (1 m at 200 m), far inside Argos or even GPS error."""
    (x1, y1), (x2, y2) = (map(math.radians, p) for p in (a, b))
    h = math.sin((y2 - y1) / 2) ** 2 + math.cos(y1) * math.cos(y2) * math.sin((x2 - x1) / 2) ** 2
    return 2 * EARTH_M * math.asin(min(1.0, math.sqrt(h)))


def move_m(lon: float, lat: float, east_m: float, north_m: float) -> tuple[float, float]:
    """The point east_m and north_m metres away (small distances; for building test tracks)."""
    return (lon + math.degrees(east_m / (EARTH_M * math.cos(math.radians(lat)))),
            lat + math.degrees(north_m / EARTH_M))


def _ended(episode: Episode, d: Deployment, now: datetime) -> Episode:
    """An episode still open when its deployment has ended is closed by the end: no fix can close it any more."""
    if episode.closed_at is None and d.deploy_off is not None and d.deploy_off <= now:
        return Episode(episode.opened_at, episode.fix, d.deploy_off, "deployment ended", episode.details)
    return episode


def _silence(rule: AlertRule, d: Deployment, fixes: list[Fix], now: datetime) -> list[Episode]:
    """No fix for more than `hours`. Opens at last fix + hours and closes at the next fix. With no fix at all, the
    deployment's start stands in for the last fix: a tag that never reports is the silence that matters most."""
    gap, found = timedelta(hours=rule.hours), []

    def details(last: Fix | None) -> dict[str, Any]:
        return {"hours": rule.hours, "last_fix": iso_z(last.ts) if last else None}

    for a, b in zip(fixes, fixes[1:]):
        if b.ts - a.ts > gap:
            found.append(Episode(a.ts + gap, a, b.ts, "fix received", details(a)))
    last = fixes[-1] if fixes else None
    opened = (last.ts if last else d.deploy_on) + gap
    end = min(now, d.deploy_off) if d.deploy_off else now
    if opened < end:  # exclusive, like the gaps: a fix at exactly last + hours is in time
        found.append(Episode(opened, last, details=details(last)))
    return found


def _geofence(rule: AlertRule, d: Deployment, fixes: list[Fix], now: datetime) -> list[Episode]:
    """"enter": opens at the first fix inside after one outside (or the first fix ever, if inside) and closes at
    the next fix outside. "exit" is the mirror image."""
    want_inside = rule.on == "enter"
    reason = "left the area" if want_inside else "back in the area"
    found, current = [], None
    for f in fixes:
        if f.inside == want_inside and current is None:
            current = f
        elif f.inside != want_inside and current is not None:
            found.append(Episode(current.ts, current, f.ts, reason, {"on": rule.on}))
            current = None
    if current is not None:
        found.append(Episode(current.ts, current, details={"on": rule.on}))
    return found


def _stationary(rule: AlertRule, d: Deployment, fixes: list[Fix], now: datetime) -> list[Episode]:
    """At least MIN_STATIONARY_FIXES fixes over at least `hours`, all within radius_m of the first of them. The
    episode opens at that first fix (when the animal stopped), is confirmed once the run is long enough, and closes
    at the first fix outside the radius."""
    hours, found, i = timedelta(hours=rule.hours), [], 0
    while i < len(fixes):
        anchor, j = fixes[i], i + 1
        while j < len(fixes) and haversine_m((anchor.lon, anchor.lat), (fixes[j].lon, fixes[j].lat)) <= rule.radius_m:
            j += 1
        run = fixes[i:j]
        confirmed = next((f for n, f in enumerate(run, start=1)
                          if n >= MIN_STATIONARY_FIXES and f.ts - anchor.ts >= hours), None)
        if confirmed is None:
            i += 1
            continue
        details = {"radius_m": rule.radius_m, "hours": rule.hours, "fixes": len(run),
                   "confirmed_at": iso_z(confirmed.ts)}
        if j < len(fixes):
            found.append(Episode(anchor.ts, anchor, fixes[j].ts, f"moved more than {rule.radius_m:g} m", details))
        else:
            found.append(Episode(anchor.ts, anchor, details=details))
        i = j
    return found


def _battery(rule: AlertRule, d: Deployment, fixes: list[Fix], now: datetime) -> list[Episode]:
    """The main battery below `below_v` for `readings` readings in a row (one reading can dip in the cold). Opens at
    the first low reading of the run and closes at the first of `readings` good ones in a row. Only fixes that carry
    a voltage count: Lotek's and Vectronic's Main [V]; the other vendors' location data has none, so the rule never
    opens there."""
    n, found = rule.readings or 1, []
    low: list[Fix] = []
    good: list[Fix] = []
    current: Fix | None = None
    last: Fix | None = None

    def details(start: Fix, end: Fix) -> dict[str, Any]:
        return {"below_v": rule.below_v, "readings": n, "volts": start.volts, "last_volts": end.volts}

    for f in (f for f in fixes if f.volts is not None):
        if f.volts < rule.below_v:
            good, last = [], f
            low.append(f)
            if current is None and len(low) == n:
                current = low[0]
        else:
            low = []
            if current is not None:
                good.append(f)
                if len(good) == n:
                    found.append(Episode(current.ts, current, good[0].ts, f"battery back above {rule.below_v:g} V",
                                         details(current, last)))
                    current, good = None, []
    if current is not None:
        found.append(Episode(current.ts, current, details=details(current, last)))
    return found


@dataclass
class Cluster:
    fixes: list[Fix]  # in time order
    lon: float  # the centroid: the mean of its fixes' coordinates
    lat: float
    visits: int = 1  # separate stays: runs of the animal's consecutive fixes that fall in this cluster
    hours: list[float] = field(default_factory=lambda: [0.0])  # time on site as of each of its fixes

    @property
    def last(self) -> Fix:
        return self.fixes[-1]


def find_clusters(fixes: list[Fix], radius_m: float, window: timedelta) -> list[Cluster]:
    """Sequential clustering, as in GPSeqClus (Clapp et al. 2021, doi:10.1111/2041-210X.13572). In time order, a fix
    joins the nearest cluster whose centroid is within radius_m and whose last fix is no more than `window` earlier,
    else it starts a new cluster; the centroid moves with each fix that joins. Time on site adds up the intervals
    between consecutive fixes of the animal that both fall in the cluster, so a trip away and back adds a visit, not
    hours. Every fix lands in exactly one cluster (most hold a single fix; the caller keeps those with enough). A
    fix's cluster depends only on earlier fixes, so later data never changes what was found before it."""
    found: list[Cluster] = []
    live: list[Cluster] = []
    prev: Cluster | None = None
    for f in fixes:
        live = [c for c in live if f.ts - c.last.ts <= window]
        near = [(haversine_m((c.lon, c.lat), (f.lon, f.lat)), n, c) for n, c in enumerate(live)]
        near = [x for x in near if x[0] <= radius_m]
        if near:
            c = min(near, key=lambda x: x[:2])[2]  # the nearest; the oldest on a tie
            if c is prev:
                c.hours.append(c.hours[-1] + (f.ts - c.last.ts) / timedelta(hours=1))
            else:
                c.visits += 1
                c.hours.append(c.hours[-1])
            c.fixes.append(f)
            k = len(c.fixes)
            c.lon, c.lat = c.lon + (f.lon - c.lon) / k, c.lat + (f.lat - c.lat) / k
        else:
            c = Cluster([f], f.lon, f.lat)
            found.append(c)
            live.append(c)
        prev = c
    return found


def _cluster(rule: AlertRule, d: Deployment, fixes: list[Fix], now: datetime) -> list[Episode]:
    """A cluster of at least min_fixes GPS fixes with at least min_hours on site (find_clusters). The episode opens
    at the cluster's first fix, is confirmed once it is big enough, and closes window_hours after its last fix if
    the animal has not come back by now. Its position is the centroid, kept with the first fix's uid and time."""
    window, found = timedelta(hours=rule.window_hours), []
    min_fixes, min_hours = rule.min_fixes or CLUSTER_MIN_FIXES, rule.min_hours or 0.0
    for c in find_clusters([f for f in fixes if f.sensor == "gps"], rule.radius_m, window):
        k = next((k for k in range(min_fixes - 1, len(c.fixes)) if c.hours[k] >= min_hours), None)
        if k is None:
            continue
        first = c.fixes[0]
        details = {"radius_m": rule.radius_m, "window_hours": rule.window_hours, "fixes": len(c.fixes),
                   "visits": c.visits, "hours": round(c.hours[-1], 2), "last_fix": iso_z(c.last.ts),
                   "confirmed_at": iso_z(c.fixes[k].ts)}
        at = Fix(first.uid, first.ts, c.lon, c.lat, sensor=first.sensor)
        end = c.last.ts + window
        if end < now and (d.deploy_off is None or end < d.deploy_off):
            found.append(Episode(first.ts, at, end, f"no return within {rule.window_hours:g} h", details))
        else:  # still live, or the deployment ended first (closed by _ended)
            found.append(Episode(first.ts, at, details=details))
    return found


def _fire(rule: AlertRule, d: Deployment, fixes: list[Fix], now: datetime) -> list[Episode]:
    """A fix within distance_km of a fire detected no more than `hours` before or after it, or under a plume at least
    as dense as `smoke` (drawn from imagery no more than `hours` before or after). Like an "enter" geofence: opens at
    the first such fix and closes at the next fix with neither. The details give what the opening fix was near, and
    the closest any fix of the episode came to a fire."""
    found, run = [], []

    def details(run: list[Fix]) -> dict[str, Any]:
        e = run[0].exposure
        out: dict[str, Any] = {k: v for k, v in (("distance_km", rule.distance_km), ("smoke", rule.smoke),
                                                 ("hours", rule.hours)) if v is not None}
        if e.fire_km is not None:
            out.update(fire_km=round(e.fire_km, 2), fire_at=iso_z(e.fire_ts), frp=e.frp, satellite=e.satellite,
                       fires=e.fires)
        if e.smoke:
            out.update(smoke_density=e.smoke, smoke_from=iso_z(e.smoke_start), smoke_to=iso_z(e.smoke_end))
        near = [f.exposure.fire_km for f in run if f.exposure.fire_km is not None]
        if near:
            out["closest_km"] = round(min(near), 2)
        out["fixes"] = len(run)
        return out

    reason = " and ".join(filter(None, [rule.distance_km and f"no fire within {rule.distance_km:g} km",
                                        rule.smoke and "out of the smoke"]))
    for f in fixes:
        if f.exposure is not None:
            run.append(f)
        elif run:
            found.append(Episode(run[0].ts, run[0], f.ts, reason, details(run)))
            run = []
    if run:
        found.append(Episode(run[0].ts, run[0], details=details(run)))
    return found


def _heat(rule: AlertRule, d: Deployment, fixes: list[Fix], now: datetime) -> list[Episode]:
    """The air temperature at the animal's fixes above above_c (only in `months`, if given) for at least `hours`. Opens
    at the first fix of the run, is confirmed once the run is long enough, and closes at the next fix at or below the
    threshold, or in a month the rule leaves out. Fixes with no temperature looked up yet are skipped."""
    hours, found, run = timedelta(hours=rule.hours or 0), [], []

    def season(f: Fix) -> bool:
        return not rule.months or f.ts.astimezone(timezone.utc).month in rule.months

    def episode(run: list[Fix], end: Fix | None) -> None:
        confirmed = next((f for f in run if f.ts - run[0].ts >= hours), None)
        if confirmed is None:
            return
        details = {"above_c": rule.above_c, "hours": rule.hours or 0, "temp_c": run[0].temp_c,
                   "max_c": max(f.temp_c for f in run), "hours_above": round((run[-1].ts - run[0].ts) / H1, 2),
                   "fixes": len(run), "confirmed_at": iso_z(confirmed.ts)}
        if rule.months:
            details["months"] = list(rule.months)
        if end is None:
            found.append(Episode(run[0].ts, run[0], details=details))
        else:
            why = f"back to {rule.above_c:g} °C or below" if season(end) else "outside the rule's months"
            found.append(Episode(run[0].ts, run[0], end.ts, why, details))

    for f in (f for f in fixes if f.temp_c is not None):
        if f.temp_c > rule.above_c and season(f):
            run.append(f)
        elif run:
            episode(run, f)
            run = []
    if run:
        episode(run, None)
    return found


H1 = timedelta(hours=1)
RULES: dict[str, Callable[[AlertRule, Deployment, list[Fix], datetime], list[Episode]]] = {
    "silence": _silence, "geofence": _geofence, "stationary": _stationary, "battery": _battery,
    "cluster": _cluster, "fire": _fire, "heat": _heat}
# Rules about the tag rather than where the animal is: a QC-flagged position says nothing against them.
COUNTS_FLAGGED = {"silence", "battery"}


def episodes(rule: AlertRule, d: Deployment, fixes: Iterable[Fix], now: datetime) -> list[Episode]:
    """Every episode of `rule` on deployment `d`, as of `now`. Uses the deployment's fixes inside its window and no
    later than now (unflagged ones only, except for silence), in time order (uid breaks ties, so the result never
    depends on input order)."""
    if not rule.applies(d) or d.deploy_on > now:
        return []
    flagged_ok = rule.kind in COUNTS_FLAGGED
    usable = sorted((f for f in fixes if (flagged_ok or not f.flagged) and d.contains(f.ts) and f.ts <= now),
                    key=lambda f: (f.ts, f.uid))
    return [_ended(e, d, now) for e in RULES[rule.kind](rule, d, usable, now)]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --- storage -------------------------------------------------------------------------------------------------------

# Every movement fix of the study, with the geofence rules whose area covers it. Point-in-polygon is PostGIS
# ST_Covers on geometry (lon/lat as a plane), not on geography: a fix on the boundary counts as inside, exactly
# (geography's spherical tests can put an edge point either way), the edges are the straight lines the map draws
# between vertices at the scale of a lease area or a closure, and a team's areas are small enough that great-circle
# edges would differ by metres. Areas crossing the antimeridian are not supported.
FIXES_SQL = """
select e.uid, e.deployment_uid, e.ts, ST_X(e.geom) as lon, ST_Y(e.geom) as lat, e.sensor_type as sensor,
       cardinality(e.qc_flags) > 0 as flagged, (r.payload #>> '{row,extras,main_v}')::float8 as volts,
       array(select r.rule_id from ops.alert_rule r
             where r.study_uid = e.study_uid and r.area is not null and ST_Covers(r.area, e.geom)) as inside,
       t.temp_c
from canonical.event e
left join raw.record r on r.source = 'team' and r.kind = 'fix' and r.source_key = e.source_record_id
left join env.fix_temperature t on t.event_uid = e.uid and t.ts = e.ts
where e.study_uid = %s and e.sensor_type not in ('acoustic', 'deployment')
"""
# The fixes of the study near a fire or under smoke, for one fire rule: the nearest detection of at least
# min_confidence within `metres` and `hours` (distance on the spheroid; ties to the earlier detection), with how many
# there were, and the densest plume at least `smoke` over the fix (point in polygon as for geofences) from imagery
# within `hours`. A rule without a distance or a smoke density skips that half (its parameter is null).
EXPOSURE_SQL = """
select e.uid, f.m / 1000 as fire_km, f.ts as fire_ts, f.frp, f.satellite, f.n as fires,
       s.density as smoke, s.start_ts as smoke_start, s.end_ts as smoke_end
from canonical.event e
left join lateral (
  select x.ts, x.frp, x.satellite, ST_Distance(x.geom::geography, e.geom::geography) as m, count(*) over () as n
  from env.fire x
  where %(metres)s::float8 is not null and x.ts between e.ts - %(hours)s and e.ts + %(hours)s
    and array_position(%(levels)s::text[], x.confidence) >= %(confidence)s
    and ST_DWithin(x.geom::geography, e.geom::geography, %(metres)s::float8)
  order by m, x.ts, x.uid
  limit 1
) f on true
left join lateral (
  select p.density, p.start_ts, p.end_ts
  from env.smoke p
  where %(smoke)s::int is not null and array_position(%(densities)s::text[], p.density) >= %(smoke)s::int
    and e.ts between p.start_ts - %(hours)s and p.end_ts + %(hours)s and ST_Covers(p.geom, e.geom)
  order by array_position(%(densities)s::text[], p.density) desc, p.start_ts, p.uid
  limit 1
) s on true
where e.study_uid = %(study)s and e.sensor_type not in ('acoustic', 'deployment')
  and (f.m is not null or s.density is not null)
"""
UPSERT_RULE = """
insert into ops.alert_rule (study_uid, rule_id, kind, name, severity, settings, area, area_name)
values (%s, %s, %s, %s, %s, %s, ST_GeomFromText(%s, 4326), %s)
on conflict (study_uid, rule_id) do update set kind = excluded.kind, name = excluded.name,
  severity = excluded.severity, settings = excluded.settings, area = excluded.area, area_name = excluded.area_name,
  updated_at = now()
"""


def _utc(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def message(rule: AlertRule, d: Deployment, ep: Episode) -> str:
    if rule.kind == "silence":
        since = f"last fix {_utc(ep.fix.ts)}" if ep.fix else f"none since the deployment on {_utc(d.deploy_on)}"
        return f"{d.animal}: no fix for more than {rule.hours:g} h ({since})"
    if rule.kind == "geofence":
        area = rule.area_name or rule.name
        return f"{d.animal} entered {area}" if rule.on == "enter" else f"{d.animal} left {area}"
    if rule.kind == "battery":
        return (f"{d.animal}: tag battery at {ep.fix.volts:.2f} V, under {rule.below_v:g} V for {rule.readings} "
                "readings in a row")
    if rule.kind == "cluster":
        n, visits = ep.details["visits"], "visit" if ep.details["visits"] == 1 else "visits"
        return (f"{d.animal}: a cluster of {ep.details['fixes']} fixes within {rule.radius_m:g} m, "
                f"{ep.details['hours']:g} h on site over {n} {visits}")
    if rule.kind == "fire":
        e, parts = ep.fix.exposure, []
        if e.fire_km is not None:
            power = f", {e.frp:g} MW" if e.frp is not None else ""
            parts.append(f"{e.fire_km:.1f} km from a fire detected {_utc(e.fire_ts)} ({e.satellite}{power})")
        if e.smoke:
            parts.append(f"under {e.smoke} smoke (NOAA HMS, {_utc(e.smoke_start)} to {_utc(e.smoke_end)})")
        return f"{d.animal}: {' and '.join(parts)}"
    if rule.kind == "heat":
        x = ep.details
        return (f"{d.animal}: air temperature above {rule.above_c:g} °C at its fixes for {x['hours_above']:g} h "
                f"(up to {x['max_c']:.1f} °C)")
    return (f"{d.animal} has stayed within {rule.radius_m:g} m for {rule.hours:g} h or more (possible mortality or "
            "a shed tag)")


def _columns(rule: AlertRule, d: Deployment, ep: Episode) -> dict[str, Any]:
    f = ep.fix
    return {"kind": rule.kind, "closed_at": ep.closed_at, "close_reason": ep.close_reason,
            "event_uid": f.uid if f else None, "fix_ts": f.ts if f else None, "lon": f.lon if f else None,
            "lat": f.lat if f else None, "message": message(rule, d, ep), "severity": rule.severity,
            "details": ep.details}


def _sync_rules(conn: psycopg.Connection, team: Team, study_uid: str) -> set[str]:
    """Store the team's rules (their areas are what the map draws); drop rules the file no longer has, with their
    alerts. Returns the ids of rules that are new or whose settings changed."""
    stored = {r["rule_id"]: r["settings"] for r in conn.execute(
        "select rule_id, settings from ops.alert_rule where study_uid = %s", (study_uid,))}
    conn.execute("delete from ops.alert_rule where study_uid = %s and rule_id <> all(%s)",
                 (study_uid, [r.id for r in team.alerts]))
    fresh = set()
    for rule in team.alerts:
        settings = rule.settings()
        if stored.get(rule.id) != settings:
            fresh.add(rule.id)
            conn.execute(UPSERT_RULE, (study_uid, rule.id, rule.kind, rule.name, rule.severity, Jsonb(settings),
                                       rule.area_wkt, rule.area_name))
    bad = conn.execute("select rule_id, ST_IsValidReason(area) as why from ops.alert_rule where study_uid = %s "
                       "and area is not null and not ST_IsValid(area) order by rule_id", (study_uid,)).fetchone()
    if bad:
        raise AlertError(f"alert {bad['rule_id']}: the area is not a valid polygon: {bad['why']} (a ring that crosses "
                         "itself, or polygons that overlap)")
    return fresh


def _exposures(conn: psycopg.Connection, rule: AlertRule, study_uid: str) -> dict[str, Exposure]:
    """{fix uid: Exposure} for the study's fixes that count for this fire rule."""
    params = {"study": study_uid, "hours": timedelta(hours=rule.hours),
              "metres": rule.distance_km * 1000 if rule.distance_km else None,
              "levels": list(CONFIDENCES), "confidence": CONFIDENCES.index(rule.min_confidence or "nominal") + 1,
              "densities": list(SMOKE_DENSITIES),
              "smoke": SMOKE_DENSITIES.index(rule.smoke) + 1 if rule.smoke else None}
    return {r["uid"]: Exposure(r["fire_km"], r["fire_ts"], r["frp"], r["satellite"], r["fires"] or 0, r["smoke"],
                               r["smoke_start"], r["smoke_end"]) for r in conn.execute(EXPOSURE_SQL, params)}


def _found(conn: psycopg.Connection, team: Team, study_uid: str, now: datetime
           ) -> dict[tuple[str, str, datetime], tuple[AlertRule, Deployment, Episode]]:
    by_dep: dict[str, list[dict]] = {}
    for r in conn.execute(FIXES_SQL, (study_uid,)):
        by_dep.setdefault(r["deployment_uid"], []).append(r)
    found = {}
    for rule in team.alerts:
        near = _exposures(conn, rule, study_uid) if rule.kind == "fire" else {}
        for d in team.deployments:
            uid = deployment_uid(team.key(d))
            fixes = [Fix(r["uid"], r["ts"], r["lon"], r["lat"], rule.id in r["inside"], r["flagged"], r["volts"],
                         r["sensor"], near.get(r["uid"]), r["temp_c"]) for r in by_dep.get(uid, ())]
            for ep in episodes(rule, d, fixes, now):
                found[(rule.id, uid, ep.opened_at)] = (rule, d, ep)
    return found


# Rules whose episodes can start earlier or later as data arrives after them: a detection or plume seen after a fix
# (fire rules look `hours` either side), a temperature looked up late (heat). Their episode keeps its alert when its
# opening moves, rather than being deleted (its closing never sent) and opened again under a new id.
MOVING_START = {"fire", "heat"}


def _same_episode(unmatched: dict[tuple[str, str, datetime], dict[str, Any]], key: tuple[str, str, datetime],
                  ep: Episode) -> dict[str, Any] | None:
    """The stored alert of the same rule and deployment, no longer found as it was, whose time span overlaps ep's
    (the earliest, if several do)."""
    forever = datetime.max.replace(tzinfo=timezone.utc)
    overlapping = [r for (rule_id, dep, _), r in unmatched.items() if (rule_id, dep) == key[:2]
                   and r["opened_at"] < (ep.closed_at or forever) and ep.opened_at < (r["closed_at"] or forever)]
    return min(overlapping, key=lambda r: (r["opened_at"], r["id"]), default=None)


def evaluate(conn: psycopg.Connection, team: Team, now: datetime | None = None, *, live: bool = False,
             pending_after: datetime | None = None) -> list[dict[str, Any]]:
    """Compute every episode of the team's rules as of `now` (default: the current time), store them, delete stored
    episodes that no longer follow from the data or the team file, and return the transitions since the last
    evaluation: episodes newly opened, newly closed (both, for one that did both in between), in time order.

    Historical episodes are never notified. A transition is sent only when it happens during a live run (`watch`,
    or `animalcentral alerts --notify`: live=True); any other evaluation (`alerts`, `alerts --rebuild`) records its
    transitions as dealt with (the notified_* columns are set, nothing is sent). Even a live run is silent for a rule
    evaluated for the first time, or whose settings changed: the first evaluation of a team, or a rule added to a
    team with months of data, would otherwise announce every past episode. A transition left unsent (the webhook was
    down) stays pending until a later notify() succeeds; a non-live evaluation does not clear it. `pending_after`
    narrows "dealt with" for a non-live evaluation to transitions before it: later ones are left for the next live run
    to send (`animalcentral environment` loads recent data too, which must not silence today's fire).

    Committed before returning. Raises AlertError for a geofence area PostGIS finds invalid."""
    now = now or utcnow()
    study_uid = f"team:{team.id}"
    fresh = _sync_rules(conn, team, study_uid)
    found = _found(conn, team, study_uid, now)
    stored = {(r["rule_id"], r["deployment_uid"], r["opened_at"]): r for r in conn.execute(
        "select * from ops.alert where study_uid = %s", (study_uid,))}
    unmatched = {k: r for k, r in stored.items() if k not in found}
    stamp, changes = utcnow(), []  # changes: (alert id, "opened" | "closed")

    def silent(rule: AlertRule, at: datetime) -> bool:
        if live or rule.id in fresh:
            return rule.id in fresh
        return pending_after is None or at < pending_after

    for key in sorted(found, key=lambda k: (k[2], k[0], k[1])):  # time order, so ids follow it on a rebuild
        rule, d, ep = found[key]
        cols = _columns(rule, d, ep)
        old = stored.get(key)
        if old is None and rule.kind in MOVING_START:
            old = _same_episode(unmatched, key, ep)
            if old is not None:  # the same alert, opening earlier or later: keep it, and what was sent of it
                del unmatched[(old["rule_id"], old["deployment_uid"], old["opened_at"])]
                cols["opened_at"] = key[2]
        if old is None:
            cols.update(notified_open_at=stamp if silent(rule, ep.opened_at) else None,
                        notified_close_at=stamp if ep.closed_at and silent(rule, ep.closed_at) else None)
            names = ["study_uid", "rule_id", "deployment_uid", "opened_at", *cols]
            values = [study_uid, *key, *(Jsonb(v) if k == "details" else v for k, v in cols.items())]
            alert_id = conn.execute(f"insert into ops.alert ({', '.join(names)}) values "
                                    f"({', '.join(['%s'] * len(names))}) returning id", values).fetchone()["id"]
            changes.append((alert_id, "opened"))
            if ep.closed_at:
                changes.append((alert_id, "closed"))
            continue
        updates = {k: v for k, v in cols.items() if old[k] != v}
        if old["closed_at"] is None and ep.closed_at is not None:
            changes.append((old["id"], "closed"))
            # an opening still waiting to be sent takes its closing with it, so no receiver hears only half
            updates["notified_close_at"] = stamp if silent(rule, ep.closed_at) and old["notified_open_at"] else None
        elif old["closed_at"] is not None and ep.closed_at is None:  # its closing fix was flagged or removed
            updates["notified_close_at"] = None
        if updates:
            conn.execute(f"update ops.alert set {', '.join(f'{k} = %s' for k in updates)} where id = %s",
                         [*(Jsonb(v) if k == "details" else v for k, v in updates.items()), old["id"]])
    stale = [r["id"] for r in unmatched.values()]
    conn.execute("delete from ops.alert where id = any(%s)", (stale,))
    conn.commit()
    return transitions(conn, team, changes)


def rebuild(conn: psycopg.Connection, team: Team, now: datetime | None = None) -> list[dict[str, Any]]:
    """Drop the team's alerts and compute them again from its whole history, silently (`alerts --rebuild`). Alert
    ids change, so map links sent earlier stop working."""
    conn.execute("delete from ops.alert where study_uid = %s", (f"team:{team.id}",))
    return evaluate(conn, team, now)


def _transition(row: dict[str, Any], event: str, team: Team) -> dict[str, Any]:
    """Everything a receiver needs about one alert opening or closing. `id` is unique per alert and transition, so
    a receiver can drop a repeat (a retried POST, a transition re-sent after another notifier failed)."""
    deps = {deployment_uid(team.key(d)): d for d in team.deployments}
    rules = {r.id: r for r in team.alerts}
    d, rule = deps.get(row["deployment_uid"]), rules.get(row["rule_id"])
    base = team.notify.get("map_url", DEFAULT_MAP_URL)
    position = None
    if row["lon"] is not None:
        position = {"lon": row["lon"], "lat": row["lat"], "ts": iso_z(row["fix_ts"]), "event_uid": row["event_uid"]}
    return {
        "id": f"{row['id']}:{event}", "transition": event, "alert_id": row["id"], "kind": row["kind"],
        "rule": row["rule_id"], "rule_name": rule.name if rule else row["rule_id"], "severity": row["severity"],
        "study": team.id, "animal": d.animal if d else None, "species": d.species if d else None,
        "tag": d.tag if d else None, "vendor": d.vendor if d else None, "deployment": row["deployment_uid"],
        "opened_at": iso_z(row["opened_at"]), "closed_at": iso_z(row["closed_at"]) if row["closed_at"] else None,
        "close_reason": row["close_reason"], "position": position, "message": row["message"],
        "details": row["details"], "url": f"{base.rstrip('/')}/#alert={row['id']}",
    }


def transitions(conn: psycopg.Connection, team: Team, changes: list[tuple[int, str]]) -> list[dict[str, Any]]:
    rows = {r["id"]: r for r in conn.execute("select * from ops.alert where id = any(%s)",
                                             ([i for i, _ in changes],))}
    return [_transition(rows[i], event, team) for i, event in changes if i in rows]


def open_alerts(conn: psycopg.Connection, team: Team) -> list[dict[str, Any]]:
    """The team's open alerts, oldest first, in the transition shape."""
    rows = conn.execute("select * from ops.alert where study_uid = %s and closed_at is null order by opened_at, id",
                        (f"team:{team.id}",)).fetchall()
    return [_transition(r, "open", team) for r in rows]


PENDING_SQL = """
select * from ops.alert
where study_uid = %s and (notified_open_at is null or (closed_at is not null and notified_close_at is null))
"""


def pending(conn: psycopg.Connection, team: Team) -> list[dict[str, Any]]:
    """Transitions still to be sent, in time order (an alert's opening before its closing)."""
    out = []
    for r in conn.execute(PENDING_SQL, (f"team:{team.id}",)):
        if r["notified_open_at"] is None:
            out.append((r["opened_at"], r["id"], 0, r, "opened"))
        if r["closed_at"] is not None and r["notified_close_at"] is None:
            out.append((r["closed_at"], r["id"], 1, r, "closed"))
    out.sort(key=lambda x: x[:3])
    return [_transition(r, event, team) for *_, r, event in out]


# --- notifiers -----------------------------------------------------------------------------------------------------

class Notifier(Protocol):
    """Receives transitions (the dicts built by _transition). send() raises on failure; the transition then stays
    pending and is sent again on the next notify()."""

    def send(self, transition: dict[str, Any]) -> None: ...


class LogNotifier:
    """One line per transition, on `echo` (the console in `watch` and `alerts --notify`)."""

    def __init__(self, echo: Callable[[str], Any] = print):
        self.echo = echo

    def send(self, transition: dict[str, Any]) -> None:
        t = transition
        self.echo(f"alert {t['transition']} [{t['severity']}] {t['message']} {t['url']}")


class WebhookNotifier:
    """POSTs each transition as JSON to the team's webhook_url. Retries come from the shared Http client, so a
    receiver can see a transition twice (a POST that timed out after it arrived): `id` in the payload tells repeats
    apart. Errors name the host only: the path of a webhook URL is often its secret."""

    def __init__(self, url: str, http: Http | None = None):
        self.url = url
        self.http = http or Http(retries=2, timeout=15)  # at most 3 tries, ~3 s of backoff, per transition
        parts = urlsplit(url)
        self.shown = f"{parts.scheme}://{parts.netloc}/..."

    def send(self, transition: dict[str, Any]) -> None:
        try:
            self.http.post(self.url, json=transition)
        except HttpError as exc:
            why = f"HTTP {exc.status}" if exc.status else "no answer (connection failed or timed out)"
            raise AlertError(f"webhook {self.shown}: {why}") from None

    def close(self) -> None:
        self.http.close()


def notifiers(team: Team, env: dict[str, str] | None = None, echo: Callable[[str], Any] = print) -> list[Notifier]:
    """The log, plus the webhook when the team file has one ([notify] webhook_url, or webhook_url_env naming an
    environment variable that holds it)."""
    env = os.environ if env is None else env
    found: list[Notifier] = [LogNotifier(echo)]
    url = team.notify.get("webhook_url")
    if name := team.notify.get("webhook_url_env"):
        url = env.get(name)
        if not url:
            raise AlertError(f"[notify] webhook_url_env: set {name} in the environment (the webhook URL)")
    if url:
        found.append(WebhookNotifier(url))
    return found


def notify(conn: psycopg.Connection, team: Team, to: list[Notifier]) -> tuple[int, str | None]:
    """Send every pending transition to every notifier, oldest first, marking each as sent (and committing) once all
    notifiers took it. The first failure ends the pass: what is left, including that transition, stays pending for
    the next one, so a receiver that is down costs one timeout per cycle and still gets everything in order.
    Returns (transitions sent, the failure or None)."""
    sent = 0
    for t in pending(conn, team):
        try:
            for n in to:
                n.send(t)
        except Exception as exc:  # any notifier, any failure: the transition must not be lost
            log.warning("alert %s not sent: %s", t["id"], exc)
            return sent, str(exc)
        column = "notified_open_at" if t["transition"] == "opened" else "notified_close_at"
        conn.execute(f"update ops.alert set {column} = now() where id = %s", (t["alert_id"],))
        conn.commit()
        sent += 1
    return sent, None


def run_live(conn: psycopg.Connection, team: Team, now: datetime | None = None, env: dict[str, str] | None = None,
             echo: Callable[[str], Any] = print) -> list[dict[str, Any]]:
    """A live run (watch's alerts step, `alerts --notify`): evaluate, then send what is pending. Returns the
    transitions; raises AlertError if any could not be sent (they are sent on the next live run)."""
    found = evaluate(conn, team, now, live=True)
    to = notifiers(team, env, echo)
    try:
        waiting = len(pending(conn, team))
        sent, error = notify(conn, team, to)
    finally:
        for n in to:
            if close := getattr(n, "close", None):  # notifiers that hold a connection (the webhook)
                close()
    if error:
        raise AlertError(f"{sent} of {waiting} transitions sent; the rest are sent next time: {error}")
    return found
