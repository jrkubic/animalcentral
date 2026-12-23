"""A team's project file: one study and the deployments of its own tags (design §2).

[study], [[deployment]], [feeds.<vendor>], [environment.<source>], [[alert]], [notify] and [thingsboard] are read and
validated here. A feed table, like [thingsboard] and [environment.fire], names the environment variables that hold
its credentials, never the credentials themselves. Alert rules are evaluated by animalcentral.alerts; a geofence
area given as a GeoJSON file is read here, relative to the team file, and kept as WKT.
"""
from __future__ import annotations

import json
import math
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from animalcentral.mappers.common import parse_ts

# Vendor codes as written in the team file, with the name shown on the map and stored as the tag's manufacturer.
VENDORS = {"wildlife_computers": "Wildlife Computers", "lotek": "Lotek", "argos": "Argos (CLS)", "kineis": "Kinéis",
           "vectronic": "Vectronic"}
STUDY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")  # it goes into uids and keys that use ':' as a separator
STUDY_FIELDS = ("id", "title", "contact", "license")
DEPLOYMENT_FIELDS = ("tag", "vendor", "animal", "species", "deploy_on")
# What each [feeds.<vendor>] table takes: setting -> required. `*_env` settings name environment variables.
FEED_SETTINGS = {
    "wildlife_computers": {"access_key_env": True, "secret_key_env": True},
    "lotek": {"username_env": True, "password_env": True},
    "argos": {"username_env": True, "password_env": True, "program": False},  # no program: one call per platform
    "kineis": {"username_env": True, "password_env": True},
    "vectronic": {"keys_env": True},  # the folder (or file) of the collars' .keyx key files
}
# Upper case only: a mixed-case value is far more likely a password typed in the wrong place than a variable name.
ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
SEVERITIES = ("info", "warning", "critical")
# What each [[alert]] kind takes besides the settings every rule has (ALERT_COMMON): setting -> required.
ALERT_SETTINGS = {
    "silence": {"hours": True},
    "geofence": {"area": True, "on": True, "area_name": False},
    "stationary": {"radius_m": True, "hours": True},
    "battery": {"below_v": True, "readings": False},
    "cluster": {"radius_m": True, "window_hours": True, "min_fixes": False, "min_hours": False},
    "fire": {"distance_km": False, "smoke": False, "hours": False, "min_confidence": False},
    "heat": {"above_c": True, "hours": False, "months": False},
}
BATTERY_READINGS = 3  # low readings in a row before a battery alert opens (and good ones before it closes)
CLUSTER_MIN_FIXES = 2  # fixes before a cluster counts: one fix is a position, two at one place are a stay
# Fire rules: how far apart in time a fix and a detection (or plume) may be. A burning fire is seen again at each
# satellite pass (VIIRS on NOAA-20 and NOAA-21: about four a day), so 24 h rarely closes an alert between passes.
FIRE_HOURS = 24.0
SMOKE_DENSITIES = ("light", "medium", "heavy")  # NOAA HMS plume densities, thinnest first
CONFIDENCES = ("low", "nominal", "high")  # FIRMS detection confidence (MODIS percentages are mapped onto these)
# What each [environment.<source>] table takes: setting -> required (environment.py pulls them).
ENVIRONMENT_SETTINGS = {
    "fire": {"map_key_env": True, "satellites": False, "margin_km": False},  # NASA FIRMS active fires
    "smoke": {},  # NOAA HMS smoke plumes: no key
    "temperature": {},  # Open-Meteo air temperature at each fix: no key
}
FIRE_SATELLITES = ("VIIRS_NOAA20", "VIIRS_NOAA21", "VIIRS_SNPP", "MODIS")  # FIRMS sources, without _NRT or _SP
# Suomi NPP has sent no detections since 2026-11-12, so the default is the two NOAA satellites.
DEFAULT_FIRE_SATELLITES = ("VIIRS_NOAA20", "VIIRS_NOAA21")
FIRE_MARGIN_KM = 50.0  # how far around the animals' fixes fires are fetched (at least the widest fire rule)
ALERT_COMMON = ("kind", "id", "name", "severity", "animals", "species")
NOTIFY_SETTINGS = ("webhook_url", "webhook_url_env", "map_url")
THINGSBOARD_SETTINGS = ("url", "api_key_env", "username_env", "password_env", "prune_after_days", "device_limit")
# ThingsBoard CE's free production use (BUSL 1.1 Additional Use Grant, 4.4 on): up to 1,000 devices for
# non-commercial use, 100 on one server for commercial use. device_limit overrides it.
THINGSBOARD_DEVICE_LIMIT = 1000
WKT_POLYGON = re.compile(r"^\s*(MULTI)?POLYGON\s*\(", re.I)
Polygons = list[list[list[tuple[float, float]]]]  # polygons -> rings -> (lon, lat)


class TeamError(ValueError):
    """The team file is missing something or contradicts itself."""


def iso_z(ts: datetime) -> str:
    """UTC ISO 8601 with a Z, the form used in keys and payloads."""
    return ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Deployment:
    tag: str
    vendor: str
    animal: str
    species: str
    deploy_on: datetime
    deploy_off: datetime | None  # None: still deployed

    def contains(self, ts: datetime) -> bool:
        """Half-open window [deploy_on, deploy_off), so a tag can be redeployed the moment it comes off."""
        return self.deploy_on <= ts and (self.deploy_off is None or ts < self.deploy_off)


@dataclass(frozen=True)
class AlertRule:
    """One [[alert]] table. Kind-specific settings are None for the other kinds."""
    id: str  # the table's id, else "<kind>-<n>" (n: its place among the [[alert]] tables, from 1)
    kind: str  # silence | geofence | stationary | battery | cluster | fire | heat
    name: str
    severity: str  # info | warning | critical
    animals: tuple[str, ...] = ()  # only these animals, or
    species: tuple[str, ...] = ()  # only these species; neither: every deployment
    hours: float | None = None  # silence, stationary; fire: how far apart in time a fix and a fire or plume may be;
    # heat: how long above above_c before it counts
    radius_m: float | None = None  # stationary, cluster
    on: str | None = None  # geofence: enter | exit
    area_wkt: str | None = None  # geofence: POLYGON or MULTIPOLYGON, lon/lat
    area_name: str | None = None
    below_v: float | None = None  # battery: the main battery voltage an alert opens under
    readings: int | None = None  # battery: readings in a row (BATTERY_READINGS by default)
    window_hours: float | None = None  # cluster: how long the animal can be away and still return to the cluster
    min_fixes: int | None = None  # cluster: fixes before it counts (CLUSTER_MIN_FIXES by default)
    min_hours: float | None = None  # cluster: time on site before it counts (none by default)
    distance_km: float | None = None  # fire: a detection this close to a fix
    smoke: str | None = None  # fire: a plume at least this dense over a fix (SMOKE_DENSITIES)
    min_confidence: str | None = None  # fire: detections of at least this confidence (CONFIDENCES)
    above_c: float | None = None  # heat: the air temperature an alert opens above, °C
    months: tuple[int, ...] = ()  # heat: only fixes in these months (UTC), 1-12; none: all year

    def applies(self, d: Deployment) -> bool:
        if self.animals:
            return d.animal in self.animals
        return not self.species or d.species in self.species

    def settings(self) -> dict[str, Any]:
        """The rule as stated, for storage: a rule whose settings change is evaluated afresh (see alerts.py)."""
        return {k: v for k, v in {
            "kind": self.kind, "name": self.name, "severity": self.severity, "animals": list(self.animals),
            "species": list(self.species), "hours": self.hours, "radius_m": self.radius_m, "on": self.on,
            "area": self.area_wkt, "area_name": self.area_name, "below_v": self.below_v,
            "readings": self.readings, "window_hours": self.window_hours, "min_fixes": self.min_fixes,
            "min_hours": self.min_hours, "distance_km": self.distance_km, "smoke": self.smoke,
            "min_confidence": self.min_confidence, "above_c": self.above_c,
            "months": list(self.months)}.items() if v not in (None, [])}


@dataclass
class Team:
    study: dict[str, Any]
    deployments: list[Deployment]
    feeds: dict[str, dict[str, str]] = field(default_factory=dict)  # vendor -> settings, from [feeds.<vendor>]
    alerts: list[AlertRule] = field(default_factory=list)
    notify: dict[str, str] = field(default_factory=dict)  # [notify]: webhook_url or webhook_url_env, map_url
    thingsboard: dict[str, Any] = field(default_factory=dict)  # [thingsboard]; empty: no ThingsBoard sink
    environment: dict[str, dict[str, Any]] = field(default_factory=dict)  # source -> settings, [environment.<source>]

    def __post_init__(self) -> None:
        self._by_tag: dict[tuple[str, str], list[Deployment]] = {}
        for d in self.deployments:
            self._by_tag.setdefault((d.vendor, d.tag), []).append(d)

    @property
    def id(self) -> str:
        return self.study["id"]

    def key(self, d: Deployment) -> str:
        return f"{self.id}:{d.animal}:{d.tag}:{iso_z(d.deploy_on)}"

    def payload(self, d: Deployment) -> dict[str, Any]:
        return {"study": self.id, "tag": d.tag, "vendor": d.vendor, "animal": d.animal, "species": d.species,
                "deploy_on": iso_z(d.deploy_on), "deploy_off": iso_z(d.deploy_off) if d.deploy_off else None}

    def resolve(self, vendor: str, tags: Iterable[str], ts: datetime) -> Deployment | None:
        """The deployment of the first of `tags` (a fix's id, then its aliases) whose window holds ts."""
        for tag in tags:
            for d in self._by_tag.get((vendor, str(tag)), ()):
                if d.contains(ts):
                    return d
        return None


def _when(value: Any, what: str) -> datetime:
    """A TOML datetime, date or ISO string, in UTC. A time without a zone is taken as UTC, like every source."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, time(), tzinfo=timezone.utc)
    try:
        parsed = parse_ts(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None:
        raise TeamError(f"{what} must be a date or datetime such as 2024-06-01T14:00:00Z, got {value!r}")
    return parsed


def _text(table: dict, field: str, where: str) -> str:
    value = table.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise TeamError(f"{where}: missing {field}")
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise TeamError(f"{where}: {field} must be text, got {value!r}")
    return str(value).strip()


def _study(table: Any) -> dict[str, Any]:
    if not isinstance(table, dict):
        raise TeamError("the team file needs a [study] table")
    study = {f: _text(table, f, "[study]") for f in STUDY_FIELDS}
    if not STUDY_ID.match(study["id"]):
        raise TeamError(f"[study]: study id {study['id']!r} may only use letters, digits, '.', '_' and '-'")
    citation = table.get("citation")
    study["citation"] = str(citation).strip() if citation else None
    redistributable = table.get("redistributable", True)
    if not isinstance(redistributable, bool):
        raise TeamError(f"[study]: redistributable must be true or false, got {redistributable!r}")
    study["redistributable"] = redistributable
    return study


def _deployment(table: Any, n: int) -> Deployment:
    where = f"deployment {n}"
    if not isinstance(table, dict):
        raise TeamError(f"{where}: must be a [[deployment]] table")
    tag, vendor, animal, species = (_text(table, f, where) for f in DEPLOYMENT_FIELDS[:4])
    if vendor not in VENDORS:
        raise TeamError(f"{where}: unknown vendor {vendor!r} (one of {', '.join(VENDORS)})")
    if "deploy_on" not in table:
        raise TeamError(f"{where}: missing deploy_on")
    on = _when(table["deploy_on"], f"{where}: deploy_on")
    off = _when(table["deploy_off"], f"{where}: deploy_off") if table.get("deploy_off") is not None else None
    if off is not None and off <= on:
        raise TeamError(f"{where}: deploy_off must be after deploy_on")
    return Deployment(tag, vendor, animal, species, on, off)


def _check_overlaps(deployments: list[Deployment]) -> None:
    by_tag: dict[tuple[str, str], list[Deployment]] = {}
    for d in deployments:
        by_tag.setdefault((d.vendor, d.tag), []).append(d)
    for (vendor, tag), group in by_tag.items():
        group.sort(key=lambda d: d.deploy_on)
        for a, b in zip(group, group[1:]):
            if a.deploy_off is None or b.deploy_on < a.deploy_off:
                raise TeamError(f"deployments overlap: {vendor} tag {tag} is on {a.animal} and {b.animal} at "
                                f"{iso_z(b.deploy_on)}")


def _feeds(tables: Any) -> dict[str, dict[str, str]]:
    """Validated [feeds.<vendor>] tables. Values are never echoed in errors: a secret pasted where a variable name
    belongs must not end up in a log."""
    if tables is None:
        return {}
    if not isinstance(tables, dict) or not all(isinstance(t, dict) for t in tables.values()):
        raise TeamError("feeds must be [feeds.<vendor>] tables")
    feeds = {}
    for vendor, table in tables.items():
        where = f"[feeds.{vendor}]"
        if vendor not in FEED_SETTINGS:
            raise TeamError(f"{where}: unknown vendor (one of {', '.join(FEED_SETTINGS)})")
        settings = FEED_SETTINGS[vendor]
        for name in table:
            if name not in settings:
                raise TeamError(f"{where}: unknown setting {name} (expected {', '.join(settings)}; credentials go "
                                "in environment variables named by the *_env settings)")
        feed = {}
        for name, required in settings.items():
            value = table.get(name)
            if value is None:
                if required:
                    raise TeamError(f"{where}: missing {name}")
                continue
            if name.endswith("_env"):
                if not isinstance(value, str):
                    raise TeamError(f"{where}: {name} must be the name of an environment variable")
                if not ENV_NAME.match(value):
                    raise TeamError(f"{where}: {name} must name an environment variable (capitals, digits and _), "
                                    "not hold the value itself")
                feed[name] = value
            elif name == "program":
                if isinstance(value, bool) or not str(value).strip().isdigit():
                    raise TeamError(f"{where}: program must be a number (the Argos program number)")
                feed[name] = str(value).strip()
        feeds[vendor] = feed
    return feeds


class _AreaError(ValueError):
    pass


def _number(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError(value)
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(value)
    return number


def _area_wkt(polygons: Polygons) -> str:
    """Normalised WKT: one polygon as POLYGON, several as MULTIPOLYGON. Validity beyond the rings (a ring that
    crosses itself, overlapping polygons) is checked by PostGIS when the rule is evaluated."""
    for rings in polygons:
        for ring in rings:
            if len(ring) < 4:
                raise _AreaError("a ring needs at least 4 points (the first repeated at the end)")
            if ring[0] != ring[-1]:
                raise _AreaError(f"a ring is not closed: it starts at {ring[0][0]:g} {ring[0][1]:g} and ends at "
                                 f"{ring[-1][0]:g} {ring[-1][1]:g}")
            for x, y in ring:
                if not (-180 <= x <= 180 and -90 <= y <= 90):
                    raise _AreaError(f"has {x:g} {y:g}, outside -180..180, -90..90 (lon lat order)")
    texts = ["(" + ",".join("(" + ",".join(f"{x:g} {y:g}" for x, y in ring) + ")" for ring in rings) + ")"
             for rings in polygons]
    return f"POLYGON{texts[0]}" if len(texts) == 1 else f"MULTIPOLYGON({','.join(texts)})"


def _parse_wkt(text: str) -> Polygons:
    """POLYGON((x y, ...), (hole)) or MULTIPOLYGON(((...)), ((...))) into polygons of rings of (lon, lat). Raises
    ValueError on anything else (Z or M coordinates included)."""
    head = WKT_POLYGON.match(text)
    tokens = re.findall(r"[(),]|[^\s(),]+", text[head.end() - 1:])
    pos = 0

    def take(expected: str | None = None) -> str:
        nonlocal pos
        if pos >= len(tokens) or (expected and tokens[pos] != expected):
            raise ValueError(text)
        pos += 1
        return tokens[pos - 1]

    def group(item: Callable[[], Any]) -> list:  # "(" item ("," item)* ")"
        take("(")
        items = [item()]
        while tokens[pos:pos + 1] == [","]:
            take(",")
            items.append(item())
        take(")")
        return items

    def point() -> tuple[float, float]:
        x, y = _number(take()), _number(take())
        return x, y

    def polygon() -> list[list[tuple[float, float]]]:
        return group(lambda: group(point))

    polygons = group(polygon) if head.group(1) else [polygon()]
    if pos != len(tokens):
        raise ValueError(text)
    return polygons


def _geojson_polygons(obj: Any) -> Polygons:
    """Every Polygon and MultiPolygon in a GeoJSON geometry, Feature or FeatureCollection."""
    if not isinstance(obj, dict):
        return []
    kind = obj.get("type")
    if kind == "FeatureCollection":
        return [p for f in obj.get("features") or [] for p in _geojson_polygons(f)]
    if kind == "Feature":
        return _geojson_polygons(obj.get("geometry"))
    if kind == "GeometryCollection":
        return [p for g in obj.get("geometries") or [] for p in _geojson_polygons(g)]
    coords = obj.get("coordinates")
    polygons = [coords] if kind == "Polygon" else coords if kind == "MultiPolygon" else []
    try:
        return [[[(_number(p[0]), _number(p[1])) for p in ring] for ring in rings] for rings in polygons]
    except (TypeError, ValueError, IndexError, KeyError):
        raise _AreaError("has coordinates that are not [lon, lat] numbers")


def _area(value: Any, base: Path) -> tuple[str, str | None]:
    """(WKT, the file's stem or None) from inline WKT, or from a GeoJSON file path relative to the team file."""
    if not isinstance(value, str) or not value.strip():
        raise _AreaError("must be WKT (POLYGON((lon lat, ...))) or the path of a GeoJSON file")
    if WKT_POLYGON.match(value):
        try:
            polygons = _parse_wkt(value)
        except ValueError:
            raise _AreaError(f"{value[:60]!r} is not a polygon (POLYGON((lon lat, ...)) or MULTIPOLYGON)")
        return _area_wkt(polygons), None
    path = base / value
    if not path.is_file():
        raise _AreaError(f"{value[:60]!r} is neither WKT (POLYGON((lon lat, ...))) nor an existing GeoJSON file "
                         "(paths are relative to the team file)")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise _AreaError(f"{value} is not valid JSON: {exc}")
    polygons = _geojson_polygons(data)
    if not polygons:
        raise _AreaError(f"{value} has no Polygon or MultiPolygon")
    return _area_wkt(polygons), path.stem


def _positive(table: dict, name: str, where: str) -> float:
    value = table.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < math.inf:
        raise TeamError(f"{where}: {name} must be a number above 0, got {value!r}")
    return float(value)


def _whole(table: dict, name: str, where: str, default: int, least: int) -> int:
    value = table.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < least:
        raise TeamError(f"{where}: {name} must be a whole number of {least} or more, got {value!r}")
    return value


def _names(table: dict, name: str, where: str, known: set[str], what: str) -> tuple[str, ...]:
    value = table.get(name, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise TeamError(f'{where}: {name} must be a list of names, such as {name} = ["..."]')
    for v in value:
        if v not in known:  # a typo would otherwise match nothing, and the rule would never fire
            raise TeamError(f"{where}: {name}: {v} is not {what} in this file")
    return tuple(value)


def _choice(table: dict, name: str, where: str, choices: tuple[str, ...]) -> str:
    value = table[name]
    if value not in choices:
        raise TeamError(f"{where}: {name} must be one of {', '.join(choices)}, got {value!r}")
    return value


def _fire(table: dict, where: str, environment: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """A fire rule's settings beyond the numbers: a fire distance, a smoke density, or both, each needing the
    [environment.<source>] table that pulls its data (a rule without one would never open)."""
    if "distance_km" not in table and "smoke" not in table:
        raise TeamError(f"{where}: give distance_km (a fire this close), smoke (a plume this dense), or both")
    for name, source in (("distance_km", "fire"), ("smoke", "smoke")):
        if name in table and source not in environment:
            raise TeamError(f"{where}: {name} needs an [environment.{source}] table, which fetches the data")
    rule: dict[str, Any] = {"hours": FIRE_HOURS} if "hours" not in table else {}
    if "smoke" in table:
        rule["smoke"] = _choice(table, "smoke", where, SMOKE_DENSITIES)
    if "distance_km" in table:
        rule["min_confidence"] = _choice(table, "min_confidence", where, CONFIDENCES) if "min_confidence" in table \
            else "nominal"
    elif "min_confidence" in table:
        raise TeamError(f"{where}: min_confidence is about fire detections: give distance_km too")
    return rule


def _heat(table: dict, where: str, environment: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """A heat rule's threshold (any temperature: a winter rule's can be below zero) and months."""
    if "temperature" not in environment:
        raise TeamError(f"{where}: a heat rule needs an [environment.temperature] table, which fetches the data")
    try:
        above = _number(table["above_c"])
    except (TypeError, ValueError):
        raise TeamError(f"{where}: above_c must be a temperature in °C, got {table['above_c']!r}") from None
    months = table.get("months", [])
    if not isinstance(months, list) or not all(isinstance(m, int) and not isinstance(m, bool) and 1 <= m <= 12
                                               for m in months) or ("months" in table and not months):
        raise TeamError(f"{where}: months must be a list of month numbers, 1 to 12, such as months = [6, 7, 8]")
    return {"above_c": above, "months": tuple(sorted(set(months)))}


def _alert(table: Any, n: int, deployments: list[Deployment], base: Path,
           environment: dict[str, dict[str, Any]]) -> AlertRule:
    if not isinstance(table, dict):
        raise TeamError(f"alert {n}: must be an [[alert]] table")
    if "kind" not in table:
        raise TeamError(f"alert {n}: missing kind")
    kind = table["kind"]
    if kind not in ALERT_SETTINGS:
        raise TeamError(f"alert {n}: unknown kind {kind!r} (one of {', '.join(ALERT_SETTINGS)})")
    rule_id = _text(table, "id", f"alert {n}") if "id" in table else f"{kind}-{n}"
    if not STUDY_ID.match(rule_id):  # it goes into keys and the map link
        raise TeamError(f"alert {n}: id {rule_id!r} may only use letters, digits, '.', '_' and '-'")
    where = f"alert {n} ({rule_id})"
    settings = ALERT_SETTINGS[kind]
    for name in table:
        if name not in settings and name not in ALERT_COMMON:
            raise TeamError(f"{where}: unknown setting {name} (a {kind} rule takes "
                            f"{', '.join([*settings, *ALERT_COMMON[1:]])})")
    for name, required in settings.items():
        if required and name not in table:
            raise TeamError(f"{where}: missing {name}")
    severity = table.get("severity", "warning")
    if severity not in SEVERITIES:
        raise TeamError(f"{where}: severity must be one of {', '.join(SEVERITIES)}, got {severity!r}")
    if "animals" in table and "species" in table:
        raise TeamError(f"{where}: give animals or species, not both")
    animals = _names(table, "animals", where, {d.animal for d in deployments}, "an animal")
    species = _names(table, "species", where, {d.species for d in deployments}, "the species of an animal")
    rule: dict[str, Any] = {name: _positive(table, name, where)
                            for name in ("hours", "radius_m", "below_v", "window_hours", "min_hours", "distance_km")
                            if settings.get(name) or name in table}
    if kind == "battery":
        rule["readings"] = _whole(table, "readings", where, BATTERY_READINGS, 1)
    if kind == "cluster":
        rule["min_fixes"] = _whole(table, "min_fixes", where, CLUSTER_MIN_FIXES, 2)
    if kind == "fire":
        rule.update(_fire(table, where, environment))
    if kind == "heat":
        rule.update(_heat(table, where, environment))
    if kind == "geofence":
        if table["on"] not in ("enter", "exit"):
            raise TeamError(f'{where}: on must be "enter" or "exit", got {table["on"]!r}')
        try:
            wkt, stem = _area(table["area"], base)
        except _AreaError as exc:
            raise TeamError(f"{where}: area {exc}") from None
        area_name = _text(table, "area_name", where) if "area_name" in table else stem
        rule.update(on=table["on"], area_wkt=wkt, area_name=area_name)
    name = _text(table, "name", where) if "name" in table else rule_id
    return AlertRule(rule_id, kind, name, severity, animals, species, **rule)


def _alerts(tables: Any, deployments: list[Deployment], base: Path, environment: dict[str, dict[str, Any]]
            ) -> list[AlertRule]:
    if tables is None:
        return []
    if not isinstance(tables, list):
        raise TeamError("alerts must be [[alert]] tables")
    rules, seen = [], set()
    for n, table in enumerate(tables, start=1):
        rule = _alert(table, n, deployments, base, environment)
        if rule.id in seen:
            raise TeamError(f"alert {n}: id {rule.id!r} is used twice (an id names one rule's alerts)")
        seen.add(rule.id)
        rules.append(rule)
    return rules


def _notify(table: Any) -> dict[str, str]:
    """[notify]. Values are never echoed in errors: a webhook URL often carries a secret token."""
    if table is None:
        return {}
    if not isinstance(table, dict):
        raise TeamError("notify must be a [notify] table")
    for name in table:
        if name not in NOTIFY_SETTINGS:
            raise TeamError(f"[notify]: unknown setting {name} (expected {', '.join(NOTIFY_SETTINGS)})")
    if "webhook_url" in table and "webhook_url_env" in table:
        raise TeamError("[notify]: give webhook_url or webhook_url_env, not both")
    notify = {}
    for name in ("webhook_url", "map_url"):
        if name in table:
            value = table[name]
            if not isinstance(value, str) or not re.match(r"^https?://[^\s/]+", value.strip()):
                raise TeamError(f"[notify]: {name} must be an http(s) URL")
            notify[name] = value.strip()
    if "webhook_url_env" in table:
        value = table["webhook_url_env"]
        if not isinstance(value, str) or not ENV_NAME.match(value):
            raise TeamError("[notify]: webhook_url_env must name an environment variable (capitals, digits and _)")
        notify["webhook_url_env"] = value
    return notify


def _thingsboard(table: Any) -> dict[str, Any]:
    """[thingsboard]: where the ThingsBoard sink pushes (animalcentral.thingsboard). Credentials come from the
    environment: an API key (ThingsBoard 4.3 on), or a tenant administrator's username and password."""
    if table is None:
        return {}
    if not isinstance(table, dict):
        raise TeamError("thingsboard must be a [thingsboard] table")
    for name in table:
        if name not in THINGSBOARD_SETTINGS:
            raise TeamError(f"[thingsboard]: unknown setting {name} (expected {', '.join(THINGSBOARD_SETTINGS)}; "
                            "credentials go in environment variables named by the *_env settings)")
    url = table.get("url")
    if not isinstance(url, str) or not re.match(r"^https?://[^\s/]+", url.strip()):
        raise TeamError("[thingsboard]: url must be the http(s) address of ThingsBoard, such as "
                        "http://localhost:8080")
    found: dict[str, Any] = {"url": url.strip().rstrip("/")}
    for name in ("api_key_env", "username_env", "password_env"):
        if name in table:
            value = table[name]
            if not isinstance(value, str) or not ENV_NAME.match(value):
                raise TeamError(f"[thingsboard]: {name} must name an environment variable (capitals, digits and _), "
                                "not hold the value itself")
            found[name] = value
    login = ("username_env" in found) + ("password_env" in found)
    if "api_key_env" in found and login:
        raise TeamError("[thingsboard]: give api_key_env, or username_env and password_env, not both")
    if "api_key_env" not in found and login != 2:
        raise TeamError("[thingsboard]: give api_key_env (an API key), or username_env and password_env (a tenant "
                        "administrator)")
    for name, least in (("prune_after_days", 0), ("device_limit", 1)):
        if name in table:
            value = table[name]
            if isinstance(value, bool) or not isinstance(value, int) or value < least:
                raise TeamError(f"[thingsboard]: {name} must be a whole number of {least} or more, got {value!r}")
            found[name] = value
    found.setdefault("device_limit", THINGSBOARD_DEVICE_LIMIT)
    return found


def _environment(tables: Any) -> dict[str, dict[str, Any]]:
    """[environment.<source>] tables: the environmental data `watch` and `environment` fetch around the team's animals
    (animalcentral.environment). A key is named by an environment variable, never given; values are not echoed."""
    if tables is None:
        return {}
    if not isinstance(tables, dict) or not all(isinstance(t, dict) for t in tables.values()):
        raise TeamError("environment must be [environment.<source>] tables")
    found: dict[str, dict[str, Any]] = {}
    for source, table in tables.items():
        where = f"[environment.{source}]"
        if source not in ENVIRONMENT_SETTINGS:
            raise TeamError(f"{where}: unknown source (one of {', '.join(ENVIRONMENT_SETTINGS)})")
        settings = ENVIRONMENT_SETTINGS[source]
        for name in table:
            if name not in settings:
                expected = f"expected {', '.join(settings)}" if settings else "it takes none"
                raise TeamError(f"{where}: unknown setting {name} ({expected}; keys go in environment variables "
                                "named by the *_env settings)")
        missing = [name for name, required in settings.items() if required and name not in table]
        if missing:
            raise TeamError(f"{where}: missing {missing[0]}")
        out: dict[str, Any] = {}
        if "map_key_env" in table:
            value = table["map_key_env"]
            if not isinstance(value, str) or not ENV_NAME.match(value):
                raise TeamError(f"{where}: map_key_env must name an environment variable (capitals, digits and _), "
                                "not hold the key itself")
            out["map_key_env"] = value
        if source == "fire":
            satellites = table.get("satellites", list(DEFAULT_FIRE_SATELLITES))
            if not isinstance(satellites, list) or not satellites or any(s not in FIRE_SATELLITES for s in satellites):
                raise TeamError(f"{where}: satellites must be a list of {', '.join(FIRE_SATELLITES)}")
            out["satellites"] = list(dict.fromkeys(satellites))
            out["margin_km"] = _positive(table, "margin_km", where) if "margin_km" in table else FIRE_MARGIN_KM
        found[source] = out
    return found


def load_team(path: str | Path) -> Team:
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise TeamError(f"{path} is not valid TOML: {exc}") from exc
    study = _study(data.get("study"))
    tables = data.get("deployment", [])
    if not isinstance(tables, list):
        raise TeamError("deployments must be [[deployment]] tables")
    deployments = [_deployment(t, n) for n, t in enumerate(tables, start=1)]
    _check_overlaps(deployments)
    environment = _environment(data.get("environment"))
    return Team(study, deployments, _feeds(data.get("feeds")),
                _alerts(data.get("alert"), deployments, Path(path).parent, environment), _notify(data.get("notify")),
                _thingsboard(data.get("thingsboard")), environment)
