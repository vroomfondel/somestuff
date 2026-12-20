"""Tests for somestuff.hassstuff (client + CLI, no live Home Assistant)."""

import datetime
import json
import logging
import queue
import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
import typer
from typer.testing import CliRunner
from websockets.exceptions import ConnectionClosedError
from websockets.exceptions import ConnectionClosedOK

from somestuff.hassstuff import cli
from somestuff.hassstuff import client
from somestuff.hassstuff.client import FALLBACK_URL
from somestuff.hassstuff.client import TOKEN_FILE_NAME
from somestuff.hassstuff.client import URL_FILE_NAME
from somestuff.hassstuff.client import HassConfig
from somestuff.hassstuff.client import HassConnectionError
from somestuff.hassstuff.client import HassError
from somestuff.hassstuff.client import HassRest
from somestuff.hassstuff.client import HassTimeoutError
from somestuff.hassstuff.client import HassWebSocket

CONFIG = HassConfig(url="http://ha.test:8123", token="secret")


@pytest.fixture()
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    work = tmp_path / "a" / "b"
    work.mkdir(parents=True)
    monkeypatch.chdir(work)
    for var in ("HASS_URL", "HASS_TOKEN", "HASS_TOKEN_FILE"):
        monkeypatch.delenv(var, raising=False)
    return work


def test_import_reads_nothing() -> None:
    assert not hasattr(client, "DEFAULT_URL")
    assert not hasattr(client, "DEFAULT_TOKEN_FILE")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://ha.test:8123", "ws://ha.test:8123/api/websocket"),
        ("https://ha.test/", "wss://ha.test/api/websocket"),
        ("https://proxy.test/ha", "wss://proxy.test/ha/api/websocket"),
    ],
)
def test_ws_url(url: str, expected: str) -> None:
    assert HassConfig(url=url, token="t").ws_url == expected


def test_find_local_file_in_parent(isolated: Path) -> None:
    target = isolated.parent / TOKEN_FILE_NAME
    target.write_text("x")
    assert client.find_local_file(TOKEN_FILE_NAME) == target


def test_find_local_file_in_secrets_local(isolated: Path) -> None:
    (isolated.parent.parent / "secrets.local").mkdir()
    target = isolated.parent.parent / "secrets.local" / TOKEN_FILE_NAME
    target.write_text("x")
    assert client.find_local_file(TOKEN_FILE_NAME) == target


def test_find_local_file_missing_returns_cwd_candidate(isolated: Path) -> None:
    assert client.find_local_file("does-not-exist.local.txt") == isolated / "does-not-exist.local.txt"


def test_default_url_order(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert client.default_url() == FALLBACK_URL
    (isolated / URL_FILE_NAME).write_text("https://from-file.test\n")
    assert client.default_url() == "https://from-file.test"
    monkeypatch.setenv("HASS_URL", "https://from-env.test")
    assert client.default_url() == "https://from-env.test"


def test_load_token(tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_text(" from-file \n")
    assert client.load_token(" direct ", token_file) == "direct"
    assert client.load_token(None, token_file) == "from-file"
    with pytest.raises(HassError, match="no token"):
        client.load_token(None, tmp_path / "missing")


def test_parse_kv() -> None:
    result = cli._parse_kv(["max=300", "name=Soll", 'options=["a","b"]', "flag=true"], '{"name": "x", "min": 0}')
    assert result == {"name": "Soll", "min": 0, "max": 300, "options": ["a", "b"], "flag": True}
    assert cli._parse_kv(None, None) == {}


@pytest.mark.parametrize(("items", "data"), [(["novalue"], None), (["=x"], None), (None, "[1]")])
def test_parse_kv_rejects(items: list[str] | None, data: str | None) -> None:
    with pytest.raises(typer.BadParameter):
        cli._parse_kv(items, data)


@pytest.mark.parametrize(
    ("pattern", "fields", "expected"),
    [
        (None, ("light.kitchen",), True),
        ("KITCHEN", ("light.kitchen",), True),
        ("light.*", ("light.kitchen",), True),
        ("sensor.*", ("light.kitchen", "Kitchen"), False),
        ("kit", (None, "Kitchen"), True),
        ("bath", ("light.kitchen", None), False),
    ],
)
def test_matches(pattern: str | None, fields: tuple[str | None, ...], expected: bool) -> None:
    assert cli._matches(pattern, *fields) is expected


def _rest(handler: httpx.MockTransport) -> HassRest:
    return HassRest(CONFIG, transport=handler)


def test_rest_decodes_json_text_and_empty() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer secret"
        if request.url.path == "/api/states":
            return httpx.Response(200, json=[{"entity_id": "light.a"}])
        if request.url.path == "/api/template":
            assert json.loads(request.content) == {"template": "{{ 1 }}"}
            return httpx.Response(200, text="1")
        return httpx.Response(200)

    with _rest(httpx.MockTransport(handler)) as rest:
        assert rest.get("/states") == [{"entity_id": "light.a"}]
        assert rest.post("/template", {"template": "{{ 1 }}"}) == "1"
        assert rest.delete("/config/automation/config/x") is None


def test_rest_omits_body_when_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.content == b""
        return httpx.Response(200)

    with _rest(httpx.MockTransport(handler)) as rest:
        rest.post("/services/homeassistant/restart")


def test_rest_error_carries_status() -> None:
    with _rest(httpx.MockTransport(lambda request: httpx.Response(404, text="not found"))) as rest:
        with pytest.raises(HassError) as exc_info:
            rest.get("/states/light.nope")
    assert exc_info.value.status_code == 404


class FakeConnection:
    """Scripted peer for the threaded client.

    The first two frames (hello, auth answer) are readable at once; every later frame is released by the next
    non-auth ``send`` up to and including the next ``result`` frame, so pre-scripted answers reach the reader
    thread only after the matching request exists.
    """

    def __init__(self, frames: list[dict[str, object]]) -> None:
        self.queue: queue.Queue[str | BaseException] = queue.Queue()
        for frame in frames[:2]:
            self.queue.put(json.dumps(frame))
        self.rest = [json.dumps(f) for f in frames[2:]]
        self.sent: list[dict[str, object]] = []
        self.closed = False
        self.on_send: Callable[[dict[str, object]], None] | None = None
        self.sent_event = threading.Condition()

    def recv(self, timeout: float | None = None) -> str:
        try:
            item = self.queue.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError("timed out waiting for a frame") from None
        if isinstance(item, BaseException):
            raise item
        return item

    def send(self, message: str) -> None:
        if self.closed:
            raise ConnectionClosedError(None, None)
        frame = json.loads(message)
        with self.sent_event:
            self.sent.append(frame)
            self.sent_event.notify_all()
        if frame.get("type") == "auth":
            return
        while self.rest:
            raw = self.rest.pop(0)
            self.queue.put(raw)
            if json.loads(raw).get("type") == "result":
                break
        if self.on_send is not None:
            self.on_send(frame)

    def close(self) -> None:
        self.closed = True
        self.queue.put(ConnectionClosedOK(None, None))

    # helpers for the threaded tests
    def push(self, frame: dict[str, object]) -> None:
        self.queue.put(json.dumps(frame))

    def drop(self) -> None:
        """Peer vanishes: recv raises ConnectionClosedError, further sends fail."""
        self.closed = True
        self.queue.put(ConnectionClosedError(None, None))

    def wait_sent(self, count: int, timeout: float = 5.0) -> None:
        """Block until ``count`` frames (auth included) were sent."""
        with self.sent_event:
            assert self.sent_event.wait_for(lambda: len(self.sent) >= count, timeout), self.sent


def _fake_connect(monkeypatch: pytest.MonkeyPatch, conn: FakeConnection) -> None:
    monkeypatch.setattr(client, "connect", lambda *args, **kwargs: conn)


def test_websocket_auth_failure_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = FakeConnection([{"type": "auth_required", "ha_version": "2026.11.0"}, {"type": "auth_invalid"}])
    _fake_connect(monkeypatch, conn)
    with pytest.raises(HassError, match="auth failed"):
        with HassWebSocket(CONFIG):
            pass
    assert conn.closed


def test_websocket_call(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = FakeConnection(
        [
            {"type": "auth_required", "ha_version": "2026.11.0"},
            {"type": "auth_ok"},
            {"id": 1, "type": "event", "event": {}},
            {"id": 1, "type": "result", "success": True, "result": [{"area_id": "kitchen"}]},
            {"id": 2, "type": "result", "success": False, "error": {"code": "not_found"}},
        ]
    )
    _fake_connect(monkeypatch, conn)
    with HassWebSocket(CONFIG) as ws:
        assert ws.ha_version == "2026.11.0"
        assert ws.call("config/area_registry/list") == [{"area_id": "kitchen"}]
        with pytest.raises(HassError, match="not_found"):
            ws.call("config/entity_registry/get", entity_id="light.x")
    assert conn.sent[0] == {"type": "auth", "access_token": "secret"}
    assert conn.sent[1] == {"id": 1, "type": "config/area_registry/list"}
    assert conn.closed


def test_subcommand_help_without_token(isolated: Path) -> None:
    result = CliRunner().invoke(cli.app, ["states", "--help"])
    assert result.exit_code == 0, result.output
    assert "List current states" in result.output


def test_command_without_token_fails(isolated: Path) -> None:
    result = CliRunner().invoke(cli.app, ["states"])
    assert isinstance(result.exception, HassError)


def _put_app(monkeypatch: pytest.MonkeyPatch, get_status: int, posted: list[object]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(get_status, json={"message": "x"})
        posted.append(json.loads(request.content))
        return httpx.Response(200, json={"result": "ok"})

    monkeypatch.setattr(cli, "HassRest", lambda config: HassRest(config, transport=httpx.MockTransport(handler)))


def test_put_creates_on_404(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[object] = []
    _put_app(monkeypatch, 404, posted)
    (isolated / "a.yaml").write_text("alias: Test\n")
    result = CliRunner().invoke(cli.app, ["--token", "t", "automation", "put", "abc", "a.yaml"])
    assert result.exit_code == 0, result.output
    assert posted == [{"alias": "Test", "id": "abc"}]


def test_put_aborts_on_other_errors(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[object] = []
    _put_app(monkeypatch, 401, posted)
    (isolated / "a.yaml").write_text("alias: Test\n")
    result = CliRunner().invoke(cli.app, ["--token", "t", "automation", "put", "abc", "a.yaml"])
    assert isinstance(result.exception, HassError)
    assert result.exception.status_code == 401
    assert posted == []


@pytest.mark.parametrize(
    ("args", "prefix", "answer"),
    [
        (["history", "sun.sun", "--hours", "168"], "/api/history/period/", [[]]),
        (["logbook", "sun.sun", "--hours", "168"], "/api/logbook/", []),
        (["logbook", "--hours", "168"], "/api/logbook/", []),
    ],
)
def test_window_ends_now(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], prefix: str, answer: object
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(cli, "HassRest", lambda config: HassRest(config, transport=httpx.MockTransport(handler)))
    before = datetime.datetime.now(datetime.UTC)
    result = CliRunner().invoke(cli.app, ["--token", "t", *args])
    after = datetime.datetime.now(datetime.UTC)
    assert result.exit_code == 0, result.output
    [request] = seen
    assert request.url.path.startswith(prefix)
    start = datetime.datetime.fromisoformat(request.url.path.removeprefix(prefix))
    end = datetime.datetime.fromisoformat(request.url.params["end_time"])
    assert before <= end <= after
    assert end - start == datetime.timedelta(hours=168)
    assert ("entity" in request.url.params) == ("sun.sun" in args and prefix == "/api/logbook/")


@pytest.mark.parametrize(
    "error",
    [
        HassError("boom"),
        httpx.ConnectError("refused"),
        ConnectionRefusedError("refused"),
        TimeoutError("slow"),
    ],
)
def test_run_maps_errors_to_exit_1(
    error: Exception, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail() -> None:
        raise error

    monkeypatch.setattr(cli, "app", fail)
    with pytest.raises(SystemExit) as exc_info:
        cli.run()
    assert exc_info.value.code == 1
    assert capsys.readouterr().err.startswith("error: ")


def _recording_rest(answer: httpx.Response, seen: list[httpx.Request]) -> HassRest:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer

    return _rest(httpx.MockTransport(handler))


def test_rest_get_list_and_get_object() -> None:
    seen: list[httpx.Request] = []
    with _recording_rest(httpx.Response(200, json=[{"a": 1}, {"b": 2}]), seen) as rest:
        assert rest.get_list("/things", {"q": "x"}) == [{"a": 1}, {"b": 2}]
    assert (seen[0].method, seen[0].url.path, dict(seen[0].url.params)) == ("GET", "/api/things", {"q": "x"})
    seen.clear()
    with _recording_rest(httpx.Response(200, json={"a": 1}), seen) as rest:
        assert rest.get_object("/thing", {"q": "y"}) == {"a": 1}
    assert (seen[0].method, seen[0].url.path, dict(seen[0].url.params)) == ("GET", "/api/thing", {"q": "y"})


def test_rest_post_object() -> None:
    seen: list[httpx.Request] = []
    with _recording_rest(httpx.Response(200, json={"ok": True}), seen) as rest:
        assert rest.post_object("/services/light/turn_on", {"entity_id": "light.a"}, {"return_response": "1"}) == {
            "ok": True
        }
    assert (seen[0].method, seen[0].url.path, dict(seen[0].url.params)) == (
        "POST",
        "/api/services/light/turn_on",
        {"return_response": "1"},
    )
    assert json.loads(seen[0].content) == {"entity_id": "light.a"}


def test_rest_states_and_state() -> None:
    states = [{"entity_id": "light.a", "state": "on", "attributes": {}}]
    seen: list[httpx.Request] = []
    with _recording_rest(httpx.Response(200, json=states), seen) as rest:
        assert rest.states() == states
    assert (seen[0].method, seen[0].url.path) == ("GET", "/api/states")
    seen.clear()
    with _recording_rest(httpx.Response(200, json=states[0]), seen) as rest:
        assert rest.state("light.a") == states[0]
    assert (seen[0].method, seen[0].url.path) == ("GET", "/api/states/light.a")


@pytest.mark.parametrize(
    ("method", "payload", "message"),
    [
        ("get_list", {"x": 1}, "/p: expected list, got dict"),
        ("get_list", [1], "/p: expected object at index 0, got int"),
        ("get_list", [{"a": 1}, "s"], "/p: expected object at index 1, got str"),
        ("get_object", [{"x": 1}], "/p: expected object, got list"),
        ("get_object", None, "/p: expected object, got NoneType"),
        ("post_object", [{"x": 1}], "/p: expected object, got list"),
    ],
)
def test_rest_shape_errors(method: str, payload: object, message: str) -> None:
    with _rest(httpx.MockTransport(lambda request: httpx.Response(200, json=payload))) as rest:
        with pytest.raises(HassError) as exc_info:
            getattr(rest, method)("/p")
    assert str(exc_info.value) == message


@pytest.mark.parametrize(
    ("call", "payload", "message"),
    [
        (lambda rest: rest.states(), {"x": 1}, "/states: expected list, got dict"),
        (lambda rest: rest.states(), [1], "/states: expected object at index 0, got int"),
        (lambda rest: rest.state("light.a"), [1], "/states/light.a: expected object, got list"),
    ],
)
def test_rest_typed_methods_propagate_shape_errors(call: object, payload: object, message: str) -> None:
    with _rest(httpx.MockTransport(lambda request: httpx.Response(200, json=payload))) as rest:
        with pytest.raises(HassError) as exc_info:
            call(rest)  # type: ignore[operator]
    assert str(exc_info.value) == message


def _ws_conn(monkeypatch: pytest.MonkeyPatch, *results: object) -> FakeConnection:
    frames: list[dict[str, object]] = [{"type": "auth_required", "ha_version": "2026.11.0"}, {"type": "auth_ok"}]
    frames += [{"id": i, "type": "result", "success": True, "result": r} for i, r in enumerate(results, 1)]
    conn = FakeConnection(frames)
    _fake_connect(monkeypatch, conn)
    return conn


def test_ws_call_list_and_call_object(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _ws_conn(monkeypatch, [{"a": 1}], {"b": 2})
    with HassWebSocket(CONFIG) as ws:
        assert ws.call_list("some/list", key="v") == [{"a": 1}]
        assert ws.call_object("some/object", n=3) == {"b": 2}
    assert conn.sent[1:] == [{"id": 1, "type": "some/list", "key": "v"}, {"id": 2, "type": "some/object", "n": 3}]


@pytest.mark.parametrize(
    ("method", "msg_type", "item"),
    [
        ("entity_registry", "config/entity_registry/list", {"entity_id": "light.a"}),
        ("device_registry", "config/device_registry/list", {"id": "d1"}),
        ("area_registry", "config/area_registry/list", {"area_id": "kitchen"}),
    ],
)
def test_ws_registries(monkeypatch: pytest.MonkeyPatch, method: str, msg_type: str, item: dict[str, str]) -> None:
    conn = _ws_conn(monkeypatch, [item])
    with HassWebSocket(CONFIG) as ws:
        assert getattr(ws, method)() == [item]
    assert conn.sent[1:] == [{"id": 1, "type": msg_type}]


@pytest.mark.parametrize(
    ("args", "extra"),
    [({}, {}), ({"statistic_type": "sum"}, {"statistic_type": "sum"})],
)
def test_ws_statistic_ids(monkeypatch: pytest.MonkeyPatch, args: dict[str, str], extra: dict[str, str]) -> None:
    metas = [{"statistic_id": "sensor.energy", "has_sum": True}]
    conn = _ws_conn(monkeypatch, metas)
    with HassWebSocket(CONFIG) as ws:
        assert ws.statistic_ids(**args) == metas
    assert conn.sent[1:] == [{"id": 1, "type": "recorder/list_statistic_ids", **extra}]


@pytest.mark.parametrize(
    ("method", "result", "message"),
    [
        ("call_list", {"x": 1}, "t/x: expected list, got dict"),
        ("call_list", [{"a": 1}, 5], "t/x: expected object at index 1, got int"),
        ("call_object", [{"x": 1}], "t/x: expected object, got list"),
    ],
)
def test_ws_shape_errors(monkeypatch: pytest.MonkeyPatch, method: str, result: object, message: str) -> None:
    _ws_conn(monkeypatch, result)
    with HassWebSocket(CONFIG) as ws:
        with pytest.raises(HassError) as exc_info:
            getattr(ws, method)("t/x")
    assert str(exc_info.value) == message


@pytest.mark.parametrize(
    ("method", "result", "message"),
    [
        ("entity_registry", {"x": 1}, "config/entity_registry/list: expected list, got dict"),
        ("device_registry", ["s"], "config/device_registry/list: expected object at index 0, got str"),
        ("area_registry", None, "config/area_registry/list: expected list, got NoneType"),
        ("statistic_ids", {"x": 1}, "recorder/list_statistic_ids: expected list, got dict"),
    ],
)
def test_ws_typed_methods_propagate_shape_errors(
    monkeypatch: pytest.MonkeyPatch, method: str, result: object, message: str
) -> None:
    _ws_conn(monkeypatch, result)
    with HassWebSocket(CONFIG) as ws:
        with pytest.raises(HassError) as exc_info:
            getattr(ws, method)()
    assert str(exc_info.value) == message


def test_model_names_importable_from_client() -> None:
    from somestuff.hassstuff import models

    for name in (
        "JsonValue",
        "JsonObject",
        "Context",
        "State",
        "EntityRegistryEntry",
        "DeviceRegistryEntry",
        "AreaRegistryEntry",
        "StatisticMeta",
        "LabelRegistryEntry",
        "FloorRegistryEntry",
        "StateChangedData",
        "StateChangedEvent",
    ):
        assert getattr(client, name) is getattr(models, name)
    assert not hasattr(models, "DEFAULT_URL")
    assert not hasattr(models, "DEFAULT_TOKEN_FILE")


# ---- threaded WebSocket client ---------------------------------------------------------------------------------

HANDSHAKE: list[dict[str, object]] = [{"type": "auth_required", "ha_version": "2026.11.0"}, {"type": "auth_ok"}]


def _result(msg_id: object, result: object = None, success: bool = True) -> dict[str, object]:
    return {"id": msg_id, "type": "result", "success": success, "result": result}


def _connections(monkeypatch: pytest.MonkeyPatch, count: int = 1) -> list[FakeConnection]:
    """Make successive ``connect()`` calls hand out ``count`` fresh scripted peers."""
    conns = [FakeConnection(list(HANDSHAKE)) for _ in range(count)]
    todo = list(conns)
    monkeypatch.setattr(client, "connect", lambda *args, **kwargs: todo.pop(0))
    return conns


def _auto_reply(conn: FakeConnection, results: dict[str, object] | None = None) -> None:
    answers = results or {}

    def reply(frame: dict[str, object]) -> None:
        if frame.get("type") != "auth":
            conn.push(_result(frame["id"], answers.get(str(frame["type"]))))

    conn.on_send = reply


def _in_thread(fn: Callable[[], object]) -> tuple[threading.Thread, list[object]]:
    """Run ``fn`` on a thread; the list receives the return value or the raised exception."""
    out: list[object] = []

    def run() -> None:
        try:
            out.append(fn())
        except BaseException as exc:
            out.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


def _wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < end, "condition not reached"
        time.sleep(0.005)


def test_lifecycle_connect_close_and_context_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    conns = _connections(monkeypatch, 2)
    ws = HassWebSocket(CONFIG)
    assert not ws.is_connected
    ws.connect()
    assert ws.is_connected
    assert ws.ha_version == "2026.11.0"
    with pytest.raises(HassConnectionError, match="already connected"):
        ws.connect()
    ws.close()
    ws.close()
    assert not ws.is_connected and conns[0].closed
    with ws:
        assert ws.is_connected
    assert not ws.is_connected and conns[1].closed


def test_call_without_connection_raises_connection_error() -> None:
    with pytest.raises(HassConnectionError, match="not connected"):
        HassWebSocket(CONFIG).call("x")


def test_hello_is_checked_and_missing_version_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    bad = FakeConnection([{"type": "something"}, {"type": "auth_ok"}])
    monkeypatch.setattr(client, "connect", lambda *a, **k: bad)
    ws = HassWebSocket(CONFIG)
    with pytest.raises(HassError, match="unexpected websocket hello"):
        ws.connect()
    assert bad.closed and not ws.is_connected
    good = FakeConnection([{"type": "auth_required"}, {"type": "auth_ok"}])
    monkeypatch.setattr(client, "connect", lambda *a, **k: good)
    with ws:
        assert ws.ha_version is None


def test_connect_errors_are_wrapped_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> FakeConnection:
        raise OSError("refused for token=secret")

    monkeypatch.setattr(client, "connect", boom)
    with pytest.raises(HassConnectionError) as exc_info:
        HassWebSocket(CONFIG).connect()
    assert "secret" not in str(exc_info.value)

    def slow(*args: object, **kwargs: object) -> FakeConnection:
        raise TimeoutError("timed out")

    monkeypatch.setattr(client, "connect", slow)
    with pytest.raises(HassTimeoutError) as timeout_info:
        HassWebSocket(CONFIG).connect()
    assert isinstance(timeout_info.value, TimeoutError) and isinstance(timeout_info.value, HassError)


def test_handshake_timeout_and_drop_are_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    silent = FakeConnection([])
    monkeypatch.setattr(client, "connect", lambda *a, **k: silent)
    with pytest.raises(HassTimeoutError):
        HassWebSocket(HassConfig(url="http://ha.test", token="secret", timeout=0.05)).connect()
    assert silent.closed
    dropped = FakeConnection([])
    dropped.queue.put(ConnectionClosedError(None, None))
    monkeypatch.setattr(client, "connect", lambda *a, **k: dropped)
    with pytest.raises(HassConnectionError):
        HassWebSocket(CONFIG).connect()


def test_token_not_in_repr_or_auth_failure() -> None:
    assert "secret" not in repr(CONFIG)
    assert CONFIG.token == "secret"


def test_auth_failure_message_does_not_leak_token(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = FakeConnection([HANDSHAKE[0], {"type": "auth_invalid", "message": "bad token secret!"}])
    monkeypatch.setattr(client, "connect", lambda *a, **k: conn)
    with pytest.raises(HassError) as exc_info:
        HassWebSocket(CONFIG).connect()
    assert "secret" not in str(exc_info.value)
    assert "auth failed" in str(exc_info.value)


def test_events_delivered_while_call_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    (conn,) = _connections(monkeypatch)
    events: list[object] = []
    with HassWebSocket(CONFIG) as ws:
        conn.on_send = lambda frame: conn.push(_result(frame["id"])) if frame["type"] == "subscribe_events" else None
        sub = ws.subscribe_events(events.append, "state_changed")
        assert sub == 1
        assert conn.sent[1] == {"id": 1, "type": "subscribe_events", "event_type": "state_changed"}
        thread, out = _in_thread(lambda: ws.call("slow/command"))
        conn.wait_sent(3)
        conn.push({"id": sub, "type": "event", "event": {"event_type": "state_changed", "n": 1}})
        conn.push({"id": 999, "type": "event", "event": {"dropped": True}})
        conn.push({"id": sub, "type": "event", "event": {"event_type": "state_changed", "n": 2}})
        _wait_for(lambda: len(events) == 2)
        assert thread.is_alive()
        conn.push(_result(2, "done"))
        thread.join(5)
        assert out == ["done"]
        assert [e["n"] for e in events if isinstance(e, dict)] == [1, 2]


def test_subscribe_all_events_and_unsubscribe(monkeypatch: pytest.MonkeyPatch) -> None:
    (conn,) = _connections(monkeypatch)
    _auto_reply(conn)
    events: list[object] = []
    with HassWebSocket(CONFIG) as ws:
        sub = ws.subscribe_events(events.append)
        ws.unsubscribe(sub)
        ws.unsubscribe(sub)
        ws.unsubscribe(12345)
        conn.push({"id": sub, "type": "event", "event": {"late": 1}})
        ws.call("ping")
        assert events == []
    assert conn.sent[1:] == [
        {"id": 1, "type": "subscribe_events"},
        {"id": 2, "type": "unsubscribe_events", "subscription": 1},
        {"id": 3, "type": "ping"},
    ]


def test_subscribe_trigger_and_failed_subscription(monkeypatch: pytest.MonkeyPatch) -> None:
    (conn,) = _connections(monkeypatch)
    replies = [_result(1, None), _result(2, None, success=False), _result(3, None)]
    conn.on_send = lambda frame: conn.push(replies.pop(0)) if frame["type"] != "auth" else None
    events: list[object] = []
    with HassWebSocket(CONFIG) as ws:
        sub = ws.subscribe_trigger(events.append, {"platform": "state", "entity_id": "light.a"})
        conn.push({"id": sub, "type": "event", "event": {"variables": {}}})
        _wait_for(lambda: len(events) == 1)
        with pytest.raises(HassError):
            ws.subscribe_events(events.append)
        conn.push({"id": 2, "type": "event", "event": {"x": 1}})
        ws.unsubscribe(sub)
    assert conn.sent[1]["trigger"] == {"platform": "state", "entity_id": "light.a"}
    assert len(events) == 1


def test_concurrent_calls_get_their_own_results(monkeypatch: pytest.MonkeyPatch) -> None:
    (conn,) = _connections(monkeypatch)
    with HassWebSocket(CONFIG) as ws:
        t1, out1 = _in_thread(lambda: ws.call("first"))
        conn.wait_sent(2)
        t2, out2 = _in_thread(lambda: ws.call("second"))
        conn.wait_sent(3)
        ids = {str(f["type"]): f["id"] for f in conn.sent[1:]}
        conn.push(_result(ids["second"], "B"))
        t2.join(5)
        assert out2 == ["B"] and t1.is_alive()
        conn.push(_result(ids["first"], "A"))
        t1.join(5)
        assert out1 == ["A"]


def test_request_deadline_expires_and_late_answer_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    (conn,) = _connections(monkeypatch)
    with HassWebSocket(CONFIG) as ws:
        start = time.monotonic()
        with pytest.raises(HassTimeoutError) as exc_info:
            ws.request("never", timeout=0.1)
        assert 0.09 <= time.monotonic() - start < 3
        assert isinstance(exc_info.value, TimeoutError) and isinstance(exc_info.value, HassError)
        assert ws.is_connected
        conn.push(_result(1, "late"))
        _auto_reply(conn, {"next": "ok"})
        assert ws.call("next") == "ok"


def test_deadline_is_per_request_not_per_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    (conn,) = _connections(monkeypatch)
    stop = threading.Event()

    def chatter() -> None:
        while not stop.is_set():
            conn.push({"id": 77, "type": "event", "event": {}})
            time.sleep(0.01)

    noise = threading.Thread(target=chatter, daemon=True)
    with HassWebSocket(HassConfig(url="http://ha.test", token="secret", timeout=0.2)) as ws:
        noise.start()
        start = time.monotonic()
        with pytest.raises(HassTimeoutError):
            ws.call("never")
        stop.set()
        assert time.monotonic() - start < 2


def test_idle_connection_outlives_request_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    (conn,) = _connections(monkeypatch)
    _auto_reply(conn, {"ping": "pong"})
    with HassWebSocket(HassConfig(url="http://ha.test", token="secret", timeout=0.1)) as ws:
        time.sleep(0.4)
        assert ws.is_connected
        assert ws.call("ping") == "pong"


def test_peer_drop_fails_pending_fires_hook_once_and_allows_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _connections(monkeypatch, 2)
    seen: list[tuple[bool, BaseException | None]] = []
    ws = HassWebSocket(CONFIG, on_disconnect=lambda exc: seen.append((ws.is_connected, exc)))
    ws.connect()
    first.on_send = lambda frame: first.push(_result(frame["id"])) if frame["type"] == "subscribe_events" else None
    old_events: list[object] = []
    old_sub = ws.subscribe_events(old_events.append)
    thread, out = _in_thread(lambda: ws.call("pending"))
    first.wait_sent(3)
    first.drop()
    thread.join(5)
    assert len(out) == 1 and isinstance(out[0], HassConnectionError)
    _wait_for(lambda: len(seen) == 1)
    time.sleep(0.05)
    assert len(seen) == 1 and seen[0][0] is False and isinstance(seen[0][1], ConnectionClosedError)
    assert not ws.is_connected
    with pytest.raises(HassConnectionError):
        ws.call("after")
    ws.close()
    assert len(seen) == 1

    ws.connect()
    assert ws.is_connected
    _auto_reply(second, {"ping": "pong"})
    ws.unsubscribe(old_sub)
    second.push({"id": old_sub, "type": "event", "event": {"stale": True}})
    assert ws.call("ping") == "pong"
    assert old_events == []
    assert [f["type"] for f in second.sent[1:]] == ["ping"]
    ws.close()
    assert len(seen) == 1


def test_send_failure_is_wrapped_and_fires_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    (conn,) = _connections(monkeypatch)
    hook: list[BaseException | None] = []
    with HassWebSocket(CONFIG, on_disconnect=hook.append) as ws:
        conn.closed = True  # sends now fail like on a dead socket, recv is not told
        with pytest.raises(HassConnectionError):
            ws.call("x")
        _wait_for(lambda: len(hook) == 1)
        assert not ws.is_connected


def test_deliberate_close_does_not_fire_hook_and_fails_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    (conn,) = _connections(monkeypatch)
    hook: list[BaseException | None] = []
    ws = HassWebSocket(CONFIG, on_disconnect=hook.append)
    ws.connect()
    thread, out = _in_thread(lambda: ws.call("pending"))
    conn.wait_sent(2)
    ws.close()
    thread.join(5)
    assert len(out) == 1 and isinstance(out[0], HassConnectionError)
    time.sleep(0.05)
    assert hook == [] and not ws.is_connected


def test_failing_disconnect_hook_is_swallowed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (conn,) = _connections(monkeypatch)

    def hook(exc: BaseException | None) -> None:
        raise RuntimeError("hook broke")

    with caplog.at_level(logging.ERROR, logger="somestuff.hassstuff.client"):
        with HassWebSocket(CONFIG, on_disconnect=hook) as ws:
            conn.drop()
            _wait_for(lambda: "on_disconnect hook raised" in caplog.text)
            assert not ws.is_connected


def test_raising_callback_does_not_kill_reader(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (conn,) = _connections(monkeypatch)
    conn.on_send = lambda frame: conn.push(_result(frame["id"], "ok"))
    seen: list[object] = []

    def callback(event: dict[str, object]) -> None:
        seen.append(event)
        raise ValueError("callback broke")

    with caplog.at_level(logging.ERROR, logger="somestuff.hassstuff.client"):
        with HassWebSocket(CONFIG) as ws:
            sub = ws.subscribe_events(callback)
            conn.push({"id": sub, "type": "event", "event": {"n": 1}})
            conn.push({"id": sub, "type": "event", "event": {"n": 2}})
            _wait_for(lambda: len(seen) == 2)
            assert ws.call("still/alive") == "ok"
            assert ws.is_connected
    assert "callback broke" in caplog.text


def test_call_from_reader_thread_raises_instead_of_deadlocking(monkeypatch: pytest.MonkeyPatch) -> None:
    (conn,) = _connections(monkeypatch)
    conn.on_send = lambda frame: conn.push(_result(frame["id"], "ok"))
    outcome: list[BaseException] = []

    def callback(event: dict[str, object]) -> None:
        try:
            ws.call("from/callback")
        except BaseException as exc:
            outcome.append(exc)

    with HassWebSocket(CONFIG) as ws:
        sub = ws.subscribe_events(callback)
        conn.push({"id": sub, "type": "event", "event": {}})
        _wait_for(lambda: len(outcome) == 1)
        assert isinstance(outcome[0], HassError) and "reader thread" in str(outcome[0])
        assert ws.call("fine") == "ok"


@pytest.mark.parametrize("key", ["id", "type"])
def test_payload_cannot_override_id_or_type(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    (conn,) = _connections(monkeypatch)
    with HassWebSocket(CONFIG) as ws:
        with pytest.raises(HassError, match=key):
            ws.call("real/type", **{key: 99})
        with pytest.raises(HassError, match=key):
            ws.request("real/type", {key: 99})
    assert len(conn.sent) == 1  # only the auth frame


def test_ws_typed_wrappers(monkeypatch: pytest.MonkeyPatch) -> None:
    (conn,) = _connections(monkeypatch)
    answers: dict[str, object] = {
        "get_states": [{"entity_id": "light.a", "state": "on"}],
        "config/label_registry/list": [{"label_id": "l1", "name": "L"}],
        "config/floor_registry/list": [{"floor_id": "f1", "name": "F"}],
        "get_config": {"version": "2026.11.0"},
        "get_services": {"light": {"turn_on": {}}},
        "call_service": {"context": {"id": "c"}},
    }
    _auto_reply(conn, answers)
    with HassWebSocket(CONFIG) as ws:
        assert ws.get_states() == answers["get_states"]
        assert ws.label_registry() == answers["config/label_registry/list"]
        assert ws.floor_registry() == answers["config/floor_registry/list"]
        assert ws.get_config() == answers["get_config"]
        assert ws.get_services() == answers["get_services"]
        assert ws.call_service("light", "turn_on") == answers["call_service"]
        ws.call_service(
            "light",
            "turn_on",
            target={"entity_id": "light.a"},
            service_data={"brightness": 5},
            return_response=True,
        )
    assert [f["type"] for f in conn.sent[1:]] == [
        "get_states",
        "config/label_registry/list",
        "config/floor_registry/list",
        "get_config",
        "get_services",
        "call_service",
        "call_service",
    ]
    assert conn.sent[6] == {"id": 6, "type": "call_service", "domain": "light", "service": "turn_on"}
    assert conn.sent[7] == {
        "id": 7,
        "type": "call_service",
        "domain": "light",
        "service": "turn_on",
        "target": {"entity_id": "light.a"},
        "service_data": {"brightness": 5},
        "return_response": True,
    }


def test_ws_typed_wrappers_check_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    (conn,) = _connections(monkeypatch)
    _auto_reply(conn, {"get_states": {"x": 1}, "get_config": [1]})
    with HassWebSocket(CONFIG) as ws:
        with pytest.raises(HassError, match="get_states: expected list"):
            ws.get_states()
        with pytest.raises(HassError, match="get_config: expected object"):
            ws.get_config()


def test_real_loopback_roundtrip_events_and_drop() -> None:
    """End to end against a real websockets server on 127.0.0.1 (ephemeral port)."""
    from websockets.sync.server import ServerConnection
    from websockets.sync.server import serve

    handlers: list[ServerConnection] = []

    def handler(conn: ServerConnection) -> None:
        handlers.append(conn)
        conn.send(json.dumps({"type": "auth_required", "ha_version": "9.9"}))
        conn.recv()
        conn.send(json.dumps({"type": "auth_ok"}))
        try:
            for raw in conn:
                msg = json.loads(raw)
                if msg["type"] == "die":
                    conn.close()
                    break
                conn.send(json.dumps(_result(msg["id"], "pong")))
                if msg["type"] == "subscribe_events":
                    conn.send(json.dumps({"id": msg["id"], "type": "event", "event": {"hello": 1}}))
        except Exception:
            pass

    with serve(handler, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        lost = threading.Event()
        config = HassConfig(url=f"http://127.0.0.1:{port}", token="secret", timeout=5)
        ws = HassWebSocket(config, on_disconnect=lambda exc: lost.set())
        events: list[object] = []
        ws.connect()
        assert ws.ha_version == "9.9"
        ws.subscribe_events(events.append)
        _wait_for(lambda: events == [{"hello": 1}])
        assert ws.call("ping") == "pong"
        with pytest.raises(HassConnectionError):
            ws.call("die")
        assert lost.wait(5)
        assert not ws.is_connected
        ws.connect()
        assert ws.call("ping") == "pong"
        ws.close()
        server.shutdown()


PIPELINES = {
    "preferred_pipeline": "p1",
    "pipelines": [
        {"id": "p0", "name": "Other", "conversation_engine": "conversation.home_assistant"},
        {
            "id": "p1",
            "name": "Home Assistant",
            "conversation_engine": "conversation.home_assistant",
            "conversation_language": "de",
            "prefer_local_intents": False,
            "tts_engine": "tts.piper",
        },
    ],
}
ENTITIES = [
    {"entity_id": "conversation.claude", "platform": "anthropic"},
    {"entity_id": "ai_task.claude", "platform": "anthropic"},
    {"entity_id": "conversation.old", "platform": "anthropic", "disabled_by": "user"},
]


def _pipeline_conn(monkeypatch: pytest.MonkeyPatch, *answers: object) -> FakeConnection:
    frames: list[dict[str, object]] = [{"type": "auth_required", "ha_version": "2026.12.0"}, {"type": "auth_ok"}]
    frames += [{"id": n, "type": "result", "success": True, "result": a} for n, a in enumerate(answers, 1)]
    conn = FakeConnection(frames)
    _fake_connect(monkeypatch, conn)
    return conn


def _pipeline_set(*args: str) -> object:
    result = CliRunner().invoke(cli.app, ["--token", "secret", "pipeline", "set", *args])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


@pytest.mark.parametrize("check", [False, True])
def test_pipeline_set_platform_agent(isolated: Path, monkeypatch: pytest.MonkeyPatch, check: bool) -> None:
    conn = _pipeline_conn(monkeypatch, PIPELINES, ENTITIES, None)
    args = ["--agent-platform", "anthropic", "--language", "de", "--prefer-local-intents"]
    out = _pipeline_set(*args, *(["--check"] if check else []))
    assert out == {"changed": True, "pipeline": "Home Assistant", "agent": "conversation.claude"}
    updates = [f for f in conn.sent if f.get("type") == "assist_pipeline/pipeline/update"]
    if check:
        assert updates == []
    else:
        assert updates == [
            {
                "id": 3,
                "type": "assist_pipeline/pipeline/update",
                "pipeline_id": "p1",
                "name": "Home Assistant",
                "conversation_engine": "conversation.claude",
                "conversation_language": "de",
                "prefer_local_intents": True,
                "tts_engine": "tts.piper",
            }
        ]


def test_pipeline_set_unchanged_by_name(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _pipeline_conn(monkeypatch, PIPELINES)
    out = _pipeline_set("Other", "--agent", "conversation.home_assistant")
    assert out == {"changed": False, "pipeline": "Other", "agent": "conversation.home_assistant"}
    assert [f["type"] for f in conn.sent] == ["auth", "assist_pipeline/pipeline/list"]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--agent", "conversation.a", "--agent-platform", "x"], "exclusive"),
        ([], "nothing to change"),
        (["nope", "--language", "de"], "no pipeline nope"),
    ],
)
def test_pipeline_set_rejects(isolated: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], message: str) -> None:
    _pipeline_conn(monkeypatch, PIPELINES)
    result = CliRunner().invoke(cli.app, ["--token", "secret", "pipeline", "set", *args])
    assert result.exit_code == 2
    assert message in result.output


def test_pipeline_set_platform_without_agent(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pipeline_conn(monkeypatch, PIPELINES, ENTITIES)
    result = CliRunner().invoke(cli.app, ["--token", "secret", "pipeline", "set", "--agent-platform", "openai"])
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {
        "error": "no conversation entity of platform openai",
        "changed": False,
        "pipeline": "Home Assistant",
    }
    assert result.stderr == "error: no conversation entity of platform openai\n"


VOICE_ENTITIES = [
    *ENTITIES,
    {"entity_id": "stt.faster_whisper", "platform": "wyoming"},
    {"entity_id": "tts.sipstuff", "platform": "wyoming"},
    {"entity_id": "wake_word.openwakeword", "platform": "wyoming"},
]
STT_ENGINES = {"providers": [{"engine_id": "stt.faster_whisper", "supported_languages": ["de"]}]}
TTS_ENGINES = {"providers": [{"engine_id": "tts.sipstuff", "supported_languages": ["de"]}]}
VOICES = {"voices": [{"voice_id": "anton", "name": "Anton"}, {"voice_id": "berta", "name": "Berta"}]}
VOICE_ARGS = ["--stt-platform", "wyoming", "--stt-language", "de", "--tts-platform", "wyoming", "--tts-language", "de"]


def _sent(conn: FakeConnection, msg_type: str) -> list[dict[str, object]]:
    return [f for f in conn.sent if f.get("type") == msg_type]


@pytest.mark.parametrize("check", [False, True])
def test_pipeline_set_stt_tts_by_platform(isolated: Path, monkeypatch: pytest.MonkeyPatch, check: bool) -> None:
    answers = [PIPELINES, VOICE_ENTITIES, VOICE_ENTITIES, STT_ENGINES, VOICE_ENTITIES, TTS_ENGINES, VOICES, None]
    conn = _pipeline_conn(monkeypatch, *answers)
    args = ["--agent-platform", "anthropic", "--language", "de", "--prefer-local-intents", *VOICE_ARGS]
    out = _pipeline_set(*args, *(["--check"] if check else []))
    assert out == {
        "changed": True,
        "pipeline": "Home Assistant",
        "agent": "conversation.claude",
        "stt": "stt.faster_whisper",
        "tts": "tts.sipstuff",
        "voice": "anton",
    }
    assert _sent(conn, "stt/engine/list")[0]["language"] == "de"
    assert _sent(conn, "tts/engine/voices")[0] | {"id": 0} == {
        "id": 0,
        "type": "tts/engine/voices",
        "engine_id": "tts.sipstuff",
        "language": "de",
    }
    updates = _sent(conn, "assist_pipeline/pipeline/update")
    if check:
        assert updates == []
    else:
        assert updates[0] | {"id": 0} == {
            "id": 0,
            "type": "assist_pipeline/pipeline/update",
            "pipeline_id": "p1",
            "name": "Home Assistant",
            "conversation_engine": "conversation.claude",
            "conversation_language": "de",
            "prefer_local_intents": True,
            "stt_engine": "stt.faster_whisper",
            "stt_language": "de",
            "tts_engine": "tts.sipstuff",
            "tts_language": "de",
            "tts_voice": "anton",
        }


def test_pipeline_set_stt_tts_unchanged_keeps_current_voice(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    current = {
        "id": "p1",
        "name": "Home Assistant",
        "stt_engine": "stt.faster_whisper",
        "stt_language": "de",
        "tts_engine": "tts.sipstuff",
        "tts_language": "de",
        "tts_voice": "berta",
    }
    listing = {"preferred_pipeline": "p1", "pipelines": [current]}
    conn = _pipeline_conn(monkeypatch, listing, STT_ENGINES, TTS_ENGINES, VOICES)
    out = _pipeline_set("--stt", "stt.faster_whisper", "--tts", "tts.sipstuff")
    assert out == {
        "changed": False,
        "pipeline": "Home Assistant",
        "stt": "stt.faster_whisper",
        "tts": "tts.sipstuff",
        "voice": "berta",
    }
    assert _sent(conn, "assist_pipeline/pipeline/update") == []


@pytest.mark.parametrize(("current", "changed"), [("en", True), ("de", False)])
def test_pipeline_set_pipeline_language(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, current: str, changed: bool
) -> None:
    listing = {"preferred_pipeline": "p1", "pipelines": [{"id": "p1", "name": "Home Assistant", "language": current}]}
    conn = _pipeline_conn(monkeypatch, listing, None)
    out = _pipeline_set("--pipeline-language", "de")
    assert out == {"changed": changed, "pipeline": "Home Assistant"}
    updates = _sent(conn, "assist_pipeline/pipeline/update")
    assert [u["language"] for u in updates] == (["de"] if changed else [])


def test_pipeline_set_tts_voice_by_name(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pipeline_conn(monkeypatch, PIPELINES, TTS_ENGINES, VOICES, None)
    out = _pipeline_set("--tts", "tts.sipstuff", "--tts-language", "de", "--tts-voice", "Berta")
    assert out["voice"] == "berta" and out["changed"] is True


def _pipeline_fail(*args: str) -> tuple[int, dict[str, object], str]:
    result = CliRunner().invoke(cli.app, ["--token", "secret", "pipeline", "set", *args])
    return result.exit_code, json.loads(result.stdout), result.stderr


@pytest.mark.parametrize(
    ("args", "answers", "code", "message"),
    [
        (
            ["--stt", "stt.faster_whisper", "--stt-language", "fr"],
            [{"providers": [{"engine_id": "stt.faster_whisper", "supported_languages": []}]}],
            1,
            "stt.faster_whisper does not support language fr",
        ),
        (
            ["--stt", "stt.faster_whisper", "--stt-language", "de"],
            [{"providers": [{"engine_id": "stt.faster_whisper", "supported_languages": ["de-DE"]}]}],
            1,
            "stt.faster_whisper does not support language de (close matches: de-DE)",
        ),
        (["--stt", "stt.nope", "--stt-language", "de"], [STT_ENGINES], 1, "no stt engine stt.nope"),
        (
            ["--tts-platform", "wyoming"],
            [[*VOICE_ENTITIES, {"entity_id": "tts.piper", "platform": "wyoming"}]],
            1,
            "several tts entities of platform wyoming: tts.piper, tts.sipstuff; use --tts",
        ),
        (
            ["--tts", "tts.sipstuff", "--tts-language", "de", "--tts-voice", "Zoe"],
            [TTS_ENGINES, VOICES],
            1,
            "tts.sipstuff has no voice Zoe for de; offered: Anton, Berta",
        ),
        (["--stt-language", "de"], [], 2, "--stt-language needs an STT engine"),
        (["--stt", "stt.a", "--stt-platform", "wyoming"], [], 2, "--stt and --stt-platform are exclusive"),
    ],
)
def test_pipeline_set_engine_errors(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], answers: list[object], code: int, message: str
) -> None:
    conn = _pipeline_conn(monkeypatch, PIPELINES, *answers)
    exit_code, out, err = _pipeline_fail(*args)
    assert exit_code == code
    assert out == {"error": message, "changed": False, "pipeline": "Home Assistant"}
    assert err.strip() == f"error: {message}"
    assert _sent(conn, "assist_pipeline/pipeline/update") == []


def _field(name: str, value: object) -> dict[str, object]:
    return {"name": name, "default": None, "description": {"suggested_value": value}}


class FakeSubentryFlows:
    """Two-step reconfigure flow (init, model) as the anthropic integration runs it."""

    def __init__(self, saved: dict[str, object]) -> None:
        self.saved = saved
        self.posts: list[tuple[str, object]] = []
        self.deleted: list[str] = []
        self.hiccups: list[httpx.Response] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET":
            return httpx.Response(200, json=[{"entry_id": "e1", "domain": "anthropic"}])
        if request.method == "DELETE":
            self.deleted.append(path.rsplit("/", 1)[1])
            return httpx.Response(200, json={"message": "ok"})
        body = json.loads(request.content)
        self.posts.append((path, body))
        if self.hiccups:
            return self.hiccups.pop(0)
        if path.endswith("/subentries/flow"):
            fields = [_field(k, self.saved[k]) for k in ("prompt", "recommended", "chat_model")]
            return httpx.Response(200, json={"type": "form", "flow_id": "f1", "step_id": "init", "data_schema": fields})
        if "prompt" in body and body.get("recommended") is not False:
            return httpx.Response(200, json={"type": "abort", "reason": "reconfigure_successful"})
        if "max_tokens" not in body:
            fields = [_field(k, self.saved[k]) for k in ("max_tokens", "web_search")]
            fields.append({"name": "code_execution", "default": False})
            return httpx.Response(
                200,
                json={"type": "form", "flow_id": "f1", "step_id": "model", "last_step": True, "data_schema": fields},
            )
        self.saved.update(body)
        return httpx.Response(200, json={"type": "abort", "reason": "reconfigure_successful"})


SAVED = {"prompt": "p", "recommended": False, "chat_model": "m1", "max_tokens": 3000, "web_search": False}
SUBENTRIES = [
    {"subentry_id": "s1", "subentry_type": "conversation", "title": "Conv"},
    {"subentry_id": "s2", "subentry_type": "ai_task_data", "title": "Task"},
]


def _subentry_set(
    monkeypatch: pytest.MonkeyPatch, flows: FakeSubentryFlows, *args: str
) -> tuple[int, object, BaseException | None]:
    _pipeline_conn(monkeypatch, SUBENTRIES)
    monkeypatch.setattr(cli, "HassRest", lambda config: HassRest(config, transport=httpx.MockTransport(flows.handler)))
    result = CliRunner().invoke(cli.app, ["--token", "secret", "subentry", "set", "anthropic", *args])
    output = json.loads(result.output) if result.exit_code == 0 else result.output
    return result.exit_code, output, result.exception


@pytest.mark.parametrize("check", [False, True])
def test_subentry_set_two_steps(isolated: Path, monkeypatch: pytest.MonkeyPatch, check: bool) -> None:
    flows = FakeSubentryFlows(dict(SAVED))
    args = ["--type", "conversation", "max_tokens=16384", "web_search=true", "code_execution=false"]
    code, out, _ = _subentry_set(monkeypatch, flows, *args, *(["--check"] if check else []))
    assert code == 0 and out == {"changed": ["Conv"]}
    init_input = flows.posts[1][1]
    assert init_input == {"prompt": "p", "recommended": False, "chat_model": "m1"}
    if check:
        assert len(flows.posts) == 2 and flows.deleted == ["f1"]
        assert flows.saved == SAVED
    else:
        assert flows.posts[2][1] == {"max_tokens": 16384, "web_search": True, "code_execution": False}
        assert flows.deleted == []
        assert flows.saved["max_tokens"] == 16384


def test_subentry_set_unchanged_aborts_flow(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    flows = FakeSubentryFlows(dict(SAVED))
    code, out, _ = _subentry_set(monkeypatch, flows, "--type", "conversation", "chat_model=m1", "max_tokens=3000")
    assert code == 0 and out == {"changed": []}
    assert flows.deleted == ["f1"]


def test_subentry_set_unknown_field(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    flows = FakeSubentryFlows(dict(SAVED))
    code, out, _ = _subentry_set(monkeypatch, flows, "--type", "conversation", "max_tokens=1", "bogus=1", "--check")
    assert code == 1
    assert json.loads(str(out).splitlines()[0]) == {
        "error": "Conv (step model): no step offers ['bogus']",
        "changed": [],
        "flow": {"subentry": "Conv", "step": "model", "type": "form"},
    }
    assert flows.deleted == ["f1"] and flows.saved == SAVED


def _subentry_run(
    monkeypatch: pytest.MonkeyPatch, flows: FakeSubentryFlows, *args: str
) -> tuple[int, dict[str, object], str]:
    _pipeline_conn(monkeypatch, SUBENTRIES)
    monkeypatch.setattr(cli, "HassRest", lambda config: HassRest(config, transport=httpx.MockTransport(flows.handler)))
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    result = CliRunner().invoke(cli.app, ["--token", "secret", "subentry", "set", "anthropic", *args])
    return result.exit_code, json.loads(result.stdout), result.stderr


NOT_LOADED = httpx.Response(200, json={"type": "abort", "flow_id": "f0", "reason": "entry_not_loaded"})
API_ERROR = httpx.Response(
    200, json={"type": "form", "flow_id": "f0", "step_id": "init", "errors": {"chat_model": "api_error"}}
)
SERVER_ERROR = httpx.Response(500, text="500 Internal Server Error")


@pytest.mark.parametrize("hiccup", [NOT_LOADED, API_ERROR, SERVER_ERROR])
def test_subentry_set_retries_transient(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, hiccup: httpx.Response
) -> None:
    flows = FakeSubentryFlows(dict(SAVED))
    flows.hiccups = [hiccup, hiccup]
    code, out, err = _subentry_run(monkeypatch, flows, "--type", "conversation", "max_tokens=16384")
    assert code == 0 and out == {"changed": ["Conv"]}
    assert err.count("retrying after:") == 2
    assert flows.saved["max_tokens"] == 16384


def test_subentry_set_gives_up_after_wait(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    flows = FakeSubentryFlows(dict(SAVED))
    flows.hiccups = [NOT_LOADED]
    code, out, err = _subentry_run(monkeypatch, flows, "--type", "conversation", "--wait", "0", "max_tokens=1")
    assert code == 1
    assert out == {
        "error": "Conv (step start): entry_not_loaded",
        "changed": [],
        "flow": {"subentry": "Conv", "step": "start", "type": "abort", "reason": "entry_not_loaded"},
    }
    assert err == "error: Conv (step start): entry_not_loaded\n"
    assert flows.deleted == []


def test_subentry_set_permanent_form_error_is_not_retried(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    flows = FakeSubentryFlows(dict(SAVED))
    flows.hiccups = [
        httpx.Response(200, json={"type": "form", "flow_id": "f0", "step_id": "init", "errors": {"chat_model": "x"}})
    ]
    code, out, err = _subentry_run(monkeypatch, flows, "--type", "conversation", "max_tokens=1")
    assert code == 1 and "retrying" not in err
    assert out["flow"] == {"subentry": "Conv", "step": "init", "type": "form", "errors": {"chat_model": "x"}}


def test_subentry_set_reports_progress(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    flows = FakeSubentryFlows(dict(SAVED))
    original = flows.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("subentry_id") == "s2":
            return httpx.Response(400, json={"message": "bad"})
        return original(request)

    flows.handler = handler  # type: ignore[method-assign]
    code, out, _ = _subentry_run(monkeypatch, flows, "max_tokens=16384")
    assert code == 1
    assert out["changed"] == ["Conv"]
    assert str(out["error"]).startswith("Task (step start): POST /config/config_entries/subentries/flow -> HTTP 400")
    assert out["flow"] == {"subentry": "Task", "step": "start", "status": 400}


def test_subentry_set_usage_error_prints_json(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, out, _ = _subentry_run(monkeypatch, FakeSubentryFlows(dict(SAVED)))
    assert code == 2 and out == {"error": "nothing to change", "changed": []}
