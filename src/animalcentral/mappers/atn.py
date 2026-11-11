"""Maps ATN ERDDAP records to canonical rows."""
from __future__ import annotations

from animalcentral.mappers.common import Mapped, contact, envelope_wkt, parse_ts, point_wkt, require, to_float

SENSOR_BY_TYPE = {"argos": "argos", "gps": "gps", "fastgps": "gps", "user": "deployment"}


def map_dataset(key: str, p: dict) -> Mapped:
    a = p.get("attrs") or {}
    sci = a.get("animal_scientific_name") or None
    x0, x1 = to_float(p.get("minLongitude")), to_float(p.get("maxLongitude"))
    if x0 is not None and x1 is not None and x1 - x0 > 180:
        # Tracks crossing the antimeridian report a near-global longitude range. Use the deployment
        # point when there is one; otherwise the mapping runner fills the footprint from the events.
        lon, lat = to_float(a.get("deployment_start_lon")), to_float(a.get("deployment_start_lat"))
        try:
            footprint = point_wkt(lon, lat) if lon is not None and lat is not None else None
        except ValueError:  # a bad deployment point must not quarantine the study
            footprint = None
    else:
        footprint = envelope_wkt(x0, p.get("minLatitude"), x1, p.get("maxLatitude"))
    return Mapped(study=[{
        "uid": f"atn:{key}", "source": "atn", "source_study_id": key, "title": p.get("title") or key,
        "contact": contact(a.get("creator_name"), a.get("creator_email")), "license": a.get("license") or None,
        "access": "public_download", "taxa": [sci] if sci else [],
        "time_start": parse_ts(p.get("minTime")), "time_end": parse_ts(p.get("maxTime")),
        "footprint": footprint, "citation": a.get("citation") or None, "url": p.get("infoUrl") or None,
    }])


def map_event(key: str, p: dict) -> Mapped:
    ds = p["dataset_id"]
    study_uid = f"atn:{ds}"
    animal = p.get("topp_id") or p.get("animal_id") or p.get("ptt") or "unknown"
    if p.get("genus") and p.get("species"):
        sci = f"{p['genus']} {p['species']}"
    else:
        sci = p.get("animal_scientific_name") or None
    ind_uid, tag_uid, dep_uid = f"{study_uid}:{animal}", f"{study_uid}:{animal}:tag", f"{study_uid}:{animal}:dep"

    raw_type = (p.get("type") or "").strip().lower()
    # Rows with no fix type are state-space-model output (e.g. the Stanford trackline product).
    sensor = SENSOR_BY_TYPE.get(raw_type, raw_type) if raw_type else "ssm"
    lc = (p.get("location_class") or "").strip()
    if sensor == "argos":
        loc_quality = None if lc.lower() in ("", "nan") else lc.upper()
    elif sensor == "deployment":
        loc_quality = "user"
    else:
        loc_quality = sensor

    ts = require(parse_ts(p.get("time")), "time")
    return Mapped(
        individual=[{"uid": ind_uid, "study_uid": study_uid, "source_individual_id": animal, "scientific_name": sci}],
        tag=[{"uid": tag_uid, "source": "atn", "source_tag_id": p.get("ptt") or animal,
              # A User (deployment) row says nothing about the tag; None lets the merge keep the real type.
              "sensor_type": None if sensor == "deployment" else sensor}],
        deployment=[{"uid": dep_uid, "individual_uid": ind_uid, "tag_uid": tag_uid,
                     "deploy_on": parse_ts(p.get("deploy_on"))}],
        event=[{"uid": f"atn:{key}", "deployment_uid": dep_uid, "study_uid": study_uid, "ts": ts,
                "geom": point_wkt(p.get("longitude"), p.get("latitude")), "sensor_type": sensor,
                "loc_quality": loc_quality, "loc_error_m": to_float(p.get("error_radius")),
                "scientific_name": sci, "source": "atn", "source_record_id": key,
                "license": p.get("license") or None, "raw_ref": f"atn/event/{key}"}],
    )
