"""Minimal JSON-over-HTTP client with retries. Sends no contact details."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

USER_AGENT = "region-atlas/0.1"
RETRY_STATUS = {429, 500, 502, 503, 504}


class SourceError(Exception):
    """A source could not be read; callers record it as a gap."""


def request(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    body: Any = None,
    headers: dict[str, str] | None = None,
    retries: int = 3,
    timeout: float = 60,
) -> bytes:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params, safe=':|,*<>')}"
    data = json.dumps(body).encode() if body is not None else None
    merged = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    if data is not None:
        merged["Content-Type"] = "application/json"
    last: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=merged)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload: bytes = resp.read()
                return payload
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code not in RETRY_STATUS:
                break
            wait = float(exc.headers.get("Retry-After") or 2 ** (attempt + 1))
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last = exc
            wait = 2 ** (attempt + 1)
        if attempt < retries:
            time.sleep(min(wait, 60))
    raise SourceError(f"{type(last).__name__}: {last} ({url[:200]})")


def get_json(url: str, **kwargs: Any) -> Any:
    return json.loads(request(url, **kwargs))
