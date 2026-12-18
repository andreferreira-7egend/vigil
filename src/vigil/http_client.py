"""Minimal stdlib HTTP JSON/form client with explicit error context."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

_TRANSIENT_STATUSES = frozenset({429, 502, 503, 504})


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """Normalized HTTP response."""

    status: int
    headers: dict[str, str]
    body: bytes

    def header(self, name: str) -> str | None:
        """Case-insensitive header lookup."""
        return self.headers.get(name.lower())

    def text(self) -> str:
        """Decode body as UTF-8."""
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        """Decode body as JSON."""
        return json.loads(self.body.decode("utf-8"))


class HttpError(RuntimeError):
    """Raised when an HTTP request returns an unexpected status code."""

    def __init__(
        self,
        status: int,
        url: str,
        body: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.url = url
        self.body = body
        self.headers = headers or {}
        snippet = body.strip().replace("\n", " ")[:240]
        super().__init__(f"HTTP {status} from {url}: {snippet}")


class HttpTransport(Protocol):
    """Callable transport interface so tests can inject fake HTTP responses."""

    def __call__(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float = 20.0,
    ) -> HttpResponse: ...


def urllib_transport(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 20.0,
) -> HttpResponse:
    """Default stdlib HTTP transport over urllib.request."""
    req = urllib.request.Request(url, data=body, method=method)
    for key, val in (headers or {}).items():
        if key.lower() in {"authorization", "x-goog-api-key"}:
            req.add_unredirected_header(key, val)
        else:
            req.add_header(key, val)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return HttpResponse(status=int(resp.status), headers=resp_headers, body=resp.read())
    except urllib.error.HTTPError as err:
        resp_headers = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
        err_body = err.read()
        if err.code == 304:
            return HttpResponse(status=304, headers=resp_headers, body=err_body)
        raise HttpError(
            int(err.code),
            url,
            err_body.decode("utf-8", errors="replace"),
            resp_headers,
        ) from err


def _retry_delay(err: HttpError, attempt: int, backoff_base: float) -> float:
    raw = err.headers.get("retry-after", "").strip()
    if raw.isdigit():
        return min(float(raw), 10.0)
    return float(backoff_base * float(2**attempt))


def request_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    form_body: dict[str, str] | None = None,
    timeout: float = 20.0,
    retries: int = 2,
    backoff_base: float = 0.4,
    sleep: Callable[[float], None] = time.sleep,
    transport: HttpTransport = urllib_transport,
) -> HttpResponse:
    """Send an HTTP request with bounded retry on transient 429/5xx responses."""
    hdrs = dict(headers or {})
    raw: bytes | None = None
    if json_body is not None:
        raw = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif form_body is not None:
        raw = urllib.parse.urlencode(form_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")

    for attempt in range(retries + 1):
        try:
            return transport(url, method=method, headers=hdrs, body=raw, timeout=timeout)
        except HttpError as err:
            if err.status not in _TRANSIENT_STATUSES or attempt >= retries:
                raise
            sleep(_retry_delay(err, attempt, backoff_base))
    raise AssertionError("unreachable")
