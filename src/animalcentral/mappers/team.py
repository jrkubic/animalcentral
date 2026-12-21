"""Maps a team's own records (written by `animalcentral import`) to canonical rows.

Raw kinds, in mapping order: `study` (key = study id, payload = the team file's [study]), `deployment` (key =
`study:animal:tag:deploy_on`, payload = the deployment plus the study id) and `fix` (key = a hash of the fix; payload =
study, vendor, tag, the deployment key or null, the deployment's species, the study license, the file and the
normalised row). The study id never contains ':' (team.STUDY_ID), so a deployment key splits cleanly at its first ':'.
"""
from __future__ import annotations

from animalcentral.mappers.common import Mapped, parse_ts, point_wkt, require
from animalcentral.team import VENDORS

SOURCE = "team"
# A tag's main sensor, by vendor. A WC SPOT tag also sends FastGPS fixes; each event keeps its own sensor type.
VENDOR_SENSOR = {"wildlife_computers": "argos", "lotek": "gps", "argos": "argos", "kineis": "argos", "vectronic": "gps"}


def deployment_uid(key: str) -> str:
    study, rest = key.split(":", 1)
    return f"{SOURCE}:{study}:dep:{rest}"


def map_study(key: str, p: dict) -> Mapped:
    # taxa, times and footprint are left empty for FINALIZE to fill from the events on every map
    return Mapped(study=[{
        "uid": f"{SOURCE}:{key}", "source": SOURCE, "source_study_id": key, "title": p.get("title") or key,
        "contact": p.get("contact"), "license": p.get("license"), "access": "private", "taxa": [],
        "time_start": None, "time_end": None, "footprint": None, "citation": p.get("citation"), "url": None,
        "redistributable": p.get("redistributable", True),
    }])


def map_deployment(key: str, p: dict) -> Mapped:
    study_uid = f"{SOURCE}:{p['study']}"
    # the tag uid includes the study: two teams with the same vendor tag id must not share (and overwrite) a row
    ind_uid, tag_uid = f"{study_uid}:{p['animal']}", f"{study_uid}:{p['vendor']}:{p['tag']}"
    return Mapped(
        individual=[{"uid": ind_uid, "study_uid": study_uid, "source_individual_id": p["animal"],
                     "scientific_name": p.get("species")}],
        tag=[{"uid": tag_uid, "source": SOURCE, "source_tag_id": p["tag"], "manufacturer": VENDORS[p["vendor"]],
              "sensor_type": VENDOR_SENSOR[p["vendor"]]}],
        deployment=[{"uid": deployment_uid(key), "individual_uid": ind_uid, "tag_uid": tag_uid,
                     "deploy_on": parse_ts(p["deploy_on"]), "deploy_off": parse_ts(p.get("deploy_off"))}],
        # the team file is the whole truth about these rows: a deploy_off taken out of it must clear here too
        overwrite={"individual", "tag", "deployment"},
    )


def map_fix(key: str, p: dict) -> Mapped:
    row = p["row"]
    ts = require(parse_ts(row.get("ts")), "timestamp")
    if not p.get("deployment"):
        when = ts.isoformat().replace("+00:00", "Z")
        raise ValueError(f"tag {p['tag']} has no deployment at {when} (add one to the team file and import again)")
    sensor = row["sensor"]
    return Mapped(event=[{
        "uid": f"{SOURCE}:{key}", "deployment_uid": deployment_uid(p["deployment"]),
        "study_uid": f"{SOURCE}:{p['study']}", "ts": ts, "geom": point_wkt(row.get("lon"), row.get("lat")),
        "sensor_type": sensor, "loc_quality": row.get("lc") or ("gps" if sensor == "gps" else None),
        "loc_error_m": row.get("error_m"), "scientific_name": p.get("species"), "source": SOURCE,
        "source_record_id": key, "license": p.get("license"), "raw_ref": f"{SOURCE}/fix/{key}",
    }])
