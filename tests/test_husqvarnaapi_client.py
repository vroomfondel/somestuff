"""Tests for :mod:`husqvarnaapi.client` and :mod:`husqvarnaapi.auth` against a mocked transport."""

import json
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from somestuff.husqvarnaapi import (
    AuthClient,
    AuthenticationError,
    AutomowerClient,
    ClientCredentialsTokenSource,
    CommandType,
    HeadlightMode,
    NotFoundError,
    TransportError,
    UnexpectedResponseError,
)

FIXTURES = Path(__file__).parent / "fixtures" / "husqvarnaapi"
MOWER_ID = UUID("00000000-0000-4000-8000-000000000001")
COMMAND_ID = "00000000-0000-4000-8000-000000000002"
JSON_API = {"content-type": "application/vnd.api+json"}


class _StaticTokens:
    """A token source that counts how often its token was invalidated."""

    def __init__(self) -> None:
        self.invalidated: int = 0

    def get_access_token(self) -> str:
        return f"token-{self.invalidated}"

    def invalidate(self) -> None:
        self.invalidated += 1


def _client(handler: httpx.MockTransport, tokens: _StaticTokens | None = None) -> AutomowerClient:
    return AutomowerClient(tokens or _StaticTokens(), api_key="app-key", http_client=httpx.Client(transport=handler))


def _accepted(command_type: str = "control") -> httpx.Response:
    return httpx.Response(202, json={"data": {"type": command_type, "id": COMMAND_ID}}, headers=JSON_API)


def test_list_mowers_sends_all_required_headers() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=(FIXTURES / "mowers.json").read_bytes(), headers=JSON_API)

    mowers = _client(httpx.MockTransport(handler)).list_mowers()

    assert [m.id for m in mowers] == [MOWER_ID]
    request = seen[0]
    assert request.method == "GET" and str(request.url) == "https://api.amc.husqvarna.dev/v1/mowers"
    assert request.headers["Authorization"] == "Bearer token-0"
    assert request.headers["X-Api-Key"] == "app-key"
    assert request.headers["Authorization-Provider"] == "husqvarna"


def test_start_posts_json_api_body() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _accepted()

    result = _client(httpx.MockTransport(handler)).start(MOWER_ID, 45)

    assert result.type is CommandType.CONTROL and str(result.id) == COMMAND_ID
    request = seen[0]
    assert request.method == "POST" and request.url.path == f"/v1/mowers/{MOWER_ID}/actions"
    assert request.headers["Content-Type"] == "application/vnd.api+json"
    assert json.loads(request.content) == {"data": {"type": "Start", "attributes": {"duration": 45}}}


def test_commands_hit_the_documented_endpoints() -> None:
    seen: list[tuple[str, str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        if request.url.path.endswith("/settings"):
            return httpx.Response(202, json={"data": [{"type": "headlight", "id": COMMAND_ID}]}, headers=JSON_API)
        return _accepted()

    client = _client(httpx.MockTransport(handler))
    base = f"/v1/mowers/{MOWER_ID}"

    client.park_until_further_notice(MOWER_ID)
    client.confirm_error(MOWER_ID)
    results = client.set_headlight_mode(MOWER_ID, HeadlightMode.ALWAYS_OFF)
    client.update_work_area(MOWER_ID, 3, cutting_height=40)
    client.clear_external_reason(MOWER_ID)

    assert results[0].type is CommandType.HEADLIGHT
    assert seen == [
        ("POST", f"{base}/actions", {"data": {"type": "ParkUntilFurtherNotice"}}),
        ("POST", f"{base}/errors/confirm", None),
        (
            "POST",
            f"{base}/settings",
            {"data": {"type": "settings", "attributes": {"headlight": {"mode": "ALWAYS_OFF"}}}},
        ),
        ("PATCH", f"{base}/workAreas/3", {"data": {"id": 3, "type": "workArea", "attributes": {"cuttingHeight": 40}}}),
        ("DELETE", f"{base}/externalReason/", None),
    ]


def test_rejected_token_is_renewed_once() -> None:
    tokens = _StaticTokens()
    used: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        used.append(request.headers["Authorization"])
        if len(used) == 1:
            return httpx.Response(401, json={"errors": [{"status": "401", "code": "invalid.token"}]})
        return httpx.Response(200, content=(FIXTURES / "mower.json").read_bytes(), headers=JSON_API)

    mower = _client(httpx.MockTransport(handler), tokens).get_mower(MOWER_ID)

    assert mower.id == MOWER_ID
    assert used == ["Bearer token-0", "Bearer token-1"]


def test_persistent_401_raises_after_one_retry() -> None:
    tokens = _StaticTokens()
    transport = httpx.MockTransport(lambda request: httpx.Response(401, text="nope"))

    with pytest.raises(AuthenticationError) as excinfo:
        _client(transport, tokens).get_mower(MOWER_ID)

    assert excinfo.value.status_code == 401 and excinfo.value.body == "nope"
    assert tokens.invalidated == 1


def test_error_document_is_exposed() -> None:
    body = {"errors": [{"id": "x", "status": "404", "code": "no.mower", "title": "No mower", "detail": "gone"}]}
    transport = httpx.MockTransport(lambda request: httpx.Response(404, json=body))

    with pytest.raises(NotFoundError) as excinfo:
        _client(transport).get_mower(MOWER_ID)

    assert excinfo.value.errors[0].code == "no.mower"
    assert "No mower" in str(excinfo.value)


def test_unexpected_body_and_transport_failure() -> None:
    with pytest.raises(UnexpectedResponseError):
        _client(httpx.MockTransport(lambda request: httpx.Response(200, json={"data": {}}))).get_mower(MOWER_ID)

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(TransportError):
        _client(httpx.MockTransport(broken)).get_mower(MOWER_ID)


def test_client_credentials_token_is_cached_and_renewed_after_invalidate() -> None:
    forms: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        forms.append(dict(httpx.QueryParams(request.content.decode())))
        # the live API answers 200, the spec documents 201
        return httpx.Response(
            201, json={"access_token": f"jwt-{len(forms)}", "expires_in": 3600, "token_type": "Bearer", "new": 1}
        )

    auth = AuthClient(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    source = ClientCredentialsTokenSource("id", "secret", auth_client=auth)

    assert source.get_access_token() == "jwt-1"
    assert source.get_access_token() == "jwt-1"  # cached: no second request
    assert forms == [{"grant_type": "client_credentials", "client_id": "id", "client_secret": "secret"}]

    source.invalidate()
    assert source.get_access_token() == "jwt-2"


def test_token_is_not_part_of_repr() -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"access_token": "very-secret", "expires_in": 3600})
    )
    token = AuthClient(http_client=httpx.Client(transport=transport)).client_credentials("id", "secret")

    assert "very-secret" not in repr(token)
