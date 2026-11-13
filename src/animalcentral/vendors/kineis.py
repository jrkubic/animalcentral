"""Kinéis (CLS Telemetry API) `/retrieve-bulk` responses saved as JSON (docs/vendor-formats.md §4).

Each message may carry a Doppler location (`dopplerLoc*`) and a GPS location (`gpsLoc*`); each becomes a fix.
Tag = deviceRef (the Argos id for Argos devices), else deviceUid; deviceUid is kept in extras so a team file may
name either.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Iterator

from animalcentral.mappers.common import parse_ts
from animalcentral.vendors.common import Parsed, num, positive

VENDOR = "kineis"


def load(text: str) -> Any:
    """Integers stay strings: message ids exceed 2^53 and are mangled by any reader that goes through a float."""
    return json.loads(text, parse_int=str)


def messages(data: Any) -> Iterator[dict]:
    """A response page {contents, pageInfo}, a list of pages, or a bare list of messages."""
    if isinstance(data, dict):
        yield from (m for m in data.get("contents") or [] if isinstance(m, dict))
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and "contents" in item:
                yield from messages(item)
            elif isinstance(item, dict):
                yield item


def looks_like(data: Any) -> bool:
    first = next(messages(data), None)
    return first is not None and bool({"deviceUid", "deviceRef", "deviceMsgUid", "msgDatetime"} & set(first))


def _when(m: dict, prefix: str) -> datetime | None:
    """`<prefix>Datetime` (with or without Z, UTC either way), else `<prefix>Ts` in epoch milliseconds."""
    if m.get(f"{prefix}Datetime"):
        return parse_ts(m[f"{prefix}Datetime"])
    if m.get(f"{prefix}Ts") not in (None, ""):
        return datetime.fromtimestamp(int(m[f"{prefix}Ts"]) / 1000, tz=timezone.utc)
    return None


def _str(value: Any) -> str | None:
    return None if value is None else str(value)


def _doppler(out: Parsed, doppler: dict, m: dict, tag: str | None) -> None:
    """Keep the message's Doppler location. One location can arrive in several revisions: keep the highest, then
    the latest acquisition. Raises ValueError on an unreadable date."""
    acquired = _when(m, "dopplerAcq") or datetime.min.replace(tzinfo=timezone.utc)
    rank = (int(m.get("dopplerRevision") or 0), acquired)
    loc_id = _str(m.get("dopplerLocId")) or (m.get("dopplerDatetime"), m["dopplerLocLat"], m["dopplerLocLon"])
    fix = {"tag": tag, "ts": _when(m, "doppler"), "lon": m["dopplerLocLon"], "lat": m["dopplerLocLat"],
           "sensor": "argos", "fix_type": "Doppler", "lc": (m.get("dopplerLocClass") or "").upper() or None,
           "error_m": positive(m.get("dopplerLocErrorRadius")),
           "extras": {"device_uid": _str(m.get("deviceUid")), "device_msg_uid": _str(m.get("deviceMsgUid")),
                      "doppler_loc_id": _str(m.get("dopplerLocId")), "doppler_revision": rank[0],
                      "nb_messages": int(num(m.get("dopplerNbMsg")) or 0) or None,
                      "satellite": (m.get("kineisMetadata") or {}).get("sat")}}
    if m.get("dopplerLocId") is not None:  # one location, whatever revision: the import keys on it
        fix["ident"] = f"doppler:{m['dopplerLocId']}"
    key = (tag, loc_id)
    if key in doppler:
        same = rank[0] == doppler[key][0][0]  # the same revision, sent again with another message
        out.skip("repeated location" if same else "older Doppler revision")
    if key not in doppler or rank > doppler[key][0]:
        doppler[key] = (rank, fix)


def _gps(out: Parsed, gps: dict, m: dict, tag: str | None) -> None:
    """Keep the message's GPS location. Raises ValueError on an unreadable date."""
    ts = _when(m, "gpsLoc")
    if (tag, ts) in gps:
        out.skip("repeated location")  # a tag resends its last GPS fix with later messages
        return
    gps[(tag, ts)] = {"tag": tag, "ts": ts, "lon": m["gpsLocLon"], "lat": m["gpsLocLat"], "sensor": "gps",
                      "fix_type": "GPS",
                      "extras": {"device_uid": _str(m.get("deviceUid")), "device_msg_uid": _str(m.get("deviceMsgUid")),
                                 "speed_mps": num(m.get("gpsLocSpeed")), "heading_deg": num(m.get("gpsLocHeading")),
                                 "altitude_m": num(m.get("gpsLocAlt"))}}


def parse(text: str) -> Parsed:
    out = Parsed()
    doppler: dict[tuple, tuple[tuple, dict]] = {}  # (tag, location id) -> (rank, fix arguments)
    gps: dict[tuple, dict] = {}
    for m in messages(load(text)):
        out.rows += 1
        tag = _str(m.get("deviceRef") or m.get("deviceUid"))
        found = False
        for kind, keep in (("dopplerLoc", _doppler), ("gpsLoc", _gps)):
            if m.get(f"{kind}Lat") is not None and m.get(f"{kind}Lon") is not None:
                found = True
                try:
                    keep(out, doppler if kind == "dopplerLoc" else gps, m, tag)
                except ValueError:  # one unreadable date drops that location, not the file
                    out.skip("bad date")
        if not found:
            out.skip("no location")
    found = [f for _, f in doppler.values()] + list(gps.values())
    for fix in found:
        if fix["ts"] is None or fix["tag"] is None:
            out.skip("no time" if fix["ts"] is None else "no device id")
    for fix in sorted((f for f in found if f["ts"] and f["tag"]), key=lambda f: (f["tag"], f["ts"])):
        out.add(**fix)
    return out
