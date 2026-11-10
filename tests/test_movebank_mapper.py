from animalcentral.mappers import movebank

STUDY = {"id": "42", "name": "Osprey migration (synthetic fixture)", "license_type": "CC_BY",
         "main_location_lat": "39.2", "main_location_long": "-75.1", "taxon_ids": "Pandion haliaetus",
         "timestamp_first_deployed_location": "2019-05-01 12:00:00.000",
         "timestamp_last_deployed_location": "2019-09-01 12:00:00.000", "principal_investigator_name": "R. Bierregaard",
         "contact_person_name": "", "citation": "Synthetic citation", "i_have_download_access": "true"}


def test_study_with_download_access():
    (s,) = movebank.map_study("42", STUDY).study
    assert s["uid"] == "movebank:42" and s["access"] == "public_download"
    assert s["footprint"] == "POINT(-75.1 39.2)" and s["taxa"] == ["Pandion haliaetus"]
    assert s["contact"] == "R. Bierregaard"
    assert "movebank.org" in s["url"]
    assert s["redistributable"] is True


def test_custom_license_is_not_redistributable():
    (s,) = movebank.map_study("44", {**STUDY, "license_type": "CUSTOM"}).study
    assert s["redistributable"] is False


def test_study_without_access_is_metadata_only():
    (s,) = movebank.map_study("43", {**STUDY, "id": "43", "i_have_download_access": "false",
                                     "main_location_lat": "", "main_location_long": ""}).study
    assert s["access"] == "metadata_only" and s["footprint"] is None


EVENT = {"event_id": "101", "timestamp": "2019-05-01 12:00:00.000", "location_long": "-75.1",
         "location_lat": "39.2", "individual_local_identifier": "osprey-1", "tag_local_identifier": "tag-9",
         "individual_taxon_canonical_name": "Pandion haliaetus", "sensor_type_id": "653", "argos_lc": "",
         "study_id": "42", "license": "CC_BY"}


def test_gps_event():
    m = movebank.map_event("101", EVENT)
    (e,) = m.event
    assert e["sensor_type"] == "gps" and e["loc_quality"] == "gps"
    assert e["deployment_uid"] == "movebank:42:dep:osprey-1:tag-9"
    assert m.tag[0]["uid"] == "movebank:42:tag:tag-9"


def test_argos_event_keeps_class():
    (e,) = movebank.map_event("102", {**EVENT, "sensor_type_id": "82798", "argos_lc": "a"}).event
    assert e["sensor_type"] == "argos" and e["loc_quality"] == "A"


def test_unknown_sensor_is_kept_visible():
    (e,) = movebank.map_event("103", {**EVENT, "sensor_type_id": "999"}).event
    assert e["sensor_type"] == "other:999"
