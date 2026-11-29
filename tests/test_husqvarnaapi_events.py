"""Tests for :mod:`husqvarnaapi.events`: parsing WebSocket frames and applying them."""

import json
from pathlib import Path

import pytest

from somestuff.husqvarnaapi import (
    MAX_POSITIONS,
    Activity,
    BatteryEvent,
    CalendarEvent,
    ConnectionEvent,
    CuttingHeightEvent,
    HeadlightMode,
    HeadlightsEvent,
    MessageEvent,
    Mode,
    MowerAttributes,
    MowerStateEvent,
    OverrideAction,
    PlannerEvent,
    PositionEvent,
    RestrictedReason,
    Severity,
    State,
    StateEvent,
    UnknownEvent,
    apply_event,
    parse_event,
)

MOWER_ID = "00000000-0000-4000-8000-000000000001"


@pytest.fixture()
def state() -> MowerAttributes:
    raw = json.loads((Path(__file__).parent / "fixtures" / "husqvarnaapi" / "mower.json").read_text(encoding="utf8"))
    return MowerAttributes.model_validate(raw["data"]["attributes"])


def _frame(event_type: str, attributes: dict[str, object]) -> str:
    return json.dumps({"id": MOWER_ID, "type": event_type, "attributes": attributes})


def _state_event(event_type: str, attributes: dict[str, object]) -> StateEvent:
    event = parse_event(_frame(event_type, attributes))
    assert not isinstance(event, (UnknownEvent, ConnectionEvent, MessageEvent))
    return event


def test_connection_event() -> None:
    event = parse_event('{"ready": true, "connectionId": "M0hLdeRPjoECHMQ="}')

    assert isinstance(event, ConnectionEvent)
    assert event.ready is True and event.connection_id == "M0hLdeRPjoECHMQ="
    assert event.to_api() == {"ready": True, "connectionId": "M0hLdeRPjoECHMQ="}


def test_unknown_and_malformed_events_do_not_raise() -> None:
    unknown = parse_event(_frame("something-event-v3", {"x": 1}))
    assert isinstance(unknown, UnknownEvent) and unknown.type == "something-event-v3"

    # the old events are no longer sent; they must not be mistaken for anything
    assert isinstance(parse_event(_frame("status-event", {})), UnknownEvent)

    # known type, unexpected payload
    malformed = parse_event(_frame("position-event-v2", {"position": {"latitude": "north"}}))
    assert isinstance(malformed, UnknownEvent) and malformed.type == "position-event-v2"

    assert isinstance(parse_event("[1, 2]"), UnknownEvent)
    with pytest.raises(ValueError):
        parse_event("ping")


def test_battery_event(state: MowerAttributes) -> None:
    event = _state_event("battery-event-v2", {"battery": {"batteryPercent": 77}})
    assert isinstance(event, BatteryEvent)

    updated = apply_event(state, event)

    assert updated.battery.battery_percent == 77
    assert updated.battery.remaining_charging_time == state.battery.remaining_charging_time
    assert state.battery.battery_percent != 77  # input untouched


def test_mower_event_is_merged_and_timestamp_normalised(state: MowerAttributes) -> None:
    event = _state_event(
        "mower-event-v2",
        {"mower": {"activity": "MOWING", "state": "IN_OPERATION", "errorCode": 17, "errorCodeTimestamp": 1715940960}},
    )
    assert isinstance(event, MowerStateEvent)

    updated = apply_event(state, event)

    assert updated.mower.activity is Activity.MOWING
    assert updated.mower.state is State.IN_OPERATION
    assert updated.mower.mode is Mode.HOME  # not part of the event: kept
    assert updated.mower.error_code == 17 and updated.mower.error_description == "Charging station blocked"
    assert updated.mower.error_code_timestamp == 1715940960_000  # WebSocket seconds -> REST milliseconds


def test_planner_event(state: MowerAttributes) -> None:
    event = _state_event(
        "planner-event-v2",
        {
            "planner": {
                "nextStartTimestamp": 1715940960,
                "override": {"action": "FORCE_MOW"},
                "restrictedReason": "PARK_OVERRIDE",
            }
        },
    )
    assert isinstance(event, PlannerEvent)

    updated = apply_event(state, event)

    assert updated.planner.next_start_timestamp == 1715940960_000
    assert updated.planner.override is not None and updated.planner.override.action is OverrideAction.FORCE_MOW
    assert updated.planner.restricted_reason is RestrictedReason.PARK_OVERRIDE


def test_position_event_prepends_and_trims(state: MowerAttributes) -> None:
    assert state.positions is not None and len(state.positions) == MAX_POSITIONS
    event = _state_event("position-event-v2", {"position": {"latitude": 1.5, "longitude": 2.5}})
    assert isinstance(event, PositionEvent)

    updated = apply_event(state, event)

    assert updated.positions is not None and len(updated.positions) == MAX_POSITIONS
    assert (updated.positions[0].latitude, updated.positions[0].longitude) == (1.5, 2.5)
    assert updated.positions[1:] == state.positions[:-1]  # oldest dropped off the end


def test_settings_events(state: MowerAttributes) -> None:
    height = _state_event("cuttingHeight-event-v2", {"cuttingHeight": {"height": 3}})
    lights = _state_event("headlights-event-v2", {"headlight": {"mode": "ALWAYS_OFF"}})
    calendar = _state_event(
        "calendar-event-v2",
        {
            "calendar": {
                "tasks": [
                    {
                        "start": 60,
                        "duration": 120,
                        "monday": True,
                        "tuesday": False,
                        "wednesday": False,
                        "thursday": False,
                        "friday": False,
                        "saturday": False,
                        "sunday": False,
                    }
                ]
            }
        },
    )
    assert isinstance(height, CuttingHeightEvent)
    assert isinstance(lights, HeadlightsEvent)
    assert isinstance(calendar, CalendarEvent)

    updated = apply_event(apply_event(apply_event(state, height), lights), calendar)

    assert updated.settings is not None and updated.settings.cutting_height == 3
    assert updated.settings.headlight is not None and updated.settings.headlight.mode is HeadlightMode.ALWAYS_OFF
    assert updated.calendar is not None and len(updated.calendar.tasks) == 1
    assert updated.calendar.tasks[0].start == 60 and updated.calendar.tasks[0].work_area_id is None


def test_message_event() -> None:
    event = parse_event(
        _frame(
            "message-event-v2",
            {"message": {"time": 1715940960, "code": 25, "severity": "ERROR", "latitude": 57.7, "longitude": 14.1}},
        )
    )

    assert isinstance(event, MessageEvent)
    assert event.attributes.message.severity is Severity.ERROR
    assert event.attributes.message.description == "Cutting system blocked"
