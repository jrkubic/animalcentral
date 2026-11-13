"""Kinéis (CLS Telemetry API) `/retrieve-bulk` (docs/vendor-formats.md §4, "API"). UNVERIFIED LIVE: no account.

An OIDC password-grant token (`client_id=api-telemetry`), then `POST /retrieve-bulk` for the team's devices
(`deviceRefs` = the team file's Kinéis tags) from a day before the cursor (the newest message time pulled) to now,
page by page with `after = endCursor` until `hasNextPage` is false. The pages are imported as the retrieve-bulk JSON
the Kinéis parser reads, byte for byte, so message ids above 2^53 are never rounded. The cursor is
{"messages": newest message time}.
"""
from __future__ import annotations

from datetime import datetime

from animalcentral.feeds.common import FeedClient, FeedError, Pull
from animalcentral.http import HttpError
from animalcentral.team_import import Input
from animalcentral.vendors import kineis

TOKEN_URL = "https://account.groupcls.com/auth/realms/cls/protocol/openid-connect/token"
API = "https://api.groupcls.com/telemetry/api/v1"
PAGE_SIZE = 1000  # the maximum page size is not published (UNVERIFIED)
MAX_PAGES = 1000  # a server that never ends its paging fails the pull instead of looping forever
CURSOR = "messages"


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

    def _page(self, token: str, body: dict) -> tuple[str, str]:
        """One page's text, and the token used (renewed once if it expired mid-pull: tokens last minutes)."""
        def post(t: str) -> str:
            return self.http.post(f"{API}/retrieve-bulk", json=body, headers={"Authorization": f"Bearer {t}"}).text
        try:
            return post(token), token
        except HttpError as exc:
            if exc.status != 401:
                raise
        token = self._token()
        return post(token), token

    def _bulk(self, pull: Pull, token: str, start: datetime, now: datetime) -> None:
        query = {"retrieveDoppler": True, "retrieveGpsLoc": True, "retrieveMetadata": True, "deviceRefs": self.tags(),
                 "fromDatetime": stamp(start), "toDatetime": stamp(now), "datetimeFormat": "DATETIME"}
        pages, after, latest = [], None, None
        for _ in range(MAX_PAGES):
            pagination = {"first": PAGE_SIZE, **({"after": after} if after else {})}
            text, token = self._page(token, {"pagination": pagination, **query})
            data = kineis.load(text)  # big integers stay strings, as in the parser
            if not isinstance(data, dict) or not isinstance(data.get("contents"), list):
                raise FeedError("retrieve-bulk did not return {contents, pageInfo}")
            if data["contents"]:
                pages.append(text)
            for m in data["contents"]:
                try:
                    ts = kineis.when(m, "msg") if isinstance(m, dict) else None
                except ValueError:  # the parser skips that message's date too
                    ts = None
                latest = max(latest, ts) if latest and ts else (ts or latest)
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
            pull.add(Input("kineis:retrieve-bulk.json", f"[{','.join(pages)}]".encode("utf-8"), True), CURSOR)
        self.advance(pull, CURSOR, latest, now)
        pull.note = f"{len(pages)} pages with messages, from {stamp(start)}"

    def _pull(self, pull: Pull, now: datetime) -> None:
        pull.vendor = "kineis"
        deployments = self.deployments()
        if not deployments:
            pull.note = "no Kinéis deployments in the team file"
            return
        start = self.window_start(pull.base.get(CURSOR), deployments, now)
        if start is None:
            pull.note = "no Kinéis deployment to ask for"
            return
        token = self._token()
        self.attempt(pull, f"devices {', '.join(self.tags())}", lambda: self._bulk(pull, token, start, now))
