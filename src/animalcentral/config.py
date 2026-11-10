"""Settings and fixed constants."""
from __future__ import annotations

import os

# Pilot region: US Atlantic coast, Gulf of Maine to the Florida Keys. (min_lon, min_lat, max_lon, max_lat)
PILOT_BBOX: tuple[float, float, float, float] = (-82.0, 24.0, -65.0, 46.0)

ATN_ERDDAP = "https://atn.ioos.us/erddap"
OBIS_API = "https://api.obis.org/v3"
OTN_NODE_ID = "68f83ea7-69a7-44fd-be77-3c3afd6f3cf8"  # "OTN-OBIS" node
MOVEBANK_API = "https://www.movebank.org/movebank/service/direct-read"

DEFAULT_MAX_SPEED_MPS = 50.0  # above this, a fix is implausible for nearly any tracked animal
DUP_WINDOW_SECONDS = 60
DUP_DISTANCE_M = 100.0


def database_url() -> str:
    return os.environ.get(
        "DATABASE_URL", "postgresql://animalcentral:animalcentral@127.0.0.1:5433/animalcentral"
    )


def movebank_credentials() -> tuple[str, str] | None:
    user, password = os.environ.get("MOVEBANK_USER"), os.environ.get("MOVEBANK_PASSWORD")
    return (user, password) if user and password else None


def in_bbox(lon: float, lat: float, bbox: tuple[float, float, float, float] = PILOT_BBOX) -> bool:
    return bbox[0] <= lon <= bbox[2] and bbox[1] <= lat <= bbox[3]


def bbox_wkt(bbox: tuple[float, float, float, float] = PILOT_BBOX) -> str:
    x0, y0, x1, y1 = bbox
    return f"POLYGON(({x0} {y0},{x1} {y0},{x1} {y1},{x0} {y1},{x0} {y0}))"
