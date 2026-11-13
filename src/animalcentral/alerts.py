"""Alerts (design §5): episodes computed from each deployment's history by the team file's [[alert]] rules.

An episode opens and may close. It is computed per rule and deployment from that deployment's own fixes inside its
deployment window, with QC-flagged fixes (and fixes after `now`) left out, so the same data always gives the same
episodes. Team data is small, so this runs in Python over every fix each time.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from animalcentral.team import AlertRule, Deployment, iso_z

EARTH_M = 6_371_008.8  # mean Earth radius (IUGG)
MIN_STATIONARY_FIXES = 3  # two Argos fixes can agree by chance; three over `hours` rarely do


@dataclass(frozen=True)
class Fix:
    uid: str
    ts: datetime
    lon: float
    lat: float
    inside: bool = False  # geofence rules: the fix lies in the rule's area (PostGIS decides, see evaluate)
    flagged: bool = False  # carries QC flags: never used by a rule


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


RULES: dict[str, Callable[[AlertRule, Deployment, list[Fix], datetime], list[Episode]]] = {
    "silence": _silence, "geofence": _geofence, "stationary": _stationary}


def episodes(rule: AlertRule, d: Deployment, fixes: Iterable[Fix], now: datetime) -> list[Episode]:
    """Every episode of `rule` on deployment `d`, as of `now`. Uses the deployment's unflagged fixes inside its
    window and no later than now, in time order (uid breaks ties, so the result never depends on input order)."""
    if not rule.applies(d) or d.deploy_on > now:
        return []
    usable = sorted((f for f in fixes if not f.flagged and d.contains(f.ts) and f.ts <= now),
                    key=lambda f: (f.ts, f.uid))
    return [_ended(e, d, now) for e in RULES[rule.kind](rule, d, usable, now)]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
