"""Writes the synthetic demo team: demo/team.toml, one file per vendor format, and demo/README.md.

    uv run python scripts/make_demo.py               # writes demo/
    uv run animalcentral import demo/team.toml demo/

Every animal, tag and position here is made up by a seeded random generator, so each run writes the same bytes
(tests/test_demo.py regenerates the files and compares them). The animals move at speeds their species manage, and
Argos positions get noise that fits their location class, so QC flags what it would flag in real data (mostly
classes B and Z) and nothing else. The file layouts follow docs/vendor-formats.md. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import math
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

UTC = timezone.utc
SEED = 20240603
STUDY_ID = "demo-carolina"
EARTH_M = 6_371_008.8
# Approximate outline of the Kitty Hawk wind energy area off Corolla, NC (about 44 km offshore, ~500 km2).
# Hand-drawn for the demo: not the official BOEM lease boundary.
WEA_RING = [(-75.34, 36.2), (-75.1, 36.17), (-75.07, 36.4), (-75.31, 36.43), (-75.34, 36.2)]
WEA_WKT = "POLYGON((" + ",".join(f"{x:g} {y:g}" for x, y in WEA_RING) + "))"
WEA_FILE = "kitty-hawk-wea-approx.geojson"
WEA_NOTE = ("APPROXIMATE outline, hand-drawn for the animalcentral demo. It is not the official BOEM lease boundary: "
            "do not use it for anything real.")
# One-sigma Argos error per axis (m), by location class: the order of magnitude field calibrations report.
ARGOS_SD = {"3": 250, "2": 500, "1": 1000, "0": 2500, "A": 2500, "B": 5000, "Z": 15000}
MESSAGES = {"3": (4, 9), "2": (4, 7), "1": (4, 6), "0": (4, 5), "A": (3, 3), "B": (1, 2), "Z": (1, 2)}
SATELLITES = ["NK", "NN", "NP", "MA", "MB", "MC", "SR"]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def move(lon: float, lat: float, east_m: float, north_m: float) -> tuple[float, float]:
    return (lon + math.degrees(east_m / (EARTH_M * math.cos(math.radians(lat)))),
            lat + math.degrees(north_m / EARTH_M))


def distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    (x1, y1), (x2, y2) = map(lambda p: (math.radians(p[0]), math.radians(p[1])), (a, b))
    h = math.sin((y2 - y1) / 2) ** 2 + math.cos(y1) * math.cos(y2) * math.sin((x2 - x1) / 2) ** 2
    return 2 * EARTH_M * math.asin(math.sqrt(h))


def along(waypoints: list[tuple[datetime, float, float]], when: datetime) -> tuple[float, float]:
    """Position on a timed waypoint path, linear between waypoints, held at either end."""
    if when <= waypoints[0][0]:
        return waypoints[0][1:]
    for (t0, x0, y0), (t1, x1, y1) in zip(waypoints, waypoints[1:]):
        if when <= t1:
            f = (when - t0) / (t1 - t0)
            return x0 + f * (x1 - x0), y0 + f * (y1 - y0)
    return waypoints[-1][1:]


class Meander:
    """An Ornstein-Uhlenbeck wander (metres east, north) around a path, so tracks are not straight lines. Ask for
    times in increasing order."""

    def __init__(self, rng: random.Random, sigma_m: float, tau_h: float):
        self.rng, self.sigma, self.tau = rng, sigma_m, tau_h * 3600
        self.east = self.north = 0.0
        self.when: datetime | None = None

    def at(self, when: datetime) -> tuple[float, float]:
        if self.when is not None and when <= self.when:  # an earlier time: the current offset is close enough
            return self.east, self.north
        if self.when is not None:
            decay = math.exp(-(when - self.when).total_seconds() / self.tau)
            spread = self.sigma * math.sqrt(1 - decay * decay)
            self.east = self.east * decay + self.rng.gauss(0, spread)
            self.north = self.north * decay + self.rng.gauss(0, spread)
        self.when = when
        return self.east, self.north


def noisy(rng: random.Random, lon: float, lat: float, sd: float) -> tuple[float, float]:
    return move(lon, lat, rng.gauss(0, sd), rng.gauss(0, sd))


def pick(rng: random.Random, weights: dict[str, int]) -> str:
    return rng.choices(list(weights), weights=list(weights.values()))[0]


def ellipse(rng: random.Random, lc: str) -> tuple[float, float, float, float]:
    """(error radius, semi-major, semi-minor, orientation) for a Kalman-filtered Argos location."""
    radius = ARGOS_SD[lc] * rng.uniform(0.7, 1.4)
    major = radius * rng.uniform(1.8, 4.0)
    return radius, major, radius * radius / major, rng.uniform(0, 180)


def day_times(rng: random.Random, day: datetime, n: int) -> list[datetime]:
    return sorted(day + timedelta(seconds=rng.randrange(86_400)) for _ in range(n))


class Spacer:
    """Keeps a tag's fixes at least min_gap apart, across days too. Two fixes seconds apart with kilometres of Argos
    noise between them would imply an impossible speed, which real tags rarely produce (a satellite pass gives one
    location)."""

    def __init__(self, min_gap_s: int):
        self.gap, self.last = timedelta(seconds=min_gap_s), None

    def ok(self, t: datetime) -> bool:
        if self.last is not None and t - self.last < self.gap:
            return False
        self.last = t
        return True


# --- Wildlife Computers: three loggerhead turtles with SPOT tags (Locations.csv) -----------------------------

@dataclass
class Turtle:
    ptt: str
    deploy_id: str
    animal: str
    deploy_on: datetime
    deploy_off: datetime
    last_tx: datetime  # the tag's last transmission
    waypoints: list[tuple[datetime, float, float]]
    still: tuple[datetime, datetime, float, float] | None = None  # stays put: (from, to, lon, lat)
    note: str = ""


TURTLE_LC = {"3": 4, "2": 7, "1": 10, "0": 9, "A": 26, "B": 39, "Z": 5}
TURTLES = [
    Turtle("235617", "LH2024_01", "LH-01", at("2024-06-03 13:20"), at("2024-11-01 00:00"), at("2024-10-31 23:00"), [
        (at("2024-06-03 13:20"), -75.30, 35.12), (at("2024-07-01 00:00"), -75.15, 35.55),
        (at("2024-08-01 00:00"), -75.40, 35.95), (at("2024-08-10 12:00"), -75.30, 35.98),
        (at("2024-08-12 00:00"), -75.24, 36.15), (at("2024-08-12 12:00"), -75.22, 36.27),
        (at("2024-08-17 18:00"), -75.16, 36.32), (at("2024-08-18 12:00"), -74.97, 36.36),
        (at("2024-08-24 00:00"), -74.85, 36.45),
        (at("2024-09-20 00:00"), -74.95, 35.90), (at("2024-10-15 00:00"), -75.30, 35.25),
        (at("2024-10-31 23:00"), -75.45, 35.05)],
        note="Forages off Cape Hatteras, then moves north and spends about a week (12-18 August) inside the "
             "approximate Kitty Hawk wind energy area before leaving to the east and heading back south."),
    Turtle("235618", "LH2024_02", "LH-02", at("2024-06-05 15:05"), at("2024-11-30 00:00"), at("2024-09-14 06:40"), [
        (at("2024-06-05 15:05"), -76.35, 34.45), (at("2024-07-10 00:00"), -76.10, 34.30),
        (at("2024-08-15 00:00"), -75.75, 34.75), (at("2024-09-14 06:40"), -75.50, 34.95)],
        note="Ranges from Cape Lookout towards Cape Hatteras. Its tag goes silent on 14 September: no "
             "transmissions after 06:40 UTC, while the deployment runs to 30 November."),
    Turtle("235619", "LH2024_03", "LH-03", at("2024-06-08 12:40"), at("2024-11-01 00:00"), at("2024-10-31 23:00"), [
        (at("2024-06-08 12:40"), -75.40, 35.65), (at("2024-07-15 00:00"), -75.30, 35.75),
        (at("2024-08-20 06:00"), -75.48, 35.88), (at("2024-08-27 06:00"), -75.48, 35.88),
        (at("2024-09-25 00:00"), -75.20, 35.45), (at("2024-10-31 23:00"), -75.55, 34.95)],
        still=(at("2024-08-20 06:00"), at("2024-08-27 06:00"), -75.48, 35.88),
        note="Stays within about 200 m of one spot off Oregon Inlet for 7 days (20-27 August), the pattern of a "
             "possible mortality or a shed tag. Only FastGPS fixes and Argos class B/Z fixes (which QC flags) "
             "come in during those days. Then it moves again and heads south."),
]


def _wc_date(t: datetime, fraction: bool) -> str:
    clock = t.strftime("%H:%M:%S") + (f".{t.microsecond:06d}" if fraction else "")
    return f"{clock} {t.day:02d}-{MONTHS[t.month - 1]}-{t.year}"


def turtle_rows(rng: random.Random, turtle: Turtle) -> list[list[str]]:
    wander = Meander(rng, 3000, 48)
    start = turtle.waypoints[0]
    rows = [[turtle.deploy_id, turtle.ptt, "SPOT", _wc_date(turtle.deploy_on, False), "User", "",
             f"{start[2]:.4f}", f"{start[1]:.4f}"] + [""] * 10]
    day, spacer = turtle.deploy_on.replace(hour=0, minute=0), Spacer(1800)
    while day <= turtle.last_tx:
        still_day = turtle.still and turtle.still[0] - timedelta(days=1) < day < turtle.still[1]
        argos = day_times(rng, day, rng.choice([1, 2, 2, 3, 3, 4, 4, 5, 6, 7]))
        gps = day_times(rng, day, 6 if still_day else int(rng.random() < 0.3))
        for t, kind in sorted([(t, "Argos") for t in argos] + [(t, "FastGPS") for t in gps]):
            if not (turtle.deploy_on + timedelta(hours=1) <= t <= turtle.last_tx) or not spacer.ok(t):
                continue
            still = turtle.still and turtle.still[0] <= t < turtle.still[1]
            if still:
                lon, lat = turtle.still[2:]
            else:
                east, north = wander.at(t)
                lon, lat = move(*along(turtle.waypoints, t), east, north)
            if kind == "FastGPS":
                t = t.replace(microsecond=rng.randrange(1_000_000))
                x, y = noisy(rng, lon, lat, 25)
                rows.append([turtle.deploy_id, turtle.ptt, "SPOT", _wc_date(t, True), "FastGPS",
                             str(rng.randint(4, 8)), f"{y:.4f}", f"{x:.4f}"] + [""] * 10)
                continue
            lc = pick(rng, {"B": 3, "Z": 1}) if still else pick(rng, TURTLE_LC)
            x, y = noisy(rng, lon, lat, ARGOS_SD[lc])
            if lc == "Z" or (lc == "A" and rng.random() < 0.1):
                error = ["", "", "", ""]  # no ellipse, as on some real A rows
            else:
                error = [f"{v:.0f}" for v in ellipse(rng, lc)]
            rows.append([turtle.deploy_id, turtle.ptt, "SPOT", _wc_date(t, False), "Argos", lc, f"{y:.4f}",
                         f"{x:.4f}"] + error + [""] * 6)
        day += timedelta(days=1)
    return rows


def write_wc(rng: random.Random, path: Path) -> int:
    header = ("DeployID,Ptt,Instr,Date,Type,Quality,Latitude,Longitude,Error Radius,Error Semi-Major Axis,"
              "Error Semi-Minor Axis,Error Ellipse Orientation,Offset,Offset Orientation,GPE MSD,GPE U,Count,Comment")
    rows = [r for turtle in TURTLES for r in turtle_rows(rng, turtle)]
    path.write_bytes(("\r\n".join([header] + [",".join(r) for r in rows]) + "\r\n").encode())  # the portal's CRLF
    return len(rows)


# --- Lotek: two ospreys with GPS collars (Web Service CSV), migrating to South America -----------------------

@dataclass
class Osprey:
    device_id: str
    name: str
    animal: str
    deploy_on: datetime
    depart: datetime
    route: list[tuple[float, float]]
    crossings: tuple[int, ...]  # route legs over open water, flown through the night
    note: str = ""
    battery_fades: datetime | None = None  # from then on the collar's main battery drops 0.03 V a day


OSPREYS = [
    Osprey("45021", "Osprey 21", "OS-01", at("2024-06-18 14:00"), at("2024-09-12 13:00"), [
        (-76.55, 35.35), (-77.90, 34.20), (-79.90, 32.80), (-81.40, 30.30), (-81.00, 27.50), (-80.60, 25.30),
        (-79.50, 22.60), (-75.80, 20.20), (-72.60, 18.60), (-71.60, 12.10), (-70.00, 10.00), (-67.40, 7.90)],
        crossings=(5, 8),
        note="Leaves the Pamlico Sound nest area on 12 September, flies down the coast and through Florida, Cuba "
             "and Hispaniola, crosses the Caribbean overnight and winters in the Venezuelan llanos."),
    Osprey("45022", "Osprey 22", "OS-02", at("2024-06-21 13:30"), at("2024-09-19 13:00"), [
        (-76.15, 35.55), (-77.70, 34.40), (-79.60, 33.00), (-81.30, 30.80), (-80.90, 27.80), (-80.50, 25.40),
        (-79.20, 22.50), (-74.20, 20.00), (-73.00, 18.30), (-70.00, 11.80), (-66.00, 6.50), (-62.00, 3.50)],
        crossings=(5, 8),
        note="Leaves Lake Mattamuskeet on 19 September on a similar route, crosses from Haiti to the Paraguaná "
             "peninsula and ends the season in the Roraima savannas of northern Brazil. Its collar's main battery "
             "fades from 1 October (the `osprey-battery` alert).",
        battery_fades=at("2024-10-01 00:00")),
]
LOTEK_START, LOTEK_END = at("2024-09-01 00:00"), at("2024-10-10 23:00")
LOCAL_OFFSET = timedelta(hours=-5)  # the collars' [Local] column: a fixed device setting (EST)


def _lotek_date(t: datetime) -> str:
    return f"{t.month}/{t.day}/{t.year} {t.hour}:{t.minute:02d}:{t.second:02d}"


def fade(bird: Osprey, t: datetime) -> float:
    """Volts the collar's main battery has lost by t (no random draw, so every other value stays as it was)."""
    if bird.battery_fades is None or t < bird.battery_fades:
        return 0.0
    return 0.03 * (t - bird.battery_fades) / timedelta(days=1)


def osprey_rows(rng: random.Random, bird: Osprey) -> list[list[str]]:
    legs = [distance_m(a, b) for a, b in zip(bird.route, bird.route[1:])]
    starts = [sum(legs[:i]) for i in range(len(legs) + 1)]
    total = starts[-1]

    def point(s: float) -> tuple[float, float]:
        i = max(j for j in range(len(legs)) if starts[j] <= s) if s < total else len(legs) - 1
        f = min(1.0, (s - starts[i]) / legs[i])
        (x0, y0), (x1, y1) = bird.route[i], bird.route[i + 1]
        return x0 + f * (x1 - x0), y0 + f * (y1 - y0)

    def over_water(s: float) -> bool:
        return any(starts[i] < s < starts[i + 1] for i in bird.crossings)

    wander, rows, s, rest_day = Meander(rng, 1500, 6), [], 0.0, None
    t = LOTEK_START
    while t <= LOTEK_END:
        if t.hour == 0:
            rest_day = rng.random() < 0.18  # a stopover day now and then
        local = (t + LOCAL_OFFSET).hour
        flying = t >= bird.depart and s < total and (over_water(s) or (9 <= local < 18 and not rest_day))
        if flying:
            s = min(total, s + rng.uniform(25_000, 38_000))  # 7-10.5 m/s over the hour
        east, north = wander.at(t)
        lon, lat = noisy(rng, *move(*point(s), east, north), 8)
        fix_at = t + timedelta(seconds=rng.randrange(8, 75))
        if rng.random() >= 0.04:  # about 4% of scheduled fixes fail and are not in the export
            validated = rng.random() < 0.85
            rows.append([bird.name, bird.device_id, _lotek_date(fix_at), _lotek_date(fix_at + LOCAL_OFFSET),
                         f"{lat:.7f}", f"{lon:.7f}", f"{rng.uniform(150, 1400) if flying else rng.uniform(2, 45):.2f}",
                         "3D-V Fix" if validated else "3D Fix",
                         f"{rng.uniform(1.0, 3.0) if validated else rng.uniform(2.5, 6.5):.1f}",
                         f"{rng.uniform(14, 31) if flying else rng.uniform(22, 34):.0f}",
                         f"{rng.uniform(3.48, 3.56) - fade(bird, fix_at):.2f}", "3.6"])
        t += timedelta(hours=1)
    return rows


def write_lotek(rng: random.Random, path: Path) -> int:
    header = ("Device Name,Device ID,Date & Time [GMT],Date & Time [Local],Latitude,Longitude,Altitude,Fix Status,"
              "DOP,Temp [C],Main [V],Back [V]")
    rows = [r for bird in OSPREYS for r in osprey_rows(rng, bird)]
    path.write_bytes(("\r\n".join([header] + [",".join(r) for r in rows]) + "\r\n").encode())
    return len(rows)


# --- Argos: one sandbar shark with a fin-mounted tag (ArgosWS getCsv) -----------------------------------------

SHARK = {"platform": "171234", "program": "28432", "animal": "SH-01", "deploy_on": at("2024-05-20 16:00"),
         "deploy_off": at("2024-12-31 00:00"), "end": at("2024-11-30 23:00"), "waypoints": [
             (at("2024-05-20 16:00"), -75.30, 35.70), (at("2024-06-20 00:00"), -75.55, 36.80),
             (at("2024-07-20 00:00"), -74.95, 38.10), (at("2024-08-25 00:00"), -74.80, 38.60),
             (at("2024-09-25 00:00"), -75.10, 37.20), (at("2024-10-20 00:00"), -75.25, 35.30),
             (at("2024-11-10 00:00"), -76.40, 34.25), (at("2024-11-30 23:00"), -77.70, 33.55)]}
SHARK_LC = {"3": 3, "2": 6, "1": 10, "0": 11, "A": 30, "B": 36, "Z": 4}
GETCSV_HEADER = (
    "programNumber platformId platformType platformModel platformName platformHexId satellite bestMsgDate duration "
    "nbMessage message120 bestLevel frequency locationDate latitude longitude altitude locationClass gpsSpeed "
    "gpsHeading latitude2 longitude2 altitude2 index nopc errorRadius semiMajor semiMinor orientation hdop bestDate "
    "compression type alarm concatenated date level doppler rawData formatOrder formatName").split() + [
    "order", "name", "valueType", "value", "valueStr"] * 2


def _iso_ms(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def shark_rows(rng: random.Random) -> list[list[str]]:
    wander, rows, spacer = Meander(rng, 4000, 72), [], Spacer(5400)
    day = SHARK["deploy_on"].replace(hour=0, minute=0) + timedelta(days=1)
    while day <= SHARK["end"]:
        for best in day_times(rng, day, rng.choice([0, 1, 1, 1, 2, 2, 3])):
            if best > SHARK["end"] or not spacer.ok(best):
                continue
            located = rng.random() < 0.75  # some passes give messages but no location
            lc = pick(rng, SHARK_LC) if located else ""
            count = rng.randint(*MESSAGES[lc]) if located else 1
            first = best - timedelta(seconds=rng.randrange(0, 60 * count))
            msgs = sorted({first + timedelta(seconds=round(i * rng.uniform(45, 95))) for i in range(count)})
            loc = [""] * 17
            if located:
                east, north = wander.at(best)
                lon, lat = noisy(rng, *move(*along(SHARK["waypoints"], best), east, north), ARGOS_SD[lc])
                far, bearing = rng.uniform(1e5, 1.5e6), rng.uniform(0, 2 * math.pi)  # the alternate solution
                lon2, lat2 = move(lon, lat, far * math.sin(bearing), far * math.cos(bearing))
                radius, major, minor, angle = ellipse(rng, lc)
                if lc in ("A", "B") and rng.random() < 0.1:
                    radius = major = minor = 0.0  # least-squares with 2-3 messages: no ellipse, only orientation
                loc = [_iso_ms(best), f"{lat:.5f}", f"{lon:.5f}", "0.0", lc, "", "", f"{lat2:.5f}", f"{lon2:.5f}",
                       "0.0", str(rng.randint(1, 60)), str(rng.randint(0, 4)), f"{radius:.1f}", f"{major:.1f}",
                       f"{minor:.1f}", f"{angle:.1f}", str(rng.randint(200, 4000))]
            sat, level = rng.choice(SATELLITES), rng.randint(-136, -118)
            freq = f"4.0167{rng.randint(700000, 799999)}E8"
            duration = str(int((msgs[-1] - msgs[0]).total_seconds()))
            for m in msgs:
                rows.append([SHARK["program"], SHARK["platform"], "", "", "", "29C8A11", sat, _iso_ms(best), duration,
                             str(len(msgs)), "0", str(level), freq] + loc + [
                    _iso_ms(m), "1", "L", "N", "N", _iso_ms(m), f"{level - rng.randint(0, 6)}.0",
                    f"{rng.uniform(-9000, 9000):.3f}", "".join(rng.choice("0123456789ABCDEF") for _ in range(14)),
                    "1", "FORMAT 1", "1", "SENSOR #01", "I", str(rng.randint(0, 255)), "", "2", "SENSOR #02", "I",
                    str(rng.randint(10, 30)), ""])
        day += timedelta(days=1)
    return rows


def write_argos(rng: random.Random, path: Path) -> int:
    rows = shark_rows(rng)
    line = lambda cells: ";".join(f'"{c}"' for c in cells) + ";"  # noqa: E731 - quoted, trailing ';' like ArgosWS
    path.write_bytes(("\n".join(line(r) for r in [GETCSV_HEADER] + rows) + "\n").encode())
    return len(rows)


# --- Kinéis: one grey seal (retrieve-bulk JSON) ------------------------------------------------------------------

SEAL = {"device_ref": "254170", "device_uid": "70412", "animal": "GS-01", "deploy_on": at("2025-08-04 15:00"),
        "end": at("2025-09-30 23:00"), "home": (-69.975, 41.555)}
# Trips from the Monomoy haul-out: (leave, back, the places it goes)
SEAL_TRIPS = [
    (at("2025-08-05 10:00"), at("2025-08-09 18:00"), [(-69.62, 41.20), (-69.70, 41.30)]),
    (at("2025-08-12 08:00"), at("2025-08-17 20:00"), [(-69.30, 41.45), (-69.15, 41.25)]),
    (at("2025-08-20 06:00"), at("2025-08-27 16:00"), [(-68.55, 41.55), (-68.40, 41.35), (-68.70, 41.30)]),
    (at("2025-09-01 09:00"), at("2025-09-06 19:00"), [(-69.80, 41.00), (-69.60, 40.90)]),
    (at("2025-09-09 07:00"), at("2025-09-16 17:00"), [(-69.50, 41.75), (-69.30, 41.95), (-69.60, 42.05)]),
    (at("2025-09-20 08:00"), at("2025-09-26 18:00"), [(-69.65, 41.25), (-69.45, 41.10)]),
]
SEAL_LC = {"3": 8, "2": 12, "1": 15, "0": 10, "A": 25, "B": 30}


def seal_waypoints() -> list[tuple[datetime, float, float]]:
    home, points = SEAL["home"], [(SEAL["deploy_on"], *SEAL["home"])]
    for leave, back, places in SEAL_TRIPS:
        stops = [home] + places + [home]
        legs = [distance_m(a, b) for a, b in zip(stops, stops[1:])]
        points.append((leave, *home))
        done = 0.0
        for place, leg in zip(stops[1:], legs):
            done += leg
            points.append((leave + (back - leave) * (done / sum(legs)), *place))
    return points


def _ms(t: datetime) -> int:
    return int(t.timestamp() * 1000)


def _iso_kineis(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def seal_messages(rng: random.Random) -> list[dict]:
    waypoints, wander, out = seal_waypoints(), Meander(rng, 1500, 24), []
    uid, provider, loc_id = 59220647342113001, 1229782859166800001, 1100

    def where(t: datetime) -> tuple[float, float]:
        east, north = wander.at(t)
        lon, lat = along(waypoints, t)
        ashore = all(not (leave <= t <= back) for leave, back, _ in SEAL_TRIPS)
        return move(lon, lat, east / 20, north / 20) if ashore else move(lon, lat, east, north)

    gps_at, gps_pos, previous = None, None, None
    day, spacer = SEAL["deploy_on"].replace(hour=0, minute=0), Spacer(2400)
    while day <= SEAL["end"]:
        for t in day_times(rng, day, rng.choice([2, 3, 3, 4, 4, 5])):
            if not (SEAL["deploy_on"] + timedelta(hours=1) <= t <= SEAL["end"]) or not spacer.ok(t):
                continue
            # Now and then a GPS snapshot from a surfacing between passes rides along with this pass's messages.
            # It is kept 15 minutes clear of both passes, like the Doppler fixes are of each other.
            if previous and (t - previous).total_seconds() > 3600 and rng.random() < 0.35:
                gps_at = previous + timedelta(seconds=rng.randrange(900, int((t - previous).total_seconds()) - 900))
                gps_pos = noisy(rng, *where(gps_at), 20)
            previous = t
            lon, lat = where(t)
            loc_id += 1
            lc = pick(rng, SEAL_LC)
            revisions = [lc] + ([pick(rng, {"3": 1, "2": 2, "1": 2})] if rng.random() < 0.15 else [])
            sat = rng.choice(SATELLITES + ["K1A", "K2B", "K3C"])
            for revision, rev_lc in enumerate(revisions, start=1):
                x, y = noisy(rng, lon, lat, ARGOS_SD[rev_lc])
                for k in range(rng.randint(1, 2)):
                    sent = t + timedelta(seconds=rng.randrange(-90, 90) + 600 * (revision - 1) + 40 * k,
                                         milliseconds=rng.randrange(1000))
                    acquired = t + timedelta(minutes=8 + 30 * (revision - 1), seconds=rng.randrange(60))
                    uid += rng.randrange(1, 40_000)
                    provider += rng.randrange(1, 90_000)
                    m = {"deviceMsgUid": uid, "providerMsgId": provider, "msgType": "operation-mo-pdrgroup",
                         "deviceUid": int(SEAL["device_uid"]), "deviceRef": SEAL["device_ref"],
                         "modemRef": SEAL["device_ref"], "msgTs": _ms(sent), "msgDatetime": _iso_kineis(sent),
                         "acqTs": _ms(sent) + 6000, "acqDatetime": _iso_kineis(sent + timedelta(seconds=6)),
                         "kineisMetadata": {"sat": sat, "mod": "LDA2", "level": round(rng.uniform(-135, -118), 2),
                                            "snr": round(rng.uniform(20, 50), 1),
                                            "freq": round(rng.uniform(401676000, 401679000), 2)},
                         "rawData": "".join(rng.choice("0123456789abcdef") for _ in range(12)), "bitLength": 48,
                         "dopplerLocId": loc_id, "dopplerRevision": revision, "dopplerTs": _ms(t),
                         "dopplerDatetime": _iso_kineis(t), "dopplerAcqTs": _ms(acquired),
                         "dopplerAcqDatetime": _iso_kineis(acquired), "dopplerLocLon": round(x, 5),
                         "dopplerLocLat": round(y, 5), "dopplerLocAlt": 0,
                         "dopplerLocErrorRadius": round(ellipse(rng, rev_lc)[0]),
                         "dopplerDeviceFrequency": round(rng.uniform(401676000, 401679000), 4),
                         "dopplerLocClass": rev_lc, "dopplerNbMsg": rng.randint(*MESSAGES[rev_lc]),
                         "programRef": "56780"}
                    if gps_at is not None and gps_at > t - timedelta(hours=3):
                        m.update(gpsLocTs=_ms(gps_at), gpsLocDatetime=_iso_kineis(gps_at),
                                 gpsLocLon=round(gps_pos[0], 5), gpsLocLat=round(gps_pos[1], 5), gpsLocAlt=0,
                                 gpsLocSpeed=round(rng.uniform(0, 2), 2), gpsLocHeading=round(rng.uniform(0, 360), 1))
                    out.append(m)
        day += timedelta(days=1)
    return sorted(out, key=lambda m: (m["msgTs"], m["deviceMsgUid"]))


def write_kineis(rng: random.Random, path: Path) -> int:
    messages = seal_messages(rng)
    # One message per line keeps the saved response readable in a diff; it is still a single JSON document.
    page = {"hasNextPage": False, "hasPreviousPage": False, "endCursor": str(len(messages) - 1)}
    body = ",\n".join(json.dumps(m, ensure_ascii=False) for m in messages)
    path.write_bytes(('{"contents": [\n' + body + '\n], "pageInfo": ' + json.dumps(page) + "}\n").encode())
    return len(messages)


# --- team file and README ------------------------------------------------------------------------------------------

def _toml_time(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


# Alert rules that catch the four scenarios and nothing else (tests/test_demo.py checks the exact set): three for
# the turtles (the shark's and seal's tags report too rarely for a 48 h silence rule, and the shark swims past the
# wind energy area) and OS-02's fading collar battery (only Lotek collars report a voltage).
ALERTS = [
    {"id": "kitty-hawk-wea", "kind": "geofence", "name": "Turtle in the Kitty Hawk wind energy area",
     "area": WEA_FILE, "area_name": "Kitty Hawk WEA (approximate)", "on": "enter", "species": ["Caretta caretta"]},
    {"id": "turtle-silence", "kind": "silence", "name": "Turtle tag silent for 48 h", "hours": 48,
     "species": ["Caretta caretta"]},
    {"id": "turtle-stationary", "kind": "stationary", "name": "Turtle stationary: possible mortality or shed tag",
     "radius_m": 200, "hours": 72, "severity": "critical", "species": ["Caretta caretta"]},
    {"id": "osprey-battery", "kind": "battery", "name": "Osprey collar battery low", "below_v": 3.4,
     "species": ["Pandion haliaetus"]},
]


def _toml_value(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)  # strings, numbers and lists of strings read the same in TOML


def wea_geojson() -> str:
    feature = {"type": "Feature", "properties": {"name": "Kitty Hawk wind energy area (approximate)", "note": WEA_NOTE},
               "geometry": {"type": "Polygon", "coordinates": [[list(p) for p in WEA_RING]]}}
    return json.dumps({"type": "FeatureCollection", "features": [feature]}, indent=2) + "\n"


def team_toml() -> str:
    deployments = [(t.ptt, "wildlife_computers", t.animal, "Caretta caretta", t.deploy_on, t.deploy_off)
                   for t in TURTLES]
    deployments += [(b.device_id, "lotek", b.animal, "Pandion haliaetus", b.deploy_on, None) for b in OSPREYS]
    deployments += [(SHARK["platform"], "argos", SHARK["animal"], "Carcharhinus plumbeus", SHARK["deploy_on"],
                     SHARK["deploy_off"]),
                    (SEAL["device_ref"], "kineis", SEAL["animal"], "Halichoerus grypus", SEAL["deploy_on"], None)]
    lines = [
        "# Synthetic demo team for animalcentral: made-up animals and tags (see README.md). Written by",
        "# scripts/make_demo.py; edit that script, not this file.",
        "",
        "[study]",
        f'id = "{STUDY_ID}"',
        'title = "DEMO (synthetic): Carolina coast and beyond"',
        'contact = "Demo field lead <field-lead@example.org>"',
        'license = "CC-BY-4.0 (synthetic demo data)"',
        'citation = "animalcentral synthetic demo dataset, generated by scripts/make_demo.py"',
        "redistributable = true",
    ]
    for tag, vendor, animal, species, on, off in deployments:
        lines += ["", "[[deployment]]", f'tag = "{tag}"', f'vendor = "{vendor}"', f'animal = "{animal}"',
                  f'species = "{species}"', f"deploy_on = {_toml_time(on)}"]
        if off:
            lines.append(f"deploy_off = {_toml_time(off)}")
    for rule in ALERTS:
        lines += ["", "[[alert]]"] + [f"{k} = {_toml_value(v)}" for k, v in rule.items()]
    lines += ["", "# Alert openings and closings are printed by watch and `alerts --notify`, and POSTed as JSON to",
              "# webhook_url when it is set.", "[notify]", '# webhook_url = "https://hooks.example.org/animalcentral"',
              'map_url = "http://localhost:8090/"  # the map link in each notification',
              "", "# Uncomment to push the tags, their fixes and open alerts to ThingsBoard (README, ThingsBoard):",
              "# uv run --env-file .env animalcentral push thingsboard demo/team.toml",
              "# [thingsboard]", '# url = "http://localhost:8080"', '# api_key_env = "TB_API_KEY"']
    return "\n".join(lines) + "\n"


def readme(counts: dict[str, int]) -> str:
    turtle_notes = "\n".join(f"- **{t.animal}** (Ptt {t.ptt}): {t.note}" for t in TURTLES)
    osprey_notes = "\n".join(f"- **{b.animal}** (Device ID {b.device_id}): {b.note}" for b in OSPREYS)
    files = "\n".join(f"| `{name}` | {fmt} | {counts[name]:,} |" for name, fmt in FILES)
    return f"""# Demo team (synthetic)

Everything here is made up: the animals, the tags, the positions and the people. `scripts/make_demo.py` writes it
from a fixed random seed, so it is the same on every run. Use it to try the import, the map, the live-feed loop and
the alerts without a vendor account:

```
uv run animalcentral import demo/team.toml demo/
uv run animalcentral alerts demo/team.toml --rebuild              # the alerts in the demo's history (see Alerts)
uv run animalcentral watch demo/team.toml --replay demo/ --once   # the files as if pulled by the vendor feeds
```

The files follow the vendor layouts in `docs/vendor-formats.md` (one file per vendor), and the import resolves every
fix to a deployment in `team.toml` (0 unresolved). Speeds are realistic for each species, so the speed rule flags
nothing in normal movement; Argos classes B and Z are flagged `low_argos_class`, as they would be in real data.

| File | Format | Rows |
|---|---|---|
{files}

Rows are data rows: Locations rows (including one `User` row per tag, which is not a fix), Lotek fixes, ArgosWS
messages (a pass repeats its location on every message) and Kinéis messages.

## Loggerhead turtles (*Caretta caretta*), Wildlife Computers SPOT tags, June-October 2024

Mostly Argos locations with a realistic class mix, plus a few FastGPS fixes, off North Carolina. Each turtle carries
one of the scenarios the demo's alert rules catch (see Alerts):

{turtle_notes}

LH-01 and LH-03 come off on 1 November, just after their last transmissions; LH-02's deployment runs to 30 November.

Approximate Kitty Hawk wind energy area used for LH-01, also in `{WEA_FILE}` (**approximate, hand-drawn for the
demo, not the official lease boundary**):

```
{WEA_WKT}
```

## Alerts

`team.toml` has four `[[alert]]` rules: three for the turtles and one for the ospreys' collar batteries.
`animalcentral alerts demo/team.toml --rebuild` finds exactly these episodes (`tests/test_demo.py` checks the set),
and the map shows them in its Alerts panel:

| Animal | Rule | Opens | Closes |
|---|---|---|---|
| LH-01 | `kitty-hawk-wea`: geofence, enter (warning) | 12 Aug 2024, first fix inside | 18 Aug, first fix outside |
| LH-02 | `turtle-silence`: 48 h (warning) | 16 Sep, 48 h after the last fix (14 Sep) | 30 Nov, deployment ends |
| LH-03 | `turtle-stationary`: 200 m, 72 h (critical) | 20 Aug, first fix of the still spell | 27 Aug, moved 200+ m |
| OS-02 | `osprey-battery`: under 3.4 V, 3 readings (warning) | 5 Oct, first of 3 low readings in a row | still open |

Nothing else fires. The shark's and the seal's tags report too rarely for a 48 h silence rule, and the shark swims
through the wind energy area, so those rules are restricted to `species = ["Caretta caretta"]`. The battery rule reads
the Lotek collars' `Main [V]` column: OS-01's stays between 3.48 and 3.56 V. The silence rule counts
the turtles' QC-flagged class B and Z fixes (a poor position still shows that the tag transmits); the geofence and
stationary rules ignore them. `[notify]` has a commented-out `webhook_url`: set it to receive each alert opening and
closing as JSON from `watch` or `alerts --notify`. The commented-out `[thingsboard]` table pushes the seven tags to
ThingsBoard as devices, with their fixes as telemetry (and the ospreys' battery voltage), and raises OS-02's
battery alert as an alarm.

## Ospreys (*Pandion haliaetus*), Lotek GPS collars, September-October 2024

Hourly GPS fixes from 1 September to 10 October 2024 (a few scheduled fixes fail and are missing). They fly in
daylight, rest at night and on the odd stopover day, and fly through the night only over open water.

{osprey_notes}

## Sandbar shark (*Carcharhinus plumbeus*), Argos (ArgosWS getCsv), May-November 2024

**{SHARK["animal"]}** (platform {SHARK["platform"]}): a fin-mounted tag, so locations come only when the fin breaks
the surface, about one a day and mostly classes A and B. It summers off Delaware Bay, then heads south past Cape
Hatteras towards South Carolina. About a quarter of the passes give messages but no location.

## Grey seal (*Halichoerus grypus*), Kinéis (retrieve-bulk JSON), August-September 2025

**{SEAL["animal"]}** (device {SEAL["device_ref"]}): hauls out on Monomoy off Cape Cod and makes foraging trips of
4-8 days to Nantucket Shoals, Georges Bank and north of the Cape. Kinéis carries Argos data only from July 2025,
hence 2025. Some passes also carry a GPS snapshot taken at a surfacing between passes; some Doppler
locations arrive twice, as a refined second revision, which the import keeps instead of the first.
"""


FILES = [("turtles-1-Locations.csv", "Wildlife Computers portal Locations.csv (solver run 1: Argos + FastGPS)"),
         ("ospreys-lotek.csv", "Lotek Web Service CSV"),
         ("shark-argos-getcsv.csv", "ArgosWS getCsv (`;`, quoted)"),
         ("seal-kineis-bulk.json", "Kinéis retrieve-bulk response")]


def main(out: Path) -> dict[str, int]:
    rng = random.Random(SEED)
    out.mkdir(parents=True, exist_ok=True)
    writers = [write_wc, write_lotek, write_argos, write_kineis]
    counts = {name: write(rng, out / name) for (name, _), write in zip(FILES, writers)}
    (out / "team.toml").write_bytes(team_toml().encode())
    (out / WEA_FILE).write_bytes(wea_geojson().encode())
    (out / "README.md").write_bytes(readme(counts).encode())
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "demo")
    for name, n in main(parser.parse_args().out).items():
        print(f"{name}: {n} rows")
