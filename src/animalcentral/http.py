"""A small HTTP client: polite throttling, retries with backoff, clear errors."""
from __future__ import annotations

import time
from typing import Any, Callable

import httpx

RETRY_STATUS = {429, 500, 502, 503, 504}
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
    ):
        self._client = httpx.Client(
            timeout=timeout, auth=auth, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )
        self._min_interval = min_interval
        self._retries = retries
        self._sleep = sleep
        self._last: float | None = None

    def get(self, url: str, params: dict[str, Any] | None = None) -> httpx.Response:
        for attempt in range(self._retries + 1):
            if self._last is not None:
                wait = self._min_interval - (time.monotonic() - self._last)
                if wait > 0:
                    self._sleep(wait)
            self._last = time.monotonic()
            try:
                resp = self._client.get(url, params=params)
            except httpx.TransportError as exc:
                if attempt == self._retries:
                    raise HttpError(f"GET {url} failed: {exc}") from exc
            else:
                if resp.status_code not in RETRY_STATUS:
                    if resp.status_code >= 400:
                        raise HttpError(
                            f"GET {resp.url} returned {resp.status_code}: {resp.text[:200]}", resp.status_code
                        )
                    return resp
                if attempt == self._retries:
                    raise HttpError(
                        f"GET {resp.url} returned {resp.status_code} after {attempt + 1} tries", resp.status_code
                    )
            self._sleep(2**attempt)
        raise AssertionError("unreachable")
