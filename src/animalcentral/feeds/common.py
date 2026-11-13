"""Shared by the feed clients: credentials from the environment, secret redaction, cursors and the pull result.

A client pulls what is new since its cursor and returns it in the form the vendor parsers read (design §4), so
`watch` stores it through the same import path as a file. Every error a client raises is a FeedError whose text
has been through redaction: no key, password or token reaches a log, an ops.ingest_run message or a traceback.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import quote, quote_plus
from xml.sax.saxutils import escape

from animalcentral.http import Http, HttpError
from animalcentral.mappers.common import parse_ts
from animalcentral.team import Deployment, Team, iso_z
from animalcentral.team_import import Input

# Satellite data arrive late (store and forward, reprocessing), so time windows start a day before the cursor; the
# import is idempotent, so the overlap costs a re-read, never a duplicate.
OVERLAP = timedelta(days=1)
AUTH_STATUS = {401, 403}
LOGIN_REFUSED = {400, 401, 403}  # an OAuth2 token endpoint answers a wrong password with 400 invalid_grant
MASK = "***"


class FeedError(RuntimeError):
    """A feed failed. The message is already redacted."""


class Secrets:
    """Values that must never appear in error text, in the spellings they could appear in: as given, URL-encoded
    (form bodies, query strings), XML-escaped as the SOAP body sends it and with quote entities, and JSON-escaped
    (an error body that echoes a request field)."""

    def __init__(self) -> None:
        self._values: set[str] = set()

    def add(self, *values: str | None) -> None:
        for v in values:
            if v:
                self._values |= {v, quote(v, safe=""), quote_plus(v), escape(v),
                                 escape(v, {'"': "&quot;", "'": "&apos;"}), json.dumps(v)[1:-1],
                                 json.dumps(v, ensure_ascii=False)[1:-1]}

    def redact(self, text: str) -> str:
        for v in sorted(self._values, key=len, reverse=True):  # longest first, so a value inside another goes too
            text = text.replace(v, MASK)
        return text


@dataclass
class Pull:
    inputs: list[Input] = field(default_factory=list)  # what to import, in the form the vendor parsers read
    cursor: str | None = None  # the cursor to store once the import has committed; None keeps the old one
    vendor: str | None = None  # the parser to use; None lets the import detect it (a WC zip's other files)
    note: str = ""  # for the per-feed summary line


def load_cursor(text: str | None) -> dict[str, Any]:
    """A feed cursor is a JSON object. One that cannot be read counts as none: the next pull starts over, which the
    idempotent import absorbs."""
    try:
        value = json.loads(text) if text else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def dump_cursor(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), sort_keys=True)


def utc_text(ts: datetime) -> str:
    """`YYYY-MM-DDTHH:MM:SSZ`, the form the clients send in query windows."""
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FeedClient:
    """One vendor's live client. Subclasses set `vendor` and `roles` (the [feeds.<vendor>] settings that name
    environment variables) and implement `_pull`."""

    vendor = ""
    roles: tuple[str, ...] = ()

    def __init__(self, team: Team, settings: Mapping[str, str], http: Http, env: Mapping[str, str] | None = None):
        self.team, self.settings, self.http = team, settings, http
        self.secrets = Secrets()
        env = os.environ if env is None else env
        names = [settings[r] for r in self.roles]
        missing = [n for n in names if not env.get(n)]
        if missing:
            raise FeedError(f"{self.vendor}: set {' and '.join(missing)} in the environment (named in "
                            f"[feeds.{self.vendor}] of the team file)")
        self.creds = {r.removesuffix("_env"): env[settings[r]] for r in self.roles}
        self.secrets.add(*self.creds.values())
        http.redact = self.secrets.redact

    @property
    def check(self) -> str:
        """What to check after the server refuses the login: the variable names, never their values."""
        return " and ".join(self.settings[r] for r in self.roles)

    def login_refused(self, exc: HttpError) -> FeedError | HttpError:
        """What a failed login raises: a clear "check credentials" error when the server refused them."""
        if exc.status in LOGIN_REFUSED:
            return FeedError(f"{self.vendor}: the login was refused (HTTP {exc.status}): check {self.check}")
        return exc

    def deployments(self) -> list[Deployment]:
        return [d for d in self.team.deployments if d.vendor == self.vendor]

    def tags(self) -> list[str]:
        return sorted({d.tag for d in self.deployments()})

    def window_start(self, last: str | None, deployments: list[Deployment], now: datetime) -> datetime | None:
        """Where a time window starts: a day before the last fix pulled, else the first deploy_on. None when there
        is nothing to ask for: every deployment ended before that, or none has started yet (a window must not end
        before it starts)."""
        first = min(d.deploy_on for d in deployments)
        try:
            start = parse_ts(last) - OVERLAP if last else first
        except (TypeError, ValueError):  # unreadable or blank: start from the deployment
            start = first
        start = max(start, first)
        if start >= now:
            return None
        if all(d.deploy_off is not None and d.deploy_off <= start for d in deployments):
            return None
        return start

    def pull(self, cursor: str | None, now: datetime) -> Pull:
        """Everything new since `cursor`. Any failure comes out as a FeedError with secrets masked, and without
        the original exception chained (its text, or a request in its frame, could hold them)."""
        try:
            return self._pull(load_cursor(cursor), now)
        except FeedError as exc:
            message = self.secrets.redact(str(exc))
        except HttpError as exc:
            if exc.status in AUTH_STATUS:
                message = (f"{self.vendor}: the server refused the credentials (HTTP {exc.status}): check "
                           f"{self.check}")
            else:
                message = f"{self.vendor}: {self.secrets.redact(str(exc))}"
        except Exception as exc:  # a malformed response: say what, never with a secret in it
            message = f"{self.vendor}: {type(exc).__name__}: {self.secrets.redact(str(exc))}"
        raise FeedError(message) from None

    def _pull(self, cursor: dict[str, Any], now: datetime) -> Pull:
        raise NotImplementedError


def latest(fixes: list[dict], key: str | None = None) -> dict[str, str]:
    """{tag (or `key` for all): ISO time of the newest fix}, for cursors."""
    out: dict[str, datetime] = {}
    for f in fixes:
        k = key or f["tag"]
        out[k] = max(out.get(k, f["ts"]), f["ts"])
    return {k: iso_z(v) for k, v in out.items()}


def advance(cursor: Mapping[str, Any], found: Mapping[str, str]) -> dict[str, Any]:
    """The cursor moved forward to the newest times found; a time never moves back (an overlap re-reads older
    fixes)."""
    out = dict(cursor)
    for key, value in found.items():
        try:
            older = parse_ts(out[key]) if isinstance(out.get(key), str) else None
        except ValueError:
            older = None
        if older is None or parse_ts(value) > older:
            out[key] = value
    return out
