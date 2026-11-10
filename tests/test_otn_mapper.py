import pytest

from animalcentral.mappers import otn

DATASET = {
    "id": "6fbacc17-f209-4c77-ba30-312200edbfd7", "title": "SERC Juvenile Striped Bass Study",
    "url": "https://members.oceantrack.org/ipt/resource?r=x", "intellectualrights": "CC-BY 4.0",
    "citation": "SERC (2021)", "extent": "POLYGON((-77 38,-76 38,-76 39,-77 39,-77 38))",
    "contacts": [{"givenname": "Ocean Tracking Network", "surname": "Data Centre", "email": "otndc@dal.ca"}],
}

OCC = {
    "id": "00000c8e-d5cd-46e1-9981-d16e447a0c13", "dataset_id": "6fbacc17-f209-4c77-ba30-312200edbfd7",
    "eventDate": "2020-10-02 22:07:21", "decimalLongitude": -76.52863, "decimalLatitude": 38.88368,
    "scientificName": "Morone saxatilis", "organismID": "CBJUVSB-1318529-2020-07-21",
    "catalogNumber": "otn:ACT.SERC1:HIGHIS-VR2W-125168", "coordinateUncertaintyInMeters": 1000,
    "samplingProtocol": "acoustic detection", "license": "https://creativecommons.org/licenses/by/4.0/",
    "locality": "LINE\\ARRAY:SERC1, STATION:HIGHIS",
}


def test_dataset_becomes_study():
    (s,) = otn.map_dataset(DATASET["id"], DATASET).study
    assert s["uid"] == "obis_otn:6fbacc17-f209-4c77-ba30-312200edbfd7"
    assert s["contact"] == "Ocean Tracking Network Data Centre <otndc@dal.ca>"
    assert s["footprint"].startswith("POLYGON") and s["license"] == "CC-BY 4.0"


def test_acoustic_detection_is_located_at_receiver():
    m = otn.map_occurrence(OCC["id"], OCC)
    (e,) = m.event
    assert e["sensor_type"] == "acoustic" and e["loc_quality"] == "receiver" and e["loc_error_m"] == 1000.0
    assert e["source_record_id"] == "otn:ACT.SERC1:HIGHIS-VR2W-125168"
    assert e["ts"].hour == 22
    assert m.individual[0]["source_individual_id"] == "CBJUVSB-1318529-2020-07-21"
    assert m.tag[0]["sensor_type"] == "acoustic"


def test_missing_organism_goes_to_unknown_individual():
    m = otn.map_occurrence("x", {**OCC, "organismID": None})
    assert m.individual[0]["uid"].endswith(":unknown")


def test_release_record_is_deployment():
    (e,) = otn.map_occurrence("x", {**OCC, "samplingProtocol": "tracking tags"}).event
    assert e["sensor_type"] == "deployment" and e["loc_quality"] == "user"


def test_date_range_is_rejected():
    with pytest.raises(ValueError):
        otn.map_occurrence("x", {**OCC, "eventDate": "2020-10-02/2020-10-03"})
