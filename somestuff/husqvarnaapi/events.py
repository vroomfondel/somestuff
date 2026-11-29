"""Events of the Automower Connect WebSocket (``wss://ws.openapi.husqvarna.dev/v1``).

Since 2025-03-03 only the ``*-event-v2`` events are sent; the old
``status-event``, ``positions-event`` and ``settings-event`` are gone.

Every v2 event is ``{"id": <mower uuid>, "type": ..., "attributes": {<group>: {...}}}``
and carries only one group of values, which may be partial.  Use
:func:`parse_event` to turn a raw frame into a typed event and
:func:`apply_event` to fold an event into the last known
:class:`~somestuff.husqvarnaapi.models.MowerAttributes`.
"""

import json
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, JsonValue, TypeAdapter, ValidationError

from somestuff.husqvarnaapi._base import ApiModel
from somestuff.husqvarnaapi.enums import Activity, InactiveReason, Mode, RestrictedReason, State
from somestuff.husqvarnaapi.models import (
    MAX_POSITIONS,
    Calendar,
    Headlight,
    Message,
    MowerAttributes,
    MowerState,
    Planner,
    PlannerOverride,
    Position,
    Settings,
)
from somestuff.husqvarnaapi.timeutil import to_milliseconds

# --- payloads ------------------------------------------------------------------


class BatteryUpdate(ApiModel):
    """Payload of :class:`BatteryEvent`."""

    battery_percent: int | None = None
    remaining_charging_time: int | None = None


class MowerStateUpdate(ApiModel):
    """Payload of :class:`MowerStateEvent`; only changed values may be present."""

    mode: Mode | None = None
    activity: Activity | None = None
    inactive_reason: InactiveReason | None = None
    state: State | None = None
    error_code: int | None = None
    is_error_confirmable: bool | None = None
    #: Mower-local timestamp; the WebSocket documents seconds (REST: milliseconds).
    error_code_timestamp: int | None = None
    #: Work area the mower is heading to; work area mowers only.
    work_area_id: int | None = None


class PlannerUpdate(ApiModel):
    """Payload of :class:`PlannerEvent`; only changed values may be present."""

    #: Mower-local timestamp; the WebSocket documents seconds (REST: milliseconds).
    next_start_timestamp: int | None = None
    override: PlannerOverride | None = None
    restricted_reason: RestrictedReason | None = None
    external_reason: int | None = None


class CuttingHeightUpdate(ApiModel):
    """Payload of :class:`CuttingHeightEvent`."""

    #: 1-9.  Note the key: REST calls this ``settings.cuttingHeight``.
    height: int


# --- attribute wrappers ----------------------------------------------------------


class BatteryEventAttributes(ApiModel):
    battery: BatteryUpdate


class CalendarEventAttributes(ApiModel):
    calendar: Calendar


class CuttingHeightEventAttributes(ApiModel):
    cutting_height: CuttingHeightUpdate


class HeadlightsEventAttributes(ApiModel):
    headlight: Headlight


class MessageEventAttributes(ApiModel):
    message: Message


class MowerStateEventAttributes(ApiModel):
    mower: MowerStateUpdate


class PlannerEventAttributes(ApiModel):
    planner: PlannerUpdate


class PositionEventAttributes(ApiModel):
    position: Position


# --- events --------------------------------------------------------------------


class BatteryEvent(ApiModel):
    """The battery level changed."""

    id: UUID
    type: Literal["battery-event-v2"]
    attributes: BatteryEventAttributes


class CalendarEvent(ApiModel):
    """The calendar changed; carries the complete new calendar."""

    id: UUID
    type: Literal["calendar-event-v2"]
    attributes: CalendarEventAttributes


class CuttingHeightEvent(ApiModel):
    """The cutting height changed."""

    id: UUID
    type: Literal["cuttingHeight-event-v2"]
    attributes: CuttingHeightEventAttributes


class HeadlightsEvent(ApiModel):
    """The headlight mode changed."""

    id: UUID
    type: Literal["headlights-event-v2"]
    attributes: HeadlightsEventAttributes


class MessageEvent(ApiModel):
    """The mower raised a diagnostic message."""

    id: UUID
    type: Literal["message-event-v2"]
    attributes: MessageEventAttributes


class MowerStateEvent(ApiModel):
    """Mode, activity, state or error of the mower changed."""

    id: UUID
    type: Literal["mower-event-v2"]
    attributes: MowerStateEventAttributes


class PlannerEvent(ApiModel):
    """The planner (next start, override, restriction) changed."""

    id: UUID
    type: Literal["planner-event-v2"]
    attributes: PlannerEventAttributes


class PositionEvent(ApiModel):
    """The mower reported a new GPS position (one per event)."""

    id: UUID
    type: Literal["position-event-v2"]
    attributes: PositionEventAttributes


class ConnectionEvent(ApiModel):
    """Sent once right after connecting; does not follow the common event shape."""

    ready: bool
    connection_id: str | None = None


class UnknownEvent(ApiModel):
    """A frame that is valid JSON but not a known event (the API got ahead of us)."""

    _report_unknown_fields = False

    #: The ``type`` of the event, if it had one.
    type: str | None = None
    #: The complete decoded frame.
    raw: JsonValue


#: All events that concern a specific mower.
type MowerEvent = Annotated[
    BatteryEvent
    | CalendarEvent
    | CuttingHeightEvent
    | HeadlightsEvent
    | MessageEvent
    | MowerStateEvent
    | PlannerEvent
    | PositionEvent,
    Field(discriminator="type"),
]

#: Everything :func:`parse_event` can return.
type StreamEvent = (
    BatteryEvent
    | CalendarEvent
    | CuttingHeightEvent
    | HeadlightsEvent
    | MessageEvent
    | MowerStateEvent
    | PlannerEvent
    | PositionEvent
    | ConnectionEvent
    | UnknownEvent
)

#: Events that change :class:`~somestuff.husqvarnaapi.models.MowerAttributes`.
type StateEvent = (
    BatteryEvent | CalendarEvent | CuttingHeightEvent | HeadlightsEvent | MowerStateEvent | PlannerEvent | PositionEvent
)

_mower_event_adapter: TypeAdapter[MowerEvent] = TypeAdapter(MowerEvent)

#: The ``type`` values :func:`parse_event` understands.
KNOWN_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "battery-event-v2",
        "calendar-event-v2",
        "cuttingHeight-event-v2",
        "headlights-event-v2",
        "message-event-v2",
        "mower-event-v2",
        "planner-event-v2",
        "position-event-v2",
    }
)


def parse_event(frame: str | bytes) -> StreamEvent:
    """Parses a raw WebSocket text frame into a typed event.

    Unknown event types and known events with an unexpected payload do not
    raise; they are returned as :class:`UnknownEvent` so that a consumer can
    log or forward them.

    Args:
        frame: The frame as received from the WebSocket.

    Returns:
        The typed event.

    Raises:
        ValueError: If the frame is not valid JSON.
    """
    decoded: JsonValue = json.loads(frame)
    if not isinstance(decoded, dict):
        return UnknownEvent(raw=decoded)

    event_type: JsonValue = decoded.get("type")
    if not isinstance(event_type, str):
        if "ready" in decoded:
            try:
                return ConnectionEvent.model_validate(decoded)
            except ValidationError:
                pass
        return UnknownEvent(raw=decoded)

    if event_type not in KNOWN_EVENT_TYPES:
        return UnknownEvent(type=event_type, raw=decoded)

    try:
        return _mower_event_adapter.validate_python(decoded)
    except ValidationError:
        return UnknownEvent(type=event_type, raw=decoded)


def _merge[M: ApiModel](current: M, update: ApiModel) -> M:
    """Returns ``current`` with every value that is set in ``update`` replaced."""
    changes: dict[str, object] = {
        name: getattr(update, name) for name in update.model_fields_set if getattr(update, name) is not None
    }
    return current.model_copy(update=changes)


def apply_event(state: MowerAttributes, event: StateEvent) -> MowerAttributes:
    """Folds a WebSocket event into the last known mower data.

    Mower-local timestamps are normalised to milliseconds, the unit used by
    the REST API, so that the resulting state does not mix units.

    Args:
        state: The last known data of the mower the event belongs to.
        event: The event to apply.

    Returns:
        A new :class:`~somestuff.husqvarnaapi.models.MowerAttributes`; ``state`` is not modified.
    """
    match event:
        case BatteryEvent():
            return state.model_copy(update={"battery": _merge(state.battery, event.attributes.battery)})

        case MowerStateEvent():
            mower: MowerState = _merge(state.mower, event.attributes.mower)
            if mower.error_code_timestamp is not None:
                mower = mower.model_copy(update={"error_code_timestamp": to_milliseconds(mower.error_code_timestamp)})
            return state.model_copy(update={"mower": mower})

        case PlannerEvent():
            planner: Planner = _merge(state.planner, event.attributes.planner)
            if planner.next_start_timestamp is not None:
                planner = planner.model_copy(
                    update={"next_start_timestamp": to_milliseconds(planner.next_start_timestamp)}
                )
            return state.model_copy(update={"planner": planner})

        case CalendarEvent():
            return state.model_copy(update={"calendar": event.attributes.calendar})

        case CuttingHeightEvent():
            settings: Settings = state.settings or Settings()
            return state.model_copy(
                update={
                    "settings": settings.model_copy(update={"cutting_height": event.attributes.cutting_height.height})
                }
            )

        case HeadlightsEvent():
            settings = state.settings or Settings()
            return state.model_copy(
                update={"settings": settings.model_copy(update={"headlight": event.attributes.headlight})}
            )

        case PositionEvent():
            positions: tuple[Position, ...] = (event.attributes.position, *(state.positions or ()))
            return state.model_copy(update={"positions": positions[:MAX_POSITIONS]})
