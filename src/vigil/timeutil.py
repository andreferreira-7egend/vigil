"""Shared UTC timestamp and lookback window helpers."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

_DURATION_RE = re.compile(r"^(\d+)([smhd])$")
_UNITS = {
    "s": "seconds",
    "m": "minutes",
    "h": "hours",
    "d": "days",
}


def utc_now() -> datetime:
    """Return current UTC datetime."""
    return datetime.now(tz=UTC)


def format_iso_utc(dt: datetime) -> str:
    """Format a datetime as an RFC 3339 UTC timestamp (`...Z`)."""
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as RFC 3339."""
    return format_iso_utc(utc_now())


def parse_iso(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_since(spec: str, *, now: datetime | None = None) -> datetime:
    """Parse either a relative duration (`30m`, `24h`, `7d`) or ISO timestamp."""
    ref = now or utc_now()
    match = _DURATION_RE.match(spec.strip().lower())
    if match:
        amount = int(match.group(1))
        unit = _UNITS[match.group(2)]
        return ref - timedelta(**{unit: amount})
    return parse_iso(spec)


def resolve_since(
    explicit_since: datetime | None,
    cursor_iso: str | None,
    *,
    lookback_hours: int,
    overlap_minutes: int = 0,
    now: datetime | None = None,
) -> datetime:
    """Compute the query lower-bound timestamp from explicit override, cursor, or lookback."""
    if explicit_since is not None:
        return explicit_since.astimezone(UTC)
    if cursor_iso:
        return parse_iso(cursor_iso) - timedelta(minutes=overlap_minutes)
    ref = now or utc_now()
    return ref - timedelta(hours=lookback_hours)
