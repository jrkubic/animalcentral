"""Lotek Web Service API (docs/vendor-formats.md §2, "Web Service API"). UNVERIFIED LIVE: no account.

Logs in with the OAuth2 password grant, then asks `gps` for each device's positions between a day before its cursor
and now. The JSON positions are written out as rows of the Web Service CSV export, so the Lotek parser does all
the normalising (dates, no-fix rows, 0/0, extras) exactly as for a downloaded file. The cursor is
{device id: time of the newest fix}.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime
from typing import Any

from animalcentral.feeds.common import FeedClient, FeedError, Pull, advance, dump_cursor, latest, utc_text
from animalcentral.http import HttpError
from animalcentral.team_import import Input
from animalcentral.vendors import lotek

BASE = "https://webservice.lotek.com/API"
# Web Service CSV column <- API field ([COLLAR], [BCTW], [BIOHUB]). The API's FixType is a code whose labels are not
# public, so `Fix Status` stays blank (the parser then calls the fix "GPS"); no-fix positions are 0/0 ([PNX]),
# which the parser drops. PDOP goes to DOP, as the CSV export's single DOP column.
COLUMNS = {"Device Name": "DevName", "Device ID": "DeviceID", "Date & Time [GMT]": "RecDateTime",
           "Latitude": "Latitude", "Longitude": "Longitude", "Altitude": "Altitude", "DOP": "PDOP",
           "Temp [C]": "Temperature", "Main [V]": "MainV", "Back [V]": "BkUpV"}


def rows(positions: list[dict[str, Any]], device: str) -> list[dict[str, str]]:
    """API positions as Web Service CSV rows."""
    out = []
    for p in positions:
        row = {column: "" if p.get(field) is None else str(p[field]) for column, field in COLUMNS.items()}
        row["Device ID"] = row["Device ID"] or device
        out.append(row)
    return out


def to_csv(table: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(COLUMNS), lineterminator="\n")
    writer.writeheader()
    writer.writerows(table)
    return buf.getvalue()


class Client(FeedClient):
    vendor = "lotek"
    roles = ("username_env", "password_env")

    def _login(self) -> str:
        try:
            resp = self.http.post(f"{BASE}/user/login", data={"grant_type": "password",
                                                               "username": self.creds["username"],
                                                               "password": self.creds["password"]})
        except HttpError as exc:
            raise self.login_refused(exc) from None
        token = resp.json().get("access_token")
        if not token:
            raise FeedError(f"lotek: the login answered without an access token: check {self.check}")
        self.secrets.add(token)
        return token

    def _pull(self, cursor: dict[str, Any], now: datetime) -> Pull:
        token, inputs, found = None, [], {}
        devices = 0
        for tag in self.tags():
            start = self.window_start(cursor.get(tag), [d for d in self.deployments() if d.tag == tag], now)
            if start is None:
                continue  # every deployment of this device has ended
            token = token or self._login()
            resp = self.http.get(f"{BASE}/gps", params={"deviceId": tag, "dtStart": utc_text(start),
                                                       "dtEnd": utc_text(now)},
                                 headers={"Authorization": f"Bearer {token}"})
            positions = resp.json()
            if not isinstance(positions, list):
                raise FeedError(f"lotek: gps for device {tag} did not return a list of positions")
            devices += 1
            if not positions:
                continue
            text = to_csv(rows(positions, tag))
            inputs.append(Input(f"lotek:{tag}.csv", text.encode("utf-8"), True))
            found.update(latest(lotek.parse(text).fixes, key=tag))
        merged = advance(cursor, found)
        note = f"{devices} devices asked, {len(inputs)} with positions"
        return Pull(inputs, dump_cursor(merged) if merged != cursor else None, vendor="lotek", note=note)
