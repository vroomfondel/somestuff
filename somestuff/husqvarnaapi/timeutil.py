"""Helpers for the (inconsistent) timestamps of the Automower Connect API.

Timestamps that originate from the mower (``errorCodeTimestamp``,
``nextStartTimestamp``, message ``time``, work area ``lastTime*``) are anchored
in the mower's **local time**: the value is "time since epoch" as if the local
wall-clock time were UTC.  Only ``metadata.statusTimestamp`` is real UTC.

The unit is inconsistent as well: the REST spec documents milliseconds, the
WebSocket spec seconds, and the live ``/messages`` endpoint returns seconds
although the spec says milliseconds.  Everything here therefore detects the
unit from the magnitude of the value.
"""

import datetime

#: Values above this are milliseconds (3000-01-01 expressed in seconds).
MILLISECONDS_THRESHOLD: int = 32_503_680_000


def to_seconds(timestamp: int | float) -> float:
    """Returns ``timestamp`` in seconds, whether it was given in seconds or milliseconds."""
    seconds: float = float(timestamp)
    return seconds / 1000.0 if seconds > MILLISECONDS_THRESHOLD else seconds


def to_milliseconds(timestamp: int) -> int:
    """Returns ``timestamp`` in milliseconds, whether it was given in seconds or milliseconds."""
    return timestamp if timestamp > MILLISECONDS_THRESHOLD or timestamp <= 0 else timestamp * 1000


def mower_local_to_datetime(timestamp: int | float | None, tz: datetime.tzinfo) -> datetime.datetime | None:
    """Converts a mower-local timestamp into an aware datetime.

    The value is read as UTC and the timezone is then *replaced* (not
    converted) with ``tz``, because the mower reports local wall-clock time.

    Args:
        timestamp: Seconds or milliseconds since epoch in mower local time.
        tz: The timezone the mower is located in.

    Returns:
        An aware datetime, or ``None`` if the timestamp is missing or not positive
        (the API uses ``0`` for "not set").
    """
    if timestamp is None or isinstance(timestamp, bool) or timestamp <= 0:
        return None
    as_utc: datetime.datetime = datetime.datetime.fromtimestamp(to_seconds(timestamp), tz=datetime.timezone.utc)
    return as_utc.replace(tzinfo=tz)


def utc_to_datetime(timestamp: int | float | None) -> datetime.datetime | None:
    """Converts a real UTC timestamp (seconds or milliseconds) into an aware UTC datetime."""
    if timestamp is None or isinstance(timestamp, bool) or timestamp <= 0:
        return None
    return datetime.datetime.fromtimestamp(to_seconds(timestamp), tz=datetime.timezone.utc)
