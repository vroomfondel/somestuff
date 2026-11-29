"""Client for the Automower Connect REST API.

Reference: https://developer.husqvarnagroup.cloud/apis/automower-connect-api

Limits per application key: 120 requests per minute and 21,000 per week.
Commands answer ``202 Accepted`` - they are queued, not executed - and need
``metadata.connected`` to be true.
"""

from collections.abc import Iterable
from typing import Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ValidationError

from somestuff.husqvarnaapi._base import RequestModel
from somestuff.husqvarnaapi._http import raise_for_status, wrap_transport_errors
from somestuff.husqvarnaapi.auth import TokenSource
from somestuff.husqvarnaapi.commands import (
    ActionRequest,
    CalendarAttributes,
    CalendarData,
    CalendarRequest,
    CalendarTaskInput,
    DurationAttributes,
    HeadlightInput,
    MowerAction,
    Park,
    ParkAttributes,
    ParkUntilFurtherNotice,
    ParkUntilNextSchedule,
    Pause,
    ProfileAttributes,
    ProfileData,
    ProfileRequest,
    ResumeSchedule,
    SettingsAttributes,
    SettingsData,
    SettingsRequest,
    Start,
    StartInWorkArea,
    StartInWorkAreaAttributes,
    StayOutZoneAttributes,
    StayOutZoneData,
    StayOutZoneRequest,
    Timer,
    WorkAreaAttributesInput,
    WorkAreaData,
    WorkAreaRequest,
)
from somestuff.husqvarnaapi.enums import HeadlightMode
from somestuff.husqvarnaapi.exceptions import AuthenticationError, UnexpectedResponseError
from somestuff.husqvarnaapi.jsonapi import (
    CommandDocument,
    CommandListDocument,
    MessagesDocument,
    MowerDocument,
    MowerListDocument,
    MowerResource,
    ProfileDocument,
    ProfileListDocument,
    ProfileResource,
    StayOutZonesDocument,
    WorkAreaDocument,
    WorkAreaListDocument,
    WorkAreaResource,
)
from somestuff.husqvarnaapi.models import CommandResult, Message, StayOutZones

API_BASE_URL: str = "https://api.amc.husqvarna.dev/v1"
JSON_API_MEDIA_TYPE: str = "application/vnd.api+json"

type HttpMethod = Literal["GET", "POST", "PATCH", "DELETE"]
type MapKind = Literal["generated", "zone", "site"]


class AutomowerClient:
    """Synchronous client for the Automower Connect REST API.

    Example::

        tokens = ClientCredentialsTokenSource(client_id, client_secret)
        with AutomowerClient(tokens, api_key=client_id) as client:
            for mower in client.list_mowers():
                print(mower.id, mower.attributes.mower.activity)
                client.park_until_further_notice(mower.id)
    """

    def __init__(
        self,
        token_source: TokenSource,
        api_key: str,
        *,
        base_url: str = API_BASE_URL,
        timeout: float = 30.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        """Creates the client.

        Args:
            token_source: Provides the access token, e.g. a
                :class:`~somestuff.husqvarnaapi.auth.ClientCredentialsTokenSource`.
            api_key: The application key (client id) from the developer portal.
            base_url: Base URL of the Automower Connect API.
            timeout: Timeout in seconds for every request.
            http_client: Optional preconfigured client (mainly for tests); it
                is then *not* closed by :meth:`close`.
        """
        self._tokens: TokenSource = token_source
        self._api_key: str = api_key
        self._base_url: str = base_url.rstrip("/")
        self._owns_http: bool = http_client is None
        self._http: httpx.Client = http_client or httpx.Client(timeout=timeout)

    def __enter__(self) -> "AutomowerClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        """Closes the underlying HTTP client if it was created by this instance."""
        if self._owns_http:
            self._http.close()

    # --- plumbing ----------------------------------------------------------------

    def _send(self, method: HttpMethod, path: str, body: RequestModel | None, accept: str) -> httpx.Response:
        """Sends a request; retries once with a fresh token if the token was rejected."""
        headers: dict[str, str] = {
            "Authorization-Provider": "husqvarna",
            "X-Api-Key": self._api_key,
            "Accept": accept,
        }
        content: str | None = None
        if body is not None:
            content = body.to_api_json()
            headers["Content-Type"] = JSON_API_MEDIA_TYPE

        attempts: int = 2
        while True:
            attempts -= 1
            headers["Authorization"] = f"Bearer {self._tokens.get_access_token()}"
            with wrap_transport_errors():
                response: httpx.Response = self._http.request(
                    method, f"{self._base_url}{path}", headers=headers, content=content
                )
            try:
                raise_for_status(response)
            except AuthenticationError as ex:
                if ex.status_code == 401 and attempts > 0:
                    self._tokens.invalidate()
                    continue
                raise
            return response

    def _request[M: BaseModel](
        self,
        method: HttpMethod,
        path: str,
        response_model: type[M],
        body: RequestModel | None = None,
    ) -> M:
        """Sends a request and parses the JSON:API response into ``response_model``."""
        response: httpx.Response = self._send(method, path, body, JSON_API_MEDIA_TYPE)
        try:
            return response_model.model_validate_json(response.content)
        except ValidationError as ex:
            raise UnexpectedResponseError(f"unexpected response for {method} {path}: {ex}", response.text) from ex

    # --- reading -----------------------------------------------------------------

    def list_mowers(self) -> tuple[MowerResource, ...]:
        """Returns all mowers paired with the account, including their complete data."""
        return self._request("GET", "/mowers", MowerListDocument).data

    def get_mower(self, mower_id: UUID) -> MowerResource:
        """Returns the complete data of one mower."""
        return self._request("GET", f"/mowers/{mower_id}", MowerDocument).data

    def get_messages(self, mower_id: UUID) -> tuple[Message, ...]:
        """Returns the last (at most 50) diagnostic messages, newest first."""
        return self._request("GET", f"/mowers/{mower_id}/messages", MessagesDocument).data.attributes.messages

    def get_stay_out_zones(self, mower_id: UUID) -> StayOutZones:
        """Returns the stay-out zones (not available on EPOS mowers)."""
        return self._request("GET", f"/mowers/{mower_id}/stayOutZones", StayOutZonesDocument).data.attributes

    def list_work_areas(self, mower_id: UUID) -> tuple[WorkAreaResource, ...]:
        """Returns all work areas including their calendars."""
        return self._request("GET", f"/mowers/{mower_id}/workAreas", WorkAreaListDocument).data

    def get_work_area(self, mower_id: UUID, work_area_id: int) -> WorkAreaResource:
        """Returns one work area including its calendar."""
        return self._request("GET", f"/mowers/{mower_id}/workAreas/{work_area_id}", WorkAreaDocument).data

    def list_profiles(self, mower_id: UUID) -> tuple[ProfileResource, ...]:
        """Returns all profiles of the mower."""
        return self._request("GET", f"/mowers/{mower_id}/profiles", ProfileListDocument).data

    def get_current_profile(self, mower_id: UUID) -> ProfileResource:
        """Returns the active profile."""
        return self._request("GET", f"/mowers/{mower_id}/profiles/current", ProfileDocument).data

    def get_map(self, mower_id: UUID, kind: MapKind) -> str:
        """Downloads a map as SVG.

        Args:
            mower_id: The mower.
            kind: ``"generated"`` and ``"zone"`` for AIM (boundary wire) mowers,
                ``"site"`` for EPOS mowers.

        Returns:
            The SVG document.
        """
        return self._send("GET", f"/mowers/{mower_id}/maps/{kind}", None, "image/svg+xml").text

    # --- actions -----------------------------------------------------------------

    def send_action(self, mower_id: UUID, action: MowerAction) -> CommandResult:
        """Sends an action to the mower."""
        return self._request("POST", f"/mowers/{mower_id}/actions", CommandDocument, ActionRequest(data=action)).data

    def start(self, mower_id: UUID, duration_minutes: int) -> CommandResult:
        """Starts mowing for ``duration_minutes`` (1-65000), overriding the calendar.

        The mower does not leave the charging station before it is fully charged.
        """
        return self.send_action(mower_id, Start(attributes=DurationAttributes(duration=duration_minutes)))

    def start_in_work_area(
        self, mower_id: UUID, work_area_id: int, duration_minutes: int | None = None
    ) -> CommandResult:
        """Starts mowing in a work area; without a duration the mower continues forever."""
        return self.send_action(
            mower_id,
            StartInWorkArea(attributes=StartInWorkAreaAttributes(work_area_id=work_area_id, duration=duration_minutes)),
        )

    def park(
        self, mower_id: UUID, duration_minutes: int | None = None, external_reason: int | None = None
    ) -> CommandResult:
        """Parks the mower for a number of minutes and/or with an external reason.

        Args:
            mower_id: The mower.
            duration_minutes: 1-65000; at most 1500 together with an external reason.
            external_reason: 200000-299999; work area mowers only.
        """
        return self.send_action(
            mower_id, Park(attributes=ParkAttributes(duration=duration_minutes, external_reason=external_reason))
        )

    def park_until_next_schedule(self, mower_id: UUID) -> CommandResult:
        """Parks the mower until the next calendar task starts."""
        return self.send_action(mower_id, ParkUntilNextSchedule())

    def park_until_further_notice(self, mower_id: UUID) -> CommandResult:
        """Parks the mower until it is started again; the mode becomes ``HOME``."""
        return self.send_action(mower_id, ParkUntilFurtherNotice())

    def pause(self, mower_id: UUID) -> CommandResult:
        """Pauses the mower."""
        return self.send_action(mower_id, Pause())

    def resume_schedule(self, mower_id: UUID) -> CommandResult:
        """Removes any planner override and returns to the calendar."""
        return self.send_action(mower_id, ResumeSchedule())

    def confirm_error(self, mower_id: UUID) -> CommandResult:
        """Confirms the current error; needs ``mower.is_error_confirmable``."""
        return self._request("POST", f"/mowers/{mower_id}/errors/confirm", CommandDocument).data

    def clear_external_reason(self, mower_id: UUID) -> CommandResult:
        """Removes the external reason the mower was parked with."""
        return self._request("DELETE", f"/mowers/{mower_id}/externalReason/", CommandDocument).data

    def reset_cutting_blade_usage_time(self, mower_id: UUID) -> CommandResult:
        """Resets the blade usage counter (after replacing the blades)."""
        return self._request("POST", f"/mowers/{mower_id}/statistics/resetCuttingBladeUsageTime", CommandDocument).data

    # --- settings ----------------------------------------------------------------

    def update_settings(
        self,
        mower_id: UUID,
        *,
        cutting_height: int | None = None,
        headlight_mode: HeadlightMode | None = None,
        timer: Timer | None = None,
    ) -> tuple[CommandResult, ...]:
        """Changes settings of the mower; one command result per changed setting.

        Args:
            mower_id: The mower.
            cutting_height: 1-9; do not use on work area mowers.
            headlight_mode: The new headlight mode.
            timer: Sets the mower clock.
        """
        attributes = SettingsAttributes(
            cutting_height=cutting_height,
            headlight=HeadlightInput(mode=headlight_mode) if headlight_mode is not None else None,
            timer=timer,
        )
        request = SettingsRequest(data=SettingsData(attributes=attributes))
        return self._request("POST", f"/mowers/{mower_id}/settings", CommandListDocument, request).data

    def set_cutting_height(self, mower_id: UUID, cutting_height: int) -> tuple[CommandResult, ...]:
        """Sets the cutting height (1-9)."""
        return self.update_settings(mower_id, cutting_height=cutting_height)

    def set_headlight_mode(self, mower_id: UUID, mode: HeadlightMode) -> tuple[CommandResult, ...]:
        """Sets the headlight mode."""
        return self.update_settings(mower_id, headlight_mode=mode)

    def set_calendar(self, mower_id: UUID, tasks: Iterable[CalendarTaskInput]) -> CommandResult:
        """Replaces the calendar of a mower without work areas.

        All tasks have to be given; tasks that are left out get deleted.
        """
        request = CalendarRequest(data=CalendarData(attributes=CalendarAttributes(tasks=tuple(tasks))))
        return self._request("POST", f"/mowers/{mower_id}/calendar", CommandDocument, request).data

    def set_work_area_calendar(
        self, mower_id: UUID, work_area_id: int, tasks: Iterable[CalendarTaskInput]
    ) -> CommandResult:
        """Replaces the calendar of a work area; ``work_area_id`` is filled in for every task."""
        with_area: tuple[CalendarTaskInput, ...] = tuple(
            task.model_copy(update={"work_area_id": work_area_id}) for task in tasks
        )
        request = CalendarRequest(data=CalendarData(attributes=CalendarAttributes(tasks=with_area)))
        return self._request(
            "POST", f"/mowers/{mower_id}/workAreas/{work_area_id}/calendar", CommandDocument, request
        ).data

    def update_work_area(
        self,
        mower_id: UUID,
        work_area_id: int,
        *,
        cutting_height: int | None = None,
        enable: bool | None = None,
        name: str | None = None,
        orientation: int | None = None,
        orientation_shift: int | None = None,
    ) -> CommandResult:
        """Changes attributes of a work area.

        Args:
            mower_id: The mower.
            work_area_id: The work area.
            cutting_height: Percent, 0-100.
            enable: Enables or disables the work area.
            name: At most 32 characters.
            orientation: 0-1800, pattern based work areas only.
            orientation_shift: 0 parallel, 600 triangle, 900 square.
        """
        attributes = WorkAreaAttributesInput(
            cutting_height=cutting_height,
            enable=enable,
            name=name,
            orientation=orientation,
            orientation_shift=orientation_shift,
        )
        request = WorkAreaRequest(data=WorkAreaData(id=work_area_id, attributes=attributes))
        return self._request("PATCH", f"/mowers/{mower_id}/workAreas/{work_area_id}", CommandDocument, request).data

    def set_stay_out_zone(self, mower_id: UUID, zone_id: UUID, enable: bool) -> CommandResult:
        """Enables or disables a stay-out zone (not possible while the zones are ``dirty``)."""
        request = StayOutZoneRequest(data=StayOutZoneData(id=zone_id, attributes=StayOutZoneAttributes(enable=enable)))
        return self._request("PATCH", f"/mowers/{mower_id}/stayOutZones/{zone_id}", CommandDocument, request).data

    # --- profiles ----------------------------------------------------------------

    def create_profile(self, mower_id: UUID, name: str) -> ProfileResource:
        """Creates a profile as a copy of the current profile's settings."""
        request = ProfileRequest(data=ProfileData(attributes=ProfileAttributes(name=name)))
        return self._request("POST", f"/mowers/{mower_id}/profiles", ProfileDocument, request).data

    def rename_current_profile(self, mower_id: UUID, name: str) -> ProfileResource:
        """Renames the active profile (the only change the API allows)."""
        request = ProfileRequest(data=ProfileData(attributes=ProfileAttributes(name=name)))
        return self._request("PATCH", f"/mowers/{mower_id}/profiles/current", ProfileDocument, request).data

    def activate_profile(self, mower_id: UUID, profile_id: int) -> CommandResult:
        """Makes a profile the active one."""
        return self._request("POST", f"/mowers/{mower_id}/profiles/{profile_id}", CommandDocument).data

    def delete_profile(self, mower_id: UUID, profile_id: int) -> CommandResult:
        """Deletes a profile."""
        return self._request("DELETE", f"/mowers/{mower_id}/profiles/{profile_id}", CommandDocument).data
