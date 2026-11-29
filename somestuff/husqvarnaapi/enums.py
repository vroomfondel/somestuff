"""Enumerations of the Automower Connect API.

Values are taken from the OpenAPI spec (``swagger.yml``), the AsyncAPI spec of
the WebSocket and the "status description and error codes" page.  Where those
sources disagree the union is used.  All enums are tolerant, see
:class:`somestuff.husqvarnaapi._base.TolerantStrEnum`.
"""

from somestuff.husqvarnaapi._base import TolerantStrEnum


class Mode(TolerantStrEnum):
    """Operating mode of the mower."""

    #: Mow until low battery, go home, charge, leave and continue.
    MAIN_AREA = "MAIN_AREA"
    #: Mow until empty battery or for a limited time, then stop in the garden.
    SECONDARY_AREA = "SECONDARY_AREA"
    #: Go home and park forever.
    HOME = "HOME"
    #: Like ``MAIN_AREA`` with shorter times and without blade operation.
    DEMO = "DEMO"
    #: Point of interest.
    POI = "POI"
    UNKNOWN = "UNKNOWN"


class Activity(TolerantStrEnum):
    """What the mower is physically doing right now."""

    UNKNOWN = "UNKNOWN"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    MOWING = "MOWING"
    #: Heading to the charging station.
    GOING_HOME = "GOING_HOME"
    #: Charging because it has to (its own decision); a restricted mower
    #: reports ``PARKED_IN_CS`` even while charging.
    CHARGING = "CHARGING"
    #: Leaving the charging station, heading to a starting point.
    LEAVING = "LEAVING"
    PARKED_IN_CS = "PARKED_IN_CS"
    #: Stopped in the garden, e.g. manual mode after the task completed.
    STOPPED_IN_GARDEN = "STOPPED_IN_GARDEN"


class InactiveReason(TolerantStrEnum):
    """Why the mower is currently inactive."""

    NONE = "NONE"
    #: Planning a path or a work area.
    PLANNING = "PLANNING"
    #: Waiting for a satellite fix (EPOS).
    SEARCHING_FOR_SATELLITES = "SEARCHING_FOR_SATELLITES"


class State(TolerantStrEnum):
    """Operational state of the mower."""

    UNKNOWN = "UNKNOWN"
    #: Listed in the status description page, not in the OpenAPI enum.
    NOT_APPLICABLE = "NOT_APPLICABLE"
    PAUSED = "PAUSED"
    #: Operating according to the selected mode, see :class:`Activity`.
    IN_OPERATION = "IN_OPERATION"
    WAIT_UPDATING = "WAIT_UPDATING"
    WAIT_POWER_UP = "WAIT_POWER_UP"
    #: Currently not allowed to mow, see :class:`RestrictedReason`.
    RESTRICTED = "RESTRICTED"
    OFF = "OFF"
    #: Stopped and cannot be started remotely.
    STOPPED = "STOPPED"
    #: Temporary error; the mower resumes by itself once it is resolved.
    ERROR = "ERROR"
    #: Has to be fixed and confirmed.
    FATAL_ERROR = "FATAL_ERROR"
    ERROR_AT_POWER_UP = "ERROR_AT_POWER_UP"


class OverrideAction(TolerantStrEnum):
    """Planner override that takes precedence over the calendar."""

    NOT_ACTIVE = "NOT_ACTIVE"
    #: No more mowing within the current task; resumes with the next task.
    FORCE_PARK = "FORCE_PARK"
    #: Mow for a given time, then revert to the calendar.
    FORCE_MOW = "FORCE_MOW"


class RestrictedReason(TolerantStrEnum):
    """Why the planner currently restricts the mower from mowing."""

    NONE = "NONE"
    #: Returned by the live API although it is not part of the spec enum.
    NOT_APPLICABLE = "NOT_APPLICABLE"
    #: No calendar task right now.
    WEEK_SCHEDULE = "WEEK_SCHEDULE"
    #: Somebody forced the mower to park.
    PARK_OVERRIDE = "PARK_OVERRIDE"
    #: The grass is short enough.
    SENSOR = "SENSOR"
    #: Maximum mowing time per day used up.
    DAILY_LIMIT = "DAILY_LIMIT"
    #: A firmware update is being transferred.
    FOTA = "FOTA"
    #: The frost sensor considers it too cold.
    FROST = "FROST"
    ALL_WORK_AREAS_COMPLETED = "ALL_WORK_AREAS_COMPLETED"
    #: Set by an external integration, see ``Planner.external_reason``.
    EXTERNAL = "EXTERNAL"
    #: Not all available work areas could be completed (REST only).
    WORK_AREA_ABANDONED = "WORK_AREA_ABANDONED"


class HeadlightMode(TolerantStrEnum):
    """Headlight mode; not every model supports every value."""

    ALWAYS_ON = "ALWAYS_ON"
    ALWAYS_OFF = "ALWAYS_OFF"
    EVENING_ONLY = "EVENING_ONLY"
    EVENING_AND_NIGHT = "EVENING_AND_NIGHT"


class Severity(TolerantStrEnum):
    """Severity of a diagnostic message."""

    FATAL = "FATAL"
    ERROR = "ERROR"
    WARNING = "WARNING"
    INFO = "INFO"
    DEBUG = "DEBUG"
    SW = "SW"
    UNKNOWN = "UNKNOWN"


class WorkAreaType(TolerantStrEnum):
    """Mowing pattern of a work area."""

    #: Cuts the boundary of an area (PRO mowers).
    BOUNDARY = "BOUNDARY"
    RANDOM = "RANDOM"
    SYSTEMATIC = "SYSTEMATIC"


class CommandType(TolerantStrEnum):
    """``type`` of a command result, depending on the command that was sent."""

    #: Result of an action (start, park, ...).
    CONTROL = "control"
    #: Result of a calendar update.
    TIMETABLE = "Timetable"
    CUTTING_HEIGHT = "cuttingHeight"
    HEADLIGHT = "headlight"
    STAY_OUT_ZONE = "stayOutZone"
