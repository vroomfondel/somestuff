"""Tests for the response/request models of :mod:`husqvarnaapi`.

The fixtures in ``tests/fixtures`` are anonymised responses of the live API.
"""

import datetime
import json
import zoneinfo
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from somestuff.husqvarnaapi import (
    Activity,
    HeadlightMode,
    Mode,
    MowerAttributes,
    RestrictedReason,
    Severity,
    State,
    describe_error,
)
from somestuff.husqvarnaapi.commands import (
    ActionRequest,
    CalendarTaskInput,
    DurationAttributes,
    Park,
    ParkAttributes,
    ParkUntilFurtherNotice,
    SettingsAttributes,
    Start,
    StartInWorkArea,
    StartInWorkAreaAttributes,
    WorkAreaAttributesInput,
)
from somestuff.husqvarnaapi.jsonapi import (
    MessagesDocument,
    MowerDocument,
    MowerListDocument,
    StayOutZonesDocument,
    WorkAreaListDocument,
)
from somestuff.husqvarnaapi.timeutil import mower_local_to_datetime, to_milliseconds, utc_to_datetime

FIXTURES = Path(__file__).parent / "fixtures" / "husqvarnaapi"
_TZ = zoneinfo.ZoneInfo("Europe/Berlin")


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf8")


def test_mower_document_parses_live_response() -> None:
    mower = MowerDocument.model_validate_json(_load("mower.json")).data

    assert mower.type == "mower"
    assert mower.id == UUID("00000000-0000-4000-8000-000000000001")
    attributes = mower.attributes
    assert attributes.mower.mode is Mode.HOME
    assert attributes.mower.activity is Activity.NOT_APPLICABLE
    assert attributes.mower.state is State.STOPPED
    assert attributes.mower.has_error is False
    assert attributes.planner.restricted_reason is RestrictedReason.NOT_APPLICABLE
    assert attributes.settings is not None and attributes.settings.headlight is not None
    assert attributes.settings.headlight.mode is HeadlightMode.EVENING_AND_NIGHT
    assert attributes.capabilities is not None and attributes.capabilities.can_confirm_error is True
    assert attributes.positions is not None and attributes.latest_position == attributes.positions[0]
    assert attributes.metadata.status_datetime is not None
    assert attributes.metadata.status_datetime.tzinfo is datetime.timezone.utc


def test_mower_attributes_round_trip_is_lossless() -> None:
    raw = json.loads(_load("mower.json"))["data"]["attributes"]

    assert MowerAttributes.model_validate(raw).to_api() == raw


def test_list_documents_parse() -> None:
    assert len(MowerListDocument.model_validate_json(_load("mowers.json")).data) == 1

    messages = MessagesDocument.model_validate_json(_load("messages.json")).data.attributes.messages
    assert messages[0].severity is Severity.FATAL
    assert messages[0].description == "Upside down"

    work_areas = WorkAreaListDocument.model_validate_json(_load("work_areas.json")).data
    assert work_areas[0].id == 0  # delivered as the string "0"
    assert work_areas[0].attributes.calendar is not None
    assert work_areas[0].attributes.calendar.tasks[0].work_area_id == 0

    # a mower without zones answers with empty attributes
    assert StayOutZonesDocument.model_validate_json(_load("stay_out_zones.json")).data.attributes.zones == ()


def test_unknown_enum_value_is_kept_and_flagged() -> None:
    raw = json.loads(_load("mower.json"))["data"]["attributes"]
    raw["mower"]["state"] = "SOMETHING_NEW"

    attributes = MowerAttributes.model_validate(raw)

    assert attributes.mower.state == "SOMETHING_NEW"
    assert attributes.mower.state.is_known is False
    assert State.ERROR.is_known is True
    assert attributes.to_api()["mower"] == raw["mower"]  # survives the round trip unchanged


def test_unknown_fields_are_ignored() -> None:
    raw = json.loads(_load("mower.json"))["data"]["attributes"]
    raw["mower"]["brandNewField"] = 1
    raw["brandNewGroup"] = {"x": 1}

    attributes = MowerAttributes.model_validate(raw)

    assert "brandNewGroup" not in attributes.to_api()


def test_models_are_immutable() -> None:
    attributes = MowerDocument.model_validate_json(_load("mower.json")).data.attributes

    with pytest.raises(ValidationError):
        attributes.battery.battery_percent = 5  # type: ignore[misc]


def test_error_descriptions() -> None:
    assert describe_error(17) == "Charging station blocked"
    assert describe_error(None) is None
    assert describe_error(99999) is None


def test_mower_local_timestamps_are_anchored_in_local_time() -> None:
    # 2024-05-17 10:16:00 "as if UTC" -> wall clock 10:16 in Europe/Berlin.
    dt = mower_local_to_datetime(1715940960, _TZ)

    assert dt == datetime.datetime(2024, 5, 17, 10, 16, tzinfo=_TZ)
    assert dt is not None and dt.utcoffset() == datetime.timedelta(hours=2)
    # seconds and milliseconds are both understood
    assert mower_local_to_datetime(1715940960_000, _TZ) == dt
    assert mower_local_to_datetime(0, _TZ) is None
    assert mower_local_to_datetime(None, _TZ) is None


def test_timestamp_unit_helpers() -> None:
    assert to_milliseconds(1715940960) == 1715940960_000
    assert to_milliseconds(1715940960_000) == 1715940960_000
    assert to_milliseconds(0) == 0
    assert utc_to_datetime(1715940960_000) == datetime.datetime(2024, 5, 17, 10, 16, tzinfo=datetime.timezone.utc)


def test_action_requests_serialise_to_wire_format() -> None:
    assert ActionRequest(data=Start(attributes=DurationAttributes(duration=30))).to_api() == {
        "data": {"type": "Start", "attributes": {"duration": 30}}
    }
    assert ActionRequest(data=ParkUntilFurtherNotice()).to_api() == {"data": {"type": "ParkUntilFurtherNotice"}}
    assert ActionRequest(
        data=StartInWorkArea(attributes=StartInWorkAreaAttributes(work_area_id=7, duration=15))
    ).to_api() == {"data": {"type": "StartInWorkArea", "attributes": {"workAreaId": 7, "duration": 15}}}
    assert ActionRequest(data=Park(attributes=ParkAttributes(duration=10, external_reason=200_001))).to_api() == {
        "data": {"type": "Park", "attributes": {"duration": 10, "externalReason": 200_001}}
    }


def test_request_models_validate_locally() -> None:
    with pytest.raises(ValidationError):
        DurationAttributes(duration=0)
    with pytest.raises(ValidationError):
        ParkAttributes()
    with pytest.raises(ValidationError):
        ParkAttributes(duration=2000, external_reason=200_001)
    with pytest.raises(ValidationError):
        ParkAttributes(external_reason=4000)  # range reserved for IFTTT
    with pytest.raises(ValidationError):
        SettingsAttributes()
    with pytest.raises(ValidationError):
        SettingsAttributes(cutting_height=10)
    with pytest.raises(ValidationError):
        WorkAreaAttributesInput()
    with pytest.raises(ValidationError):
        CalendarTaskInput(start=1440, duration=60)
    with pytest.raises(ValidationError):
        DurationAttributes.model_validate({"duration": 5, "typo": 1})
