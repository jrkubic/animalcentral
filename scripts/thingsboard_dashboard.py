"""Writes thingsboard/animalcentral-dashboard.json: a ThingsBoard dashboard for the devices `push thingsboard` makes.

    uv run --env-file .env python scripts/thingsboard_dashboard.py            # reads the widgets from localhost:8080
    uv run --env-file .env python scripts/thingsboard_dashboard.py --url http://pi.local:8080 --upload

Import the JSON in ThingsBoard (Dashboards, +, Import dashboard), or pass --upload to create it, or update the one
with the same title. Every widget starts from the default configuration the ThingsBoard it is read from ships, so
the file matches that version (the committed one: CE 4.4.1); only the data sources, keys and layout are ours.

The dashboard shows every device of type animal-tag (all teams' tags on the tenant):
- Tracks: a route map of each animal's fixes in the dashboard's time window (default the last 30 days), one colour
  per animal, with a popup per fix (time, Argos class, QC flags, battery).
- Your tags: one row per animal with its species and latest fix, Argos class and battery voltage.
- Alarms: the open and cleared alarms of the animals (the alert rules), with acknowledge and clear.
- Battery: each collar's main battery voltage over the time window (tags whose vendor reports one).
Needs TB_API_KEY (a tenant administrator's API key) in the environment.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import uuid
from pathlib import Path
from typing import Any

import httpx

OUT = Path(__file__).resolve().parents[1] / "thingsboard" / "animalcentral-dashboard.json"
TITLE = "animalcentral: your tags"
DEVICE_TYPE = "animal-tag"  # animalcentral.thingsboard.DEVICE_TYPE
DAY_MS = 86_400_000
# One colour per animal on the map, picked from its name so it stays the same between loads. Two animals can still
# share one; the multiplier keeps the demo's seven apart.
PALETTE = ["#c2185b", "#1565c0", "#2e7d32", "#ef6c00", "#6a1b9a", "#00838f", "#5d4037", "#f9a825", "#283593",
           "#9e9d24", "#c62828", "#455a64"]
COLOUR_FUNCTION = ("var palette = " + json.dumps(PALETTE) + ";\nvar name = (data && data.entityName) || '';\n"
                   "var h = 0;\nfor (var i = 0; i < name.length; i++) { h = (h * 47 + name.charCodeAt(i)) % 9973; }\n"
                   "return palette[h % palette.length];")
FIX_TOOLTIP = ("<b>${entityName}</b> (${species})<br/>${ts:yyyy-MM-dd HH:mm} UTC<br/><b>Position:</b> ${latitude:4}, "
               "${longitude:4}<br/><b>Argos class:</b> ${loc_quality}<br/><b>QC flags:</b> ${qc_flags}<br/>"
               "<b>Battery:</b> ${battery_v:2} V")


def ident(name: str) -> str:
    """A stable id per name, so regenerating the file changes nothing that did not change."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"animalcentral:dashboard:{name}"))


def key(name: str, kind: str = "timeseries", label: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"name": name, "type": kind, "label": label or name, "color": "#2196f3", "settings": {}, **extra}


def defaults(tb: httpx.Client, fqn: str) -> tuple[dict[str, Any], dict[str, Any]]:
    widget = tb.get("/api/widgetType", params={"fqn": f"system.{fqn}"})
    widget.raise_for_status()
    descriptor = widget.json()["descriptor"]
    config = descriptor["defaultConfig"]
    return descriptor, json.loads(config) if isinstance(config, str) else config


def tracks(tb: httpx.Client, alias: str) -> tuple[str, dict[str, Any]]:
    descriptor, config = defaults(tb, "route_map")
    trip = copy.deepcopy(config["settings"]["trips"][0])
    trip.update(dsType="entity", dsLabel="Your tags", dsEntityAliasId=alias, dsDeviceId=None, dsFilterId=None,
                xKey=key("latitude"), yKey=key("longitude"),
                additionalDataKeys=[key("loc_quality"), key("qc_flags"), key("battery_v"),
                                    key("species", "attribute")],
                showPath=True, pathStrokeWeight=3, usePathDecorator=False, showPoints=True, pointSize=5,
                rotateMarker=False, markerType="shape")
    colour = {"type": "function", "color": PALETTE[0], "colorFunction": COLOUR_FUNCTION}
    trip["pathStrokeColor"] = copy.deepcopy(colour)
    trip["pointColor"] = copy.deepcopy(colour)
    trip["markerShape"] = {"shape": "markerShape1", "size": 30, "color": copy.deepcopy(colour)}
    trip["label"] = {"show": True, "type": "pattern", "pattern": "${entityName}"}
    trip["tooltip"].update(type="pattern", pattern=FIX_TOOLTIP)
    trip["pointTooltip"] = {**trip.get("pointTooltip", {}), "show": True, "trigger": "click", "autoclose": True,
                            "type": "pattern", "pattern": FIX_TOOLTIP}
    config["settings"].update(trips=[trip], fitMapBounds=True, useDefaultCenterPosition=False)
    config["settings"]["tripTimeline"]["showTimelineControl"] = False
    config.update(title="Tracks", showTitle=True, useDashboardTimewindow=True, displayTimewindow=True,
                  datasources=[])
    return "system.route_map", config | {"_descriptor": descriptor}


def your_tags(tb: httpx.Client, alias: str) -> tuple[str, dict[str, Any]]:
    descriptor, config = defaults(tb, "cards.entities_table")
    config["datasources"] = [{"type": "entity", "name": None, "entityAliasId": alias, "filterId": None, "dataKeys": [
        key("species", "attribute", "Species"), key("vendor", "attribute", "Vendor"),
        key("latitude", label="Latitude", decimals=4), key("longitude", label="Longitude", decimals=4),
        key("loc_quality", label="Argos class"), key("battery_v", label="Battery (V)", decimals=2)]}]
    config["settings"].update(entitiesTitle="Your tags", displayEntityName=True, displayEntityLabel=False,
                              displayEntityType=False, defaultSortOrder="entityName")
    config.update(title="Your tags", showTitle=False)
    return "system.cards.entities_table", config | {"_descriptor": descriptor}


def alarms(tb: httpx.Client, alias: str) -> tuple[str, dict[str, Any]]:
    descriptor, config = defaults(tb, "alarm_widgets.alarms_table")
    config["alarmSource"] = {**config["alarmSource"], "type": "entity", "entityAliasId": alias, "filterId": None}
    config["settings"].update(alarmsTitle="Alarms (your alert rules)", allowAcknowledgment=True, allowClear=True)
    # Alarms are filtered by when ThingsBoard created them: a year, so a quiet season still shows its alarms.
    config.update(title="Alarms", useDashboardTimewindow=False,
                  timewindow={"selectedTab": 0, "realtime": {"realtimeType": 0, "timewindowMs": 365 * DAY_MS}})
    return "system.alarm_widgets.alarms_table", config | {"_descriptor": descriptor}


def battery(tb: httpx.Client, alias: str) -> tuple[str, dict[str, Any]]:
    descriptor, config = defaults(tb, "time_series_chart")
    config["datasources"] = [{"type": "entity", "name": None, "entityAliasId": alias, "filterId": None,
                              "dataKeys": [key("battery_v", label="${entityName}", units="V", decimals=2)]}]
    config["settings"]["yAxes"]["default"].update(units="V", decimals=2, label="Main battery")
    config.update(title="Battery", showTitle=True, useDashboardTimewindow=True, units="V", decimals=2)
    return "system.time_series_chart", config | {"_descriptor": descriptor}


# (builder, col, row, sizeX, sizeY) on ThingsBoard's 24-column grid
LAYOUT = [(tracks, 0, 0, 16, 11), (your_tags, 16, 0, 8, 11), (alarms, 0, 11, 13, 7), (battery, 13, 11, 11, 7)]


def dashboard(tb: httpx.Client) -> dict[str, Any]:
    alias = ident("alias:animal-tags")
    widgets, placed = {}, {}
    for build, col, row, size_x, size_y in LAYOUT:
        fqn, config = build(tb, alias)
        descriptor = config.pop("_descriptor")
        wid = ident(f"widget:{build.__name__}")
        widgets[wid] = {"id": wid, "typeFullFqn": fqn, "type": descriptor["type"], "sizeX": size_x, "sizeY": size_y,
                        "row": row, "col": col, "config": config}
        placed[wid] = {"sizeX": size_x, "sizeY": size_y, "row": row, "col": col}
    return {"title": TITLE, "configuration": {
        "description": "The tags animalcentral pushes (device type animal-tag): tracks, latest fixes, alarms from "
                       "the alert rules, and battery voltage. Made by scripts/thingsboard_dashboard.py.",
        "entityAliases": {alias: {"id": alias, "alias": "Your tags", "filter": {
            "type": "deviceType", "resolveMultiple": True, "deviceTypes": [DEVICE_TYPE], "deviceNameFilter": ""}}},
        "filters": {},
        "widgets": widgets,
        "states": {"default": {"name": TITLE, "root": True, "layouts": {"main": {"widgets": placed, "gridSettings": {
            "backgroundColor": "#eeeeee", "columns": 24, "margin": 10, "outerMargin": True,
            "backgroundSizeMode": "100%", "autoFillHeight": True, "mobileAutoFillHeight": False,
            "mobileRowHeight": 70}}}}},
        "timewindow": {"selectedTab": 0, "realtime": {"realtimeType": 0, "interval": 1000,
                                                      "timewindowMs": 30 * DAY_MS},
                       "aggregation": {"type": "NONE", "limit": 50000}},
        "settings": {"stateControllerId": "entity", "showTitle": True, "showDashboardsSelect": True,
                     "showEntitiesSelect": False, "showDashboardTimewindow": True, "showDashboardExport": True,
                     "toolbarAlwaysOpen": True}}}


def upload(tb: httpx.Client, board: dict[str, Any]) -> str:
    """Creates the dashboard, or updates the one with the same title (keeping its id, so links still work)."""
    found = tb.get("/api/tenant/dashboards", params={"pageSize": 100, "page": 0, "textSearch": TITLE}).json()["data"]
    same = next((d for d in found if d["title"] == TITLE), None)
    if same:
        current = tb.get(f"/api/dashboard/{same['id']['id']}").json()
        board = {**board, "id": current["id"], "version": current.get("version")}
    saved = tb.post("/api/dashboard", json=board)
    saved.raise_for_status()
    return saved.json()["id"]["id"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--url", default="http://localhost:8080", help="ThingsBoard to read the widgets from")
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--upload", action="store_true", help="also create or update the dashboard there")
    args = parser.parse_args()
    key_value = os.environ.get("TB_API_KEY")
    if not key_value:
        raise SystemExit("set TB_API_KEY (a tenant administrator's API key), e.g. uv run --env-file .env ...")
    with httpx.Client(base_url=args.url.rstrip("/"), headers={"X-Authorization": f"ApiKey {key_value}"},
                      timeout=30) as tb:
        board = dashboard(tb)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(board, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
        if args.upload:
            print(f"uploaded: {args.url.rstrip('/')}/dashboards/{upload(tb, board)}")


if __name__ == "__main__":
    main()
