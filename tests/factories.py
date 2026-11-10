from datetime import datetime, timedelta, timezone

from animalcentral.mappers.common import Mapped

T0 = datetime(2020, 6, 1, 12, 0, tzinfo=timezone.utc)


def study(uid="s1", source="atn", **kw):
    row = {"uid": uid, "source": source, "source_study_id": uid, "title": f"Study {uid}",
           "access": "public_download", "taxa": ["Caretta caretta"], "license": "CC-BY-4.0",
           "citation": f"Cite {uid}", "contact": "A Person <a@b.org>",
           "footprint": "POLYGON((-80 30,-70 30,-70 40,-80 40,-80 30))"}
    row.update(kw)
    return row


def track(study_uid="s1", source="atn", animal="a1", species="Caretta caretta"):
    """Individual + tag + deployment for one animal. Returns (Mapped, deployment_uid)."""
    ind, tag, dep = f"{study_uid}:{animal}", f"{study_uid}:{animal}:tag", f"{study_uid}:{animal}:dep"
    return Mapped(
        individual=[{"uid": ind, "study_uid": study_uid, "source_individual_id": animal, "scientific_name": species}],
        tag=[{"uid": tag, "source": source, "source_tag_id": animal, "sensor_type": "argos"}],
        deployment=[{"uid": dep, "individual_uid": ind, "tag_uid": tag}],
    ), dep


def event(uid, dep, lon, lat, minutes=0, study_uid="s1", source="atn", species="Caretta caretta",
          sensor="argos", lc="2"):
    return {"uid": uid, "deployment_uid": dep, "study_uid": study_uid, "ts": T0 + timedelta(minutes=minutes),
            "geom": f"POINT({lon} {lat})", "sensor_type": sensor, "loc_quality": lc, "scientific_name": species,
            "source": source, "source_record_id": uid, "license": "CC-BY-4.0"}
