"""Kinéis (CLS Telemetry API) `/retrieve-bulk` (docs/vendor-formats.md §4, "API"). UNVERIFIED LIVE: no account.

An OIDC password-grant token (`client_id=api-telemetry`), then `POST /retrieve-bulk` for the team's devices
(`deviceRefs` = the team file's Kinéis tags), each from a day before its own cursor (the newest message time pulled
for it) to now, page by page with `after = endCursor` until `hasNextPage` is false. The pages are imported as the
retrieve-bulk JSON the Kinéis parser reads, byte for byte, so message ids above 2^53 are never rounded. The cursor
is {deviceRef: newest message time}.
"""
from __future__ import annotations

from datetime import date, datetime

from animalcentral.feeds.common import FeedClient, FeedError, Pull
from animalcentral.http import HttpError
from animalcentral.team_import import Input
from animalcentral.vendors import kineis

TOKEN_URL = "https://account.groupcls.com/auth/realms/cls/protocol/openid-connect/token"
API = "https://api.groupcls.com/telemetry/api/v1"
PAGE_SIZE = 1000  # the maximum page size is not published (UNVERIFIED)
MAX_PAGES = 1000  # a server that never ends its paging fails the pull instead of looping forever


def stamp(ts: datetime) -> str:
    """`YYYY-MM-DDTHH:mm:ss.SSSZ`, the form the spec gives for fromDatetime/toDatetime."""
    return ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z"


class Client(FeedClient):
    vendor = "kineis"
    roles = ("username_env", "password_env")

    def _token(self) -> str:
        try:
            resp = self.http.post(TOKEN_URL, data={"grant_type": "password", "client_id": "api-telemetry",
                                                   "username": self.creds["username"],
                                                   "password": self.creds["password"]})
        except HttpError as exc:
            raise self.login_refused(exc) from None
        token = resp.json().get("access_token")
        if not token:
            raise FeedError(f"the token endpoint answered without an access token: check {self.check}")
        self.secrets.add(token)
        return token

    def _page(self, body: dict) -> str:
        """One page's text. The token is renewed once if it expired mid-pull (tokens last minutes)."""
        def post() -> str:
            return self.http.post(f"{API}/retrieve-bulk", json=body,
                                  headers={"Authorization": f"Bearer {self.token}"}).text
        try:
            return post()
        except HttpError as exc:
            if exc.status != 401:
                raise
        self.token = self._token()
        return post()

    def _bulk(self, pull: Pull, devices: list[str], start: datetime, now: datetime) -> None:
        query = {"retrieveDoppler": True, "retrieveGpsLoc": True, "retrieveMetadata": True, "deviceRefs": devices,
                 "fromDatetime": stamp(start), "toDatetime": stamp(now), "datetimeFormat": "DATETIME"}
        pages, after, latest = [], None, {}
        for _ in range(MAX_PAGES):
            pagination = {"first": PAGE_SIZE, **({"after": after} if after else {})}
            text = self._page({"pagination": pagination, **query})
            data = kineis.load(text)  # big integers stay strings, as in the parser
            if not isinstance(data, dict) or not isinstance(data.get("contents"), list):
                raise FeedError("retrieve-bulk did not return {contents, pageInfo}")
            if data["contents"]:
                pages.append(text)
            for m in data["contents"]:
                ref = str(m.get("deviceRef")) if isinstance(m, dict) else None
                try:
                    ts = kineis.when(m, "msg") if ref in devices else None
                except ValueError:  # the parser skips that message's date too
                    ts = None
                if ts and (ref not in latest or ts > latest[ref]):
                    latest[ref] = ts
            matched = [m for m in data["contents"] if isinstance(m, dict) and str(m.get("deviceRef")) in devices]
            if data["contents"] and not matched:  # imported, but nothing to move a cursor: worth a look
                pull.warnings.append(f"devices {', '.join(devices)}: a page of {len(data['contents'])} messages "
                                     "matched none of the devices asked for (deviceRef missing or different); they "
                                     "are imported, but no cursor moved")
            info = data.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                break
            if not info.get("endCursor") or info["endCursor"] == after:
                raise FeedError("retrieve-bulk says there is another page but gives no new endCursor")
            after = info["endCursor"]
        else:
            raise FeedError(f"retrieve-bulk paged past {MAX_PAGES} pages")
        # The parser reads a list of pages: joining the page texts keeps every number exactly as sent.
        if pages:
            pull.add(Input(f"kineis:retrieve-bulk-{'-'.join(devices)}.json", f"[{','.join(pages)}]".encode("utf-8"),
                           True), *devices)
        for ref, ts in latest.items():
            self.advance(pull, ref, ts, now)

    def _pull(self, pull: Pull, now: datetime) -> None:
        pull.vendor = "kineis"
        # A cursor per device, so a device added to the team file (or a deploy_on moved earlier) gets its own
        # history. Devices whose windows start on the same day share a request, from the earliest of their starts.
        groups: dict[date, list[tuple[str, datetime]]] = {}
        for tag in self.tags():
            start = self.window_start(pull.base.get(tag), [d for d in self.deployments() if d.tag == tag], now)
            if start is not None:
                groups.setdefault(start.date(), []).append((tag, start))
        if not groups:
            pull.note = "no Kinéis device to ask for"
            return
        self.token = self._token()
        for day in sorted(groups):
            devices = [tag for tag, _ in groups[day]]
            start = min(s for _, s in groups[day])
            self.attempt(pull, f"devices {', '.join(devices)}",
                         lambda devices=devices, start=start: self._bulk(pull, devices, start, now))
        pull.note = f"{len(groups)} requests for {sum(len(g) for g in groups.values())} devices"
