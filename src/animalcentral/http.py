"""A small HTTP client: polite throttling, retries with backoff, clear errors."""
from __future__ import annotations

import math
import time
from typing import Any, Callable

import httpx

RETRY_STATUS = {429, 500, 502, 503, 504}
RETRY_AFTER_STATUS = {429, 503}
MAX_RETRY_AFTER = 60.0
USER_AGENT = "animalcentral/0.1 (research prototype)"


class HttpError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class Http:
    def __init__(
        self,
        *,
        min_interval: float = 0.0,
        retries: int = 4,
        timeout: float = 120.0,
        auth: tuple[str, str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        follow_redirects: bool = True,
    ):
        # Clients that send keys in their own headers (feeds) turn redirects off: httpx strips Authorization on a
        # redirect to another host, but not custom headers such as X-Access.
        self._client = httpx.Client(
            timeout=timeout, auth=auth, follow_redirects=follow_redirects, headers={"User-Agent": USER_AGENT}
        )
        self._min_interval = min_interval
        self._retries = retries
        # Masks secrets in an error body before it is cut to length, so a secret straddling the cut cannot leak
        # half-spelt. Feed clients set it to their Secrets.redact.
        self.redact: Callable[[str], str] = lambda text: text
        self._sleep = sleep
        self._last: float | None = None

    def close(self) -> None:
        self._client.close()

    def get(self, url: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None
            ) -> httpx.Response:
        return self.request("GET", url, params=params, headers=headers)

    def post(self, url: str, *, data: dict[str, Any] | None = None, content: bytes | str | None = None,
             json: Any = None, headers: dict[str, str] | None = None) -> httpx.Response:
        """A POST, retried like a GET. Only for requests that read (the vendor APIs' queries and logins), so a
        retry cannot do anything twice. Error messages name the URL, never the body."""
        return self.request("POST", url, data=data, content=content, json=json, headers=headers)

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        kwargs = {k: v for k, v in kwargs.items() if v is not None}
        timed_out = False
        for attempt in range(self._retries + 1):
            if self._last is not None:
                wait = self._min_interval - (time.monotonic() - self._last)
                if wait > 0:
                    self._sleep(wait)
            self._last = time.monotonic()
            delay: float = 2**attempt
            try:
                resp = self._client.request(method, url, **kwargs)
            except httpx.TimeoutException as exc:
                # A timeout is retried once at most: a slow server rarely gets faster on its own.
                if timed_out or attempt == self._retries:
                    raise HttpError(f"{method} {url} timed out: {exc}") from exc
                timed_out = True
            except httpx.TransportError as exc:
                if attempt == self._retries:
                    raise HttpError(f"{method} {url} failed: {exc}") from exc
            except httpx.RequestError as exc:
                # TooManyRedirects, DecodingError, ...: retrying will not change the outcome.
                raise HttpError(f"{method} {url} failed: {exc}") from exc
            else:
                # has_redirect_location, not is_redirect: a 304 Not Modified (a conditional GET) is a 3xx too
                if resp.has_redirect_location and not self._client.follow_redirects:
                    raise HttpError(f"{method} {url} was redirected ({resp.status_code}); redirects are not "
                                    "followed for this client", resp.status_code)
                if resp.status_code not in RETRY_STATUS:
                    if resp.status_code >= 400:
                        body = self.redact(resp.text)[:200]
                        raise HttpError(f"{method} {resp.url} returned {resp.status_code}: {body}", resp.status_code)
                    return resp
                if attempt == self._retries:
                    raise HttpError(
                        f"{method} {resp.url} returned {resp.status_code} after {attempt + 1} tries", resp.status_code
                    )
                if resp.status_code in RETRY_AFTER_STATUS:
                    retry_after = _retry_after_seconds(resp.headers.get("Retry-After"))
                    if retry_after is not None:
                        delay = retry_after
            self._sleep(delay)
        raise AssertionError("unreachable")


def _retry_after_seconds(value: str | None) -> float | None:
    """A numeric Retry-After header in seconds, capped; None if absent or not a number (e.g. an HTTP date)."""
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, MAX_RETRY_AFTER)
