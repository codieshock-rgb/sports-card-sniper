"""Small HTTP helper: retries with exponential backoff, honours Retry-After, never logs secrets."""
from __future__ import annotations

import logging
import random
import time
from typing import Any, Callable

import requests

log = logging.getLogger(__name__)

RETRY_STATUS = {429, 500, 502, 503, 504}


class RateLimited(Exception):
    """The remote API told us to stop (HTTP 429 after retries)."""


def request_with_retry(method: str, url: str, *, session: requests.Session | None = None,
                       max_retries: int = 3, backoff: float = 1.5, timeout: float = 25,
                       sleep: Callable[[float], None] = time.sleep, **kwargs: Any) -> requests.Response:
    """Send a request, retrying network errors and 429/5xx with exponential backoff + jitter.

    Returns the final Response (which may still be an error status for 4xx). Raises
    RateLimited if every attempt was rate limited, or the last RequestException.
    """
    sess = session or requests
    last_exc: Exception | None = None
    resp: requests.Response | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = sess.request(method, url, timeout=timeout, **kwargs)
        except requests.RequestException as exc:
            last_exc = exc
            resp = None
            log.warning("HTTP %s %s failed (%s), attempt %d", method, _safe(url), exc.__class__.__name__, attempt + 1)
        else:
            if resp.status_code not in RETRY_STATUS:
                return resp
            log.warning("HTTP %s %s -> %s, attempt %d", method, _safe(url), resp.status_code, attempt + 1)
        if attempt == max_retries:
            break
        wait = backoff * (2 ** attempt) + random.uniform(0, 0.5)
        if resp is not None:
            ra = resp.headers.get("Retry-After")
            if ra:
                try:
                    wait = max(wait, min(float(ra), 60.0))
                except ValueError:
                    pass
        sleep(wait)
    if resp is not None:
        if resp.status_code == 429:
            raise RateLimited(f"rate limited by {_safe(url)}")
        return resp
    assert last_exc is not None
    raise last_exc


def _safe(url: str) -> str:
    """Strip query strings (may carry tokens) and bot tokens from URLs before logging."""
    base = url.split("?", 1)[0]
    if "api.telegram.org/bot" in base:
        return "https://api.telegram.org/bot***/" + base.rsplit("/", 1)[-1]
    return base
