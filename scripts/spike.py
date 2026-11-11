"""Throwaway Movebank probe. Usage: uv run --env-file .env python scripts/spike.py"""
import hashlib, os
import httpx

API = "https://www.movebank.org/movebank/service/direct-read"
auth = (os.environ["MOVEBANK_USER"], os.environ["MOVEBANK_PASSWORD"])
with httpx.Client(auth=auth, timeout=120) as c:
    studies = c.get(API, params={"entity_type": "study"}).text
    print(studies.splitlines()[0])                       # every study attribute name
    print(len(studies.splitlines()) - 1, "studies")
    print(c.get(API, params={"entity_type": "tag_type"}).text[:800])  # sensor type ids
    sid = input("public study id with download access in the Atlantic box: ")
    r = c.get(API, params={"entity_type": "event", "study_id": sid,
                           "attributes": "event_id,timestamp,location_long,location_lat,individual_local_identifier,tag_local_identifier,individual_taxon_canonical_name,sensor_type_id,argos_lc"})
    print(r.headers.get("content-type"), r.text[:300])
    if not r.text.startswith("event_id"):
        md5 = hashlib.md5(r.text.encode("utf-8")).hexdigest()
        r2 = c.get(API, params={"entity_type": "event", "study_id": sid, "license-md5": md5,
                                "attributes": "event_id,timestamp,location_long,location_lat"})
        print("after license:", r2.text[:300])
