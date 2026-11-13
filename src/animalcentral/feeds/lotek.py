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

from animalcentral.feeds.common import FeedClient, FeedError, Pull, newest, utc_text
from animalcentral.http import HttpError
from animalcentral.team import iso_z
from animalcentral.team_import import Input
from animalcentral.vendors import lotek

BASE = "https://webservice.lotek.com/API"
# Web Service CSV column <- API field ([COLLAR], [BCTW], [BIOHUB]). The API's FixType is a code whose labels are not
# public, so `Fix Status` stays blank (the parser then calls the fix "GPS"); no-fix positions are 0/0 ([PNX]),
# which the parser drops. PDOP goes to DOP, as the CSV export's single DOP column.
COLUMNS = {"Device Name": "DevName", "Device ID": "DeviceID", "Date & Time [GMT]": "RecDateTime",
           "Latitude": "Latitude", "Longitude": "Longitude", "Altitude": "Altitude", "DOP": "PDOP",
           "Temp [C]": "Temperature", "Main [V]": "MainV", "Back [V]": "BkUpV"}


def rec_time(value: str) -> str:
    """RecDateTime as ISO UTC. Its format is UNVERIFIED: ISO (what Json.NET writes) is taken as is, and a slash date
    is read month-first, as .NET's en-US default writes it. Decided here, once for the API, so a window whose days are
    all 12 or less cannot leave the parser unable to tell day from month. A value that does not read is passed on for
    the parser to count as a bad date."""
    try:
        return iso_z(lotek.parse_datetime(value, day_first=False))
    except ValueError:
        return value


def rows(positions: list[dict[str, Any]], device: str) -> list[dict[str, str]]:
    """API positions as Web Service CSV rows."""
    out = []
    for p in positions:
        row = {column: "" if p.get(field) is None else str(p[field]) for column, field in COLUMNS.items()}
        row["Device ID"] = row["Device ID"] or device
        row["Date & Time [GMT]"] = rec_time(row["Date & Time [GMT]"])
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
            raise FeedError(f"the login answered without an access token: check {self.check}")
        self.secrets.add(token)
        return token

    def _device(self, pull: Pull, token: str, tag: str, start: datetime, now: datetime) -> None:
        resp = self.http.get(f"{BASE}/gps", params={"deviceId": tag, "dtStart": utc_text(start),
                                                   "dtEnd": utc_text(now)},
                             headers={"Authorization": f"Bearer {token}"})
        positions = resp.json()
        if not isinstance(positions, list):
            raise FeedError("gps did not return a list of positions")
        if not positions:
            return
        text = to_csv(rows(positions, tag))
        pull.add(Input(f"lotek:{tag}.csv", text.encode("utf-8"), True), tag)
        self.advance(pull, tag, newest(lotek.parse(text).fixes), now)

    def _pull(self, pull: Pull, now: datetime) -> None:
        pull.vendor = "lotek"
        windows = [(tag, self.window_start(pull.base.get(tag), [d for d in self.deployments() if d.tag == tag], now))
                   for tag in self.tags()]
        windows = [(tag, start) for tag, start in windows if start is not None]  # ended or not started: skip
        if not windows:
            pull.note = "no device to ask"
            return
        token = self._login()
        for tag, start in windows:
            self.attempt(pull, f"device {tag}", lambda tag=tag, start=start: self._device(pull, token, tag, start, now))
        pull.note = f"{len(windows)} devices asked, {len(pull.inputs)} with positions"
