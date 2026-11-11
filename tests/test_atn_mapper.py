import pytest

from animalcentral.mappers import atn

SEAL = {
    "datasetID": "atn_38553_seal", "title": "Bearded seal location data", "minLongitude": "-168.2",
    "maxLongitude": "-160.1", "minLatitude": "60.1", "maxLatitude": "70.2", "minTime": "2011-06-18T03:00:00Z",
    "maxTime": "2012-03-14T03:00:00Z", "infoUrl": "https://atn.ioos.us/x",
    "attrs": {"animal_scientific_name": "Erignathus barbatus", "animal_id": "EB2011_3002",
              "creator_name": "Peter Boveng", "creator_email": "peter.boveng@noaa.gov", "license": "Free to use",
              "citation": "Boveng et al. 2024", "deployment_start_lon": "-163.0", "deployment_start_lat": "66.64"},
    "variables": ["time", "latitude", "longitude", "type", "location_class", "error_radius"],
}


def test_dataset_becomes_study():
    (s,) = atn.map_dataset("atn_38553_seal", SEAL).study
    assert s["uid"] == "atn:atn_38553_seal"
    assert s["taxa"] == ["Erignathus barbatus"]
    assert s["access"] == "public_download"
    assert s["contact"] == "Peter Boveng <peter.boveng@noaa.gov>"
    assert s["footprint"].startswith("POLYGON((-168.2 60.1")
    assert s["time_start"].year == 2011


def test_antimeridian_dataset_falls_back_to_deployment_point():
    p = {**SEAL, "minLongitude": "-179.9", "maxLongitude": "179.9"}
    (s,) = atn.map_dataset("x", p).study
    assert s["footprint"] == "POINT(-163.0 66.64)"


ARGOS = {"time": "2011-06-18T03:37:50Z", "latitude": "66.621", "longitude": "-162.987", "type": "Argos",
         "location_class": "1", "error_radius": "1029", "dataset_id": "atn_38553_seal",
         "animal_id": "EB2011_3002", "animal_scientific_name": "Erignathus barbatus", "license": "Free to use",
         "deploy_on": "2011-06-18T03:07:00Z"}


def test_argos_row():
    m = atn.map_event("atn_38553_seal:abc", ARGOS)
    (e,) = m.event
    assert e["sensor_type"] == "argos" and e["loc_quality"] == "1" and e["loc_error_m"] == 1029.0
    assert e["study_uid"] == "atn:atn_38553_seal"
    assert e["deployment_uid"] == "atn:atn_38553_seal:EB2011_3002:dep"
    assert e["geom"] == "POINT(-162.987 66.621)"
    assert m.individual[0]["scientific_name"] == "Erignathus barbatus"
    assert m.deployment[0]["deploy_on"].hour == 3


def test_user_row_is_deployment_location():
    (e,) = atn.map_event("k", {**ARGOS, "type": "User", "location_class": "nan", "error_radius": "NaN"}).event
    assert e["sensor_type"] == "deployment" and e["loc_quality"] == "user" and e["loc_error_m"] is None


def test_lowercase_argos_class_is_normalised():
    (e,) = atn.map_event("k", {**ARGOS, "location_class": "b"}).event
    assert e["loc_quality"] == "B"


STANFORD = {"latitude": "34.5798", "longitude": "-76.423", "time": "2002-01-12T05:00:00Z", "genus": "Thunnus",
            "species": "thynnus", "common_name": "Atlantic Bluefin Tuna", "topp_id": "5102357",
            "dataset_id": "stanford_import_ssm_public", "animal_id": "", "animal_scientific_name": "",
            "license": "Free", "deploy_on": ""}


def test_stanford_row_uses_row_level_animal_and_is_ssm():
    m = atn.map_event("stanford:abc", STANFORD)
    (e,) = m.event
    assert e["scientific_name"] == "Thunnus thynnus"
    assert e["sensor_type"] == "ssm" and e["loc_quality"] == "ssm"
    assert m.individual[0]["source_individual_id"] == "5102357"


def test_missing_time_raises():
    with pytest.raises(ValueError):
        atn.map_event("k", {**ARGOS, "time": ""})


def test_antimeridian_dataset_with_bad_deployment_point_has_no_footprint():
    p = {**SEAL, "minLongitude": "-179.9", "maxLongitude": "179.9",
         "attrs": {**SEAL["attrs"], "deployment_start_lon": "200.0"}}
    (s,) = atn.map_dataset("x", p).study
    assert s["footprint"] is None


def test_user_row_leaves_tag_sensor_type_unset():
    m = atn.map_event("k", {**ARGOS, "type": "User", "location_class": "nan", "error_radius": "NaN"})
    assert m.tag[0]["sensor_type"] is None
    assert atn.map_event("k", ARGOS).tag[0]["sensor_type"] == "argos"
