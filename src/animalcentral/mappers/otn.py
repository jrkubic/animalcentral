"""Maps OBIS (OTN node) datasets and occurrences to canonical rows."""
from __future__ import annotations

import re

from animalcentral.mappers.common import Mapped, contact, parse_ts, point_wkt, require, to_float

SOURCE = "obis_otn"
_GEOMETRY_PREFIXES = ("POLYGON", "MULTIPOLYGON", "POINT")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# The OTN IPT template ends "... on INSERT DATE" (a few: "Accessed on - INSERT DATE").
_INSERT_DATE_CLAUSE = re.compile(r"\s*(?:\bon\b\s*-?\s*)?INSERT DATE")


def _citation(p: dict) -> str | None:
    text = p.get("citation") or None
    if text and "INSERT DATE" in text:
        m = _DATE.match(p.get("updated") or "")
        text = text.replace("INSERT DATE", m.group(0)) if m else _INSERT_DATE_CLAUSE.sub("", text)
    return text


def map_dataset(key: str, p: dict) -> Mapped:
    c = (p.get("contacts") or [{}])[0] or {}
    name = " ".join(x for x in (c.get("givenname"), c.get("surname")) if x) or c.get("organization")
    extent = p.get("extent")
    footprint = extent if extent and extent.strip().upper().startswith(_GEOMETRY_PREFIXES) else None
    return Mapped(study=[{
        "uid": f"{SOURCE}:{key}", "source": SOURCE, "source_study_id": key, "title": p.get("title") or key,
        "contact": contact(name, c.get("email")), "license": p.get("intellectualrights") or None,
        "access": "public_download", "taxa": [], "footprint": footprint,
        "citation": _citation(p), "url": p.get("url") or None,
    }])


def _sensor(protocol: str) -> tuple[str, str | None]:
    text = protocol.lower()
    if not text or "acoustic" in text:
        return "acoustic", "receiver"
    if text == "tracking tags" or "release" in text or "tagging" in text:  # OTN release records say "tracking tags"
        return "deployment", "user"
    return text, None


def map_occurrence(key: str, p: dict) -> Mapped:
    study_uid = f"{SOURCE}:{p['dataset_id']}"
    animal = p.get("organismID") or "unknown"
    ind_uid, tag_uid, dep_uid = f"{study_uid}:{animal}", f"{study_uid}:{animal}:tag", f"{study_uid}:{animal}:dep"
    sensor, loc_quality = _sensor(p.get("samplingProtocol") or "")
    sci = p.get("scientificName") or None
    ts = require(parse_ts(p.get("eventDate")), "eventDate")
    return Mapped(
        individual=[{"uid": ind_uid, "study_uid": study_uid, "source_individual_id": animal, "scientific_name": sci}],
        tag=[{"uid": tag_uid, "source": SOURCE, "source_tag_id": animal, "sensor_type": "acoustic"}],
        deployment=[{"uid": dep_uid, "individual_uid": ind_uid, "tag_uid": tag_uid,
                     "deploy_on": ts if sensor == "deployment" else None}],
        event=[{"uid": f"{SOURCE}:{key}", "deployment_uid": dep_uid, "study_uid": study_uid, "ts": ts,
                "geom": point_wkt(p.get("decimalLongitude"), p.get("decimalLatitude")), "sensor_type": sensor,
                "loc_quality": loc_quality, "loc_error_m": to_float(p.get("coordinateUncertaintyInMeters")),
                "scientific_name": sci, "source": SOURCE, "source_record_id": p.get("catalogNumber") or key,
                "license": p.get("license") or None, "raw_ref": f"{SOURCE}/occurrence/{key}"}],
    )
