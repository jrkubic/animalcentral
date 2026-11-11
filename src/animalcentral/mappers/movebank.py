"""Maps Movebank studies and events to canonical rows."""
from __future__ import annotations

from animalcentral.mappers.common import Mapped, parse_ts, point_wkt, require, to_float

SOURCE = "movebank"
# Movebank sensor_type_id values, confirmed 2026-11-11 against a live entity_type=tag_type probe.
SENSOR_BY_ID = {"653": "gps", "3090218818": "gps", "82798": "argos", "673": "radio",
                "3886361": "light-level", "1239574236": "acoustic"}
# Licenses that allow passing the data on. CUSTOM means the owner's own terms, which may forbid it.
# CC_BY_NC allows only non-commercial reuse; revisit this if animalcentral becomes a commercial product.
OPEN_LICENSES = {"CC_0", "CC_BY", "CC_BY_NC"}


def map_study(key: str, p: dict) -> Mapped:
    access = "public_download" if str(p.get("i_have_download_access")).lower() == "true" else "metadata_only"
    lon, lat = to_float(p.get("main_location_long")), to_float(p.get("main_location_lat"))
    in_range = lon is not None and lat is not None and -180 <= lon <= 180 and -90 <= lat <= 90
    return Mapped(study=[{
        "uid": f"{SOURCE}:{key}", "source": SOURCE, "source_study_id": key, "title": p.get("name") or key,
        "contact": (p.get("contact_person_name") or p.get("principal_investigator_name") or None),
        "license": p.get("license_type") or None, "access": access,
        "taxa": [t.strip() for t in (p.get("taxon_ids") or "").split(",") if t.strip()],
        "time_start": parse_ts(p.get("timestamp_first_deployed_location")),
        "time_end": parse_ts(p.get("timestamp_last_deployed_location")),
        "footprint": point_wkt(lon, lat) if in_range else None,
        "citation": p.get("citation") or None,
        "url": f"https://www.movebank.org/cms/webapp?gwt_fragment=page=studies,path=study{key}",
        "redistributable": (p.get("license_type") or "").upper() in OPEN_LICENSES,
    }])


def map_event(key: str, p: dict) -> Mapped:
    study_uid = f"{SOURCE}:{p['study_id']}"
    ind = p.get("individual_local_identifier") or "unknown"
    tag = p.get("tag_local_identifier") or "unknown"
    ind_uid, tag_uid, dep_uid = f"{study_uid}:{ind}", f"{study_uid}:tag:{tag}", f"{study_uid}:dep:{ind}:{tag}"
    sensor_id = str(p.get("sensor_type_id") or "")
    sensor = SENSOR_BY_ID.get(sensor_id, f"other:{sensor_id}")
    lc = (p.get("argos_lc") or "").strip().upper()
    loc_quality = (lc or None) if sensor == "argos" else ("gps" if sensor == "gps" else None)
    sci = p.get("individual_taxon_canonical_name") or None
    return Mapped(
        individual=[{"uid": ind_uid, "study_uid": study_uid, "source_individual_id": ind, "scientific_name": sci}],
        tag=[{"uid": tag_uid, "source": SOURCE, "source_tag_id": tag, "sensor_type": sensor}],
        deployment=[{"uid": dep_uid, "individual_uid": ind_uid, "tag_uid": tag_uid}],
        event=[{"uid": f"{SOURCE}:{key}", "deployment_uid": dep_uid, "study_uid": study_uid,
                "ts": require(parse_ts(p.get("timestamp")), "timestamp"),
                "geom": point_wkt(p.get("location_long"), p.get("location_lat")), "sensor_type": sensor,
                "loc_quality": loc_quality, "loc_error_m": None, "scientific_name": sci, "source": SOURCE,
                "source_record_id": key, "license": p.get("license") or None,
                "raw_ref": f"{SOURCE}/event/{key}"}],
    )
