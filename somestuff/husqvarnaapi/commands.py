"""Request bodies of the Automower Connect REST API.

Request models are strict (unknown fields are rejected, value ranges are
enforced) so that mistakes fail locally instead of at Husqvarna.  Use the
methods of :class:`somestuff.husqvarnaapi.client.AutomowerClient` rather than building
these by hand.
"""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from somestuff.husqvarnaapi._base import RequestModel
from somestuff.husqvarnaapi.enums import HeadlightMode

#: Duration of an action in minutes.
Minutes = Annotated[int, Field(ge=1, le=65_000)]
#: External reason codes reserved for Developer Portal applications.
ExternalReason = Annotated[int, Field(ge=200_000, le=299_999)]
#: Longest park duration that may be combined with an external reason.
MAX_PARK_MINUTES_WITH_EXTERNAL_REASON: int = 1_500


# --- actions -----------------------------------------------------------------


class DurationAttributes(RequestModel):
    """Attributes of an action that runs for a number of minutes."""

    duration: Minutes


class StartInWorkAreaAttributes(RequestModel):
    """Attributes of :class:`StartInWorkArea`."""

    work_area_id: int = Field(ge=0)
    #: The spec marks this required, its description says the mower continues
    #: forever if it is omitted.
    duration: Minutes | None = None


class ParkAttributes(RequestModel):
    """Attributes of :class:`Park`: a duration, an external reason, or both."""

    duration: Minutes | None = None
    #: Only honoured by mowers with work areas; removed automatically after 25 h.
    external_reason: ExternalReason | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.duration is None and self.external_reason is None:
            raise ValueError("Park needs a duration, an external reason, or both")
        if (
            self.external_reason is not None
            and self.duration is not None
            and self.duration > MAX_PARK_MINUTES_WITH_EXTERNAL_REASON
        ):
            raise ValueError(
                f"with an external reason the duration is limited to {MAX_PARK_MINUTES_WITH_EXTERNAL_REASON} minutes"
            )
        return self


class Start(RequestModel):
    """Start mowing for a number of minutes (planner override ``FORCE_MOW``)."""

    type: Literal["Start"] = "Start"
    attributes: DurationAttributes


class StartInWorkArea(RequestModel):
    """Start mowing in a specific work area."""

    type: Literal["StartInWorkArea"] = "StartInWorkArea"
    attributes: StartInWorkAreaAttributes


class ResumeSchedule(RequestModel):
    """Remove any planner override and return to the calendar."""

    type: Literal["ResumeSchedule"] = "ResumeSchedule"


class Pause(RequestModel):
    """Pause the mower."""

    type: Literal["Pause"] = "Pause"


class Park(RequestModel):
    """Drive to the charging station and park for a number of minutes."""

    type: Literal["Park"] = "Park"
    attributes: ParkAttributes


class ParkUntilNextSchedule(RequestModel):
    """Park until the next calendar task starts."""

    type: Literal["ParkUntilNextSchedule"] = "ParkUntilNextSchedule"


class ParkUntilFurtherNotice(RequestModel):
    """Park until started manually again; the mode becomes ``HOME``."""

    type: Literal["ParkUntilFurtherNotice"] = "ParkUntilFurtherNotice"


#: Everything that can be posted to ``/mowers/{id}/actions``.
type MowerAction = Annotated[
    Start | StartInWorkArea | ResumeSchedule | Pause | Park | ParkUntilNextSchedule | ParkUntilFurtherNotice,
    Field(discriminator="type"),
]


class ActionRequest(RequestModel):
    """Body of ``POST /mowers/{id}/actions``."""

    data: MowerAction


# --- calendar ----------------------------------------------------------------


class CalendarTaskInput(RequestModel):
    """A weekly recurring mowing window to be written to the mower."""

    #: Start time in minutes after midnight.
    start: int = Field(ge=0, le=1439)
    #: Duration in minutes.
    duration: int = Field(ge=1, le=1440)
    monday: bool = False
    tuesday: bool = False
    wednesday: bool = False
    thursday: bool = False
    friday: bool = False
    saturday: bool = False
    sunday: bool = False
    #: Required by the work area calendar endpoint.
    work_area_id: int | None = Field(default=None, ge=0)


class CalendarAttributes(RequestModel):
    """The complete calendar; tasks that are left out get deleted."""

    tasks: tuple[CalendarTaskInput, ...]


class CalendarData(RequestModel):
    """``data`` of a calendar request."""

    type: Literal["calendar"] = "calendar"
    attributes: CalendarAttributes


class CalendarRequest(RequestModel):
    """Body of ``POST /mowers/{id}/calendar`` and ``.../workAreas/{id}/calendar``."""

    data: CalendarData


# --- settings ----------------------------------------------------------------


class HeadlightInput(RequestModel):
    """Headlight setting."""

    mode: HeadlightMode


class Timer(RequestModel):
    """Sets the mower clock.  Write-only: the clock cannot be read back."""

    #: Epoch seconds; must be within 24 hours of the current UTC time.
    date_time: int
    #: IANA name (recommended) or ``GMT+2`` style offset; needed by mowers
    #: without work areas, ignored otherwise.
    time_zone: str | None = None


class SettingsAttributes(RequestModel):
    """Settings to change; at least one has to be given."""

    #: 1-9.  Do not use on work area mowers (550 EPOS, Ceora).
    cutting_height: int | None = Field(default=None, ge=1, le=9)
    headlight: HeadlightInput | None = None
    timer: Timer | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.cutting_height is None and self.headlight is None and self.timer is None:
            raise ValueError("at least one setting has to be given")
        return self


class SettingsData(RequestModel):
    """``data`` of a settings request."""

    type: Literal["settings"] = "settings"
    attributes: SettingsAttributes


class SettingsRequest(RequestModel):
    """Body of ``POST /mowers/{id}/settings``."""

    data: SettingsData


# --- stay-out zones ------------------------------------------------------------


class StayOutZoneAttributes(RequestModel):
    """Attributes of a stay-out zone update."""

    enable: bool


class StayOutZoneData(RequestModel):
    """``data`` of a stay-out zone update."""

    id: UUID
    type: Literal["stayOutZone"] = "stayOutZone"
    attributes: StayOutZoneAttributes


class StayOutZoneRequest(RequestModel):
    """Body of ``PATCH /mowers/{id}/stayOutZones/{stayOutId}``."""

    data: StayOutZoneData


# --- work areas ----------------------------------------------------------------


class WorkAreaAttributesInput(RequestModel):
    """Attributes of a work area that can be changed; at least one has to be given."""

    #: Percent.
    cutting_height: int | None = Field(default=None, ge=0, le=100)
    enable: bool | None = None
    name: str | None = Field(default=None, max_length=32)
    orientation: int | None = Field(default=None, ge=0, le=1800)
    #: 0 parallel, 600 triangle, 900 square.
    orientation_shift: int | None = Field(default=None, ge=0, le=1800)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.model_fields_set or all(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError("at least one work area attribute has to be given")
        return self


class WorkAreaData(RequestModel):
    """``data`` of a work area update."""

    id: int = Field(ge=0)
    type: Literal["workArea"] = "workArea"
    attributes: WorkAreaAttributesInput


class WorkAreaRequest(RequestModel):
    """Body of ``PATCH /mowers/{id}/workAreas/{workAreaId}``."""

    data: WorkAreaData


# --- profiles ------------------------------------------------------------------


class ProfileAttributes(RequestModel):
    """Attributes of a profile."""

    name: str


class ProfileData(RequestModel):
    """``data`` of a profile request."""

    type: Literal["profile"] = "profile"
    attributes: ProfileAttributes


class ProfileRequest(RequestModel):
    """Body of ``POST /mowers/{id}/profiles`` and ``PATCH .../profiles/current``."""

    data: ProfileData
