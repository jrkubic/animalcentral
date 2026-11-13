"""Wildlife Computers Data Portal API (docs/vendor-formats.md §1, "Data Portal API"). UNVERIFIED LIVE: no account.

`get_deployments` lists the account's deployments with their last update time; each one whose tag (Ptt or DeployID)
is in the team file and that changed since the cursor is downloaded with `download_deployment` as the portal zip,
which the import reads like a zip given on the command line. The cursor is {deployment id: last_update_date}.
"""
from __future__ import annotations

import hashlib
import hmac
import zipfile
from datetime import datetime
from urllib.parse import urlencode
from xml.etree import ElementTree

from animalcentral.feeds.common import FeedClient, FeedError, Pull
from animalcentral.team_import import zip_inputs

URL = "https://my.wildlifecomputers.com/services/"


def sign(body: bytes, secret: str) -> str:
    """X-Hash: lowercase hex HMAC-SHA256 of the exact body bytes, keyed with the secret key."""
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _text(node: ElementTree.Element, path: str) -> str | None:
    found = node.find(path)
    return (found.text or "").strip() or None if found is not None else None


def deployments(xml: bytes) -> list[dict[str, str | None]]:
    """The deployments in a get_deployments response: id, deploy_id, ptt and last_update (epoch seconds)."""
    # The stdlib parser (expat >= 2.4) limits entity expansion and resolves no external entities, which covers what
    # a vendor's XML could do to us; defusedxml would add a dependency for no further protection here.
    root = ElementTree.fromstring(xml)
    if root.tag != "data":  # the layout is reconstructed from clients: fail loudly rather than pull nothing
        raise FeedError(f"get_deployments returned <{root.tag}>, not <data>")
    return [{"id": _text(d, "id"), "deploy_id": _text(d, "deploy_id"), "ptt": _text(d, "argos/ptt_decimal"),
             "last_update": _text(d, "last_update_date")} for d in root.findall("deployment")]


class Client(FeedClient):
    vendor = "wildlife_computers"
    roles = ("access_key_env", "secret_key_env")

    def _post(self, fields: dict[str, str]) -> bytes:
        body = urlencode(fields).encode("ascii")  # the bytes signed are the bytes sent
        resp = self.http.post(URL, content=body, headers={
            "Content-Type": "application/x-www-form-urlencoded", "X-Access": self.creds["access_key"],
            "X-Hash": sign(body, self.creds["secret_key"])})
        return resp.content

    def _download(self, pull: Pull, d: dict[str, str | None], name: str) -> None:
        data = self._post({"action": "download_deployment", "id": d["id"]})
        try:
            members = list(zip_inputs(f"wildlife_computers:{name}.zip", data))
        except zipfile.BadZipFile:  # WC clients retry corrupt zips; this deployment's cursor stays, so we do too
            raise FeedError(f"deployment {d['id']} did not download as a zip") from None
        for item in members:
            pull.add(item, d["id"])
        if d["last_update"]:
            pull.advances[d["id"]] = d["last_update"]

    def _pull(self, pull: Pull, now: datetime) -> None:
        tags = set(self.tags())
        listed = deployments(self._post({"action": "get_deployments"}))
        mine = [d for d in listed if d["id"] and {d["ptt"], d["deploy_id"]} & tags]
        changed = 0
        for d in mine:
            # No last_update_date: download every time (the import changes nothing when nothing changed).
            if d["last_update"] and pull.base.get(d["id"]) == d["last_update"]:
                continue
            name = d["deploy_id"] or d["ptt"] or d["id"]
            changed += self.attempt(pull, f"deployment {name}", lambda d=d, name=name: self._download(pull, d, name))
        pull.note = f"{changed} of {len(mine)} deployments changed ({len(listed)} on the account)"
