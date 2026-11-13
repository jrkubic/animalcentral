"""A team's project file: one study and the deployments of its own tags (design §2).

[study], [[deployment]] and [feeds.<vendor>] are read here. [[alert]] belongs to a later feature and is ignored.
A feed table names the environment variables that hold its credentials, never the credentials themselves.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any, Iterable

from animalcentral.mappers.common import parse_ts

# Vendor codes as written in the team file, with the name shown on the map and stored as the tag's manufacturer.
VENDORS = {"wildlife_computers": "Wildlife Computers", "lotek": "Lotek", "argos": "Argos (CLS)", "kineis": "Kinéis"}
STUDY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")  # it goes into uids and keys that use ':' as a separator
STUDY_FIELDS = ("id", "title", "contact", "license")
DEPLOYMENT_FIELDS = ("tag", "vendor", "animal", "species", "deploy_on")
# What each [feeds.<vendor>] table takes: setting -> required. `*_env` settings name environment variables.
FEED_SETTINGS = {
    "wildlife_computers": {"access_key_env": True, "secret_key_env": True},
    "lotek": {"username_env": True, "password_env": True},
    "argos": {"username_env": True, "password_env": True, "program": False},  # no program: one call per platform
    "kineis": {"username_env": True, "password_env": True},
}
# Upper case only: a mixed-case value is far more likely a password typed in the wrong place than a variable name.
ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")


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


@dataclass
class Team:
    study: dict[str, Any]
    deployments: list[Deployment]
    feeds: dict[str, dict[str, str]] = field(default_factory=dict)  # vendor -> settings, from [feeds.<vendor>]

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
    return Team(study, deployments, _feeds(data.get("feeds")))
