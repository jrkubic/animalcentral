"""ArgosWS SOAP `getCsv` (docs/vendor-formats.md §3, "ArgosWS SOAP"). UNVERIFIED LIVE: no account.

One call per program (`program` in [feeds.argos]) or, without one, per platform in the team file. ArgosWS keeps 20
days of history, so the window is `nbDaysFromNow` days: from a day before the cursor (the newest location date
pulled) to now, at most 20. The CSV comes back XML-escaped in the SOAP `<return>` element and is imported as the
getCsv text the Argos parser reads. The cursor is {"program:<n>" | "platform:<id>": newest location date}.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from typing import Any
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from animalcentral.feeds.common import FeedClient, FeedError, Pull, advance, dump_cursor, latest
from animalcentral.team_import import Input
from animalcentral.vendors import argos

URL = "https://ws-argos.cls.fr/argosDws/services/DixService"
TYPES = "http://service.dataxmldistribution.argos.cls.fr/types"
MAX_DAYS = 20
# The `<return>` element, whatever its prefix, in a plain or multipart/related (XOP) response.
RETURN = re.compile(r"<(?:[\w.-]+:)?return(?:\s[^>]*)?>(.*?)</(?:[\w.-]+:)?return>", re.S)
FAULT = re.compile(r"<(?:[\w.-]+:)?(?:Reason|faultstring)\b[^>]*>(.*?)</", re.S)
NO_DATA, AUTH = "4", "3"  # error codes in the payload (from client comments; partly UNVERIFIED)


def envelope(fields: list[tuple[str, str]]) -> bytes:
    """A SOAP 1.2 csvRequest, fields in the schema's order and XML-escaped (a password may hold & or <)."""
    body = "".join(f"<typ:{k}>{escape(v)}</typ:{k}>" for k, v in fields)
    return (f'<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope" xmlns:typ="{TYPES}">'
            f"<soap:Header/><soap:Body><typ:csvRequest>{body}</typ:csvRequest></soap:Body></soap:Envelope>"
            ).encode("utf-8")


def unwrap(response: str, check: str = "the Argos username and password") -> str:
    """The getCsv text from a SOAP response. An error payload (`<data><errors><error code=..>`) raises, except
    code 4 (no data), which is an empty result. `check` names what to check when the login is refused."""
    m = RETURN.search(response)
    if not m:
        fault = FAULT.search(response)
        detail = f": {fault.group(1).strip()[:200]}" if fault else ""
        raise FeedError(f"argos: the getCsv response has no <return> element{detail}")
    # Parsing the element (rather than unescaping by hand) also decodes numeric references and CDATA. The stdlib
    # parser resolves no external entities and limits entity expansion (expat >= 2.4).
    text = ElementTree.fromstring(f"<return>{m.group(1)}</return>").text or ""
    if text.lstrip().startswith("<"):
        errors = ElementTree.fromstring(text.strip()).iter("error")
        codes = [(e.get("code"), (e.text or "").strip()) for e in errors]
        if codes and all(code == NO_DATA for code, _ in codes):
            return ""
        if any(code == AUTH for code, _ in codes):
            raise FeedError(f"argos: ArgosWS refused the credentials (error 3): check {check}")
        raise FeedError("argos: ArgosWS error " + "; ".join(f"{c}: {msg[:200]}" for c, msg in codes or [("?", "")]))
    return text


class Client(FeedClient):
    vendor = "argos"
    roles = ("username_env", "password_env")

    def targets(self) -> list[tuple[str, str, list]]:
        """(cursor key, request field, value, deployments) for each call."""
        if self.settings.get("program"):
            return [(f"program:{self.settings['program']}", "programNumber", self.settings["program"],
                     self.deployments())]
        return [(f"platform:{tag}", "platformId", tag, [d for d in self.deployments() if d.tag == tag])
                for tag in self.tags()]

    def _get_csv(self, field: str, value: str, days: int) -> str:
        fields = [("username", self.creds["username"]), ("password", self.creds["password"]), (field, value),
                  ("nbDaysFromNow", str(days)), ("displayLocation", "true"), ("displayDiagnostic", "true"),
                  ("showHeader", "true")]
        resp = self.http.post(URL, content=envelope(fields),
                              headers={"Content-Type": 'application/soap+xml; charset=utf-8; action="getCsv"'})
        return unwrap(resp.text, self.check)

    def _pull(self, cursor: dict[str, Any], now: datetime) -> Pull:
        inputs, found, notes = [], {}, []
        for key, field, value, deployments in self.targets():
            if not deployments:
                continue
            start = self.window_start(cursor.get(key), deployments, now)
            earliest = now - timedelta(days=MAX_DAYS)
            if start is None or all(d.deploy_off is not None and d.deploy_off <= earliest for d in deployments):
                continue  # ended, or ended before the oldest day ArgosWS still holds
            days = max(1, math.ceil((now - start) / timedelta(days=1)))
            if days > MAX_DAYS:
                notes.append(f"{key} limited to {MAX_DAYS} days (older data: import a file)")
                days = MAX_DAYS
            text = self._get_csv(field, value, days)
            if not text.strip():
                continue
            inputs.append(Input(f"argos:{key}.csv", text.encode("utf-8"), True))
            found.update(latest(argos.parse_getcsv(text).fixes, key=key))
        merged = advance(cursor, found)
        note = "; ".join([f"{len(inputs)} of {len(self.targets())} calls returned data", *notes])
        return Pull(inputs, dump_cursor(merged) if merged != cursor else None, vendor="argos", note=note)
