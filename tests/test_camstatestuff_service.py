import datetime
import json
from pathlib import Path

import jinja2
import pytest

from somestuff.camstatestuff.service import (
    Analysis,
    CamStateService,
    MqttConfig,
    ServiceConfig,
    discovery_message,
    load_mqtt_config,
    load_service_config,
)
from somestuff.camstatestuff.settings import apply_env
from somestuff.camstatestuff.source import SourceError, load_source_config


class FakePublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str, bool]] = []
        self.will: tuple[str, str] | None = None
        self.on_connect = None
        self.subs: dict = {}
        self.stopped = False

    def start(self, will_topic: str, will_payload: str) -> None:
        self.will = (will_topic, will_payload)

    def publish(self, topic: str, payload: str, retain: bool = True) -> None:
        self.messages.append((topic, payload, retain))

    def subscribe(self, topic, callback) -> None:
        self.subs[topic] = callback

    def set_on_connect(self, callback) -> None:
        self.on_connect = callback

    def stop(self) -> None:
        self.stopped = True

    def topic(self, name: str) -> list[str]:
        return [p for t, p, _ in self.messages if t == f"camstate/example_gate/{name}"]


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def make(states, *, debounce=2, unknown_after=3, interval=5.0, clock=None, wait=None, save_dir=None, heartbeat=None):
    it = iter(states)
    clock = clock or Clock()

    def fetch() -> bytes:
        item = next(it)
        if isinstance(item, Exception):
            raise item
        return b"jpeg-" + item.encode()

    def analyze(data: bytes) -> Analysis:
        state = data.decode().removeprefix("jpeg-")
        return Analysis(state, "r", False, {"p_min": 0.9, "p_weighted": 0.8})  # type: ignore[arg-type]

    pub = FakePublisher()
    svc = CamStateService(
        ServiceConfig(
            interval_s=interval,
            debounce=debounce,
            unknown_after=unknown_after,
            save_changes_dir=save_dir,
            save_changes_max=2,
            heartbeat_file=heartbeat,
        ),
        MqttConfig(),
        fetch=fetch,
        analyze=analyze,
        publisher=pub,
        clock=clock,
        wall=lambda: datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        wait=wait,
    )
    return svc, pub


def test_debounce_publishes_after_consecutive_results() -> None:
    svc, pub = make(["closed", "closed", "not_closed", "closed", "not_closed", "not_closed"])
    for _ in range(6):
        svc.cycle()
    assert pub.topic("state") == ["closed", "not_closed"]


def test_unknown_after_consecutive_unknowns() -> None:
    svc, pub = make(
        ["closed", "closed", RuntimeError("x"), "unknown", "closed", RuntimeError("x"), "unknown", "unknown"]
    )
    for _ in range(8):
        svc.cycle()
    assert pub.topic("state") == ["closed", "unknown"]


def test_fetch_error_attributes_and_content() -> None:
    svc, pub = make([SourceError("boom")])
    svc.cycle()
    attrs = json.loads(pub.topic("attributes")[-1])
    assert attrs["raw_state"] == "unknown" and "boom" in attrs["reason"]
    svc2, pub2 = make(["closed"])
    svc2.cycle()
    attrs = json.loads(pub2.topic("attributes")[-1])
    for key in ("fetch_ms", "eval_ms", "cycle_ms", "frame_bytes", "consecutive", "last_change", "overruns", "version"):
        assert key in attrs
    assert attrs["measurements"] == {"p_min": 0.9, "p_weighted": 0.8}
    assert attrs["frame_bytes"] == len(b"jpeg-closed")


def test_discovery_payload_shape_and_templates() -> None:
    topic, payload = discovery_message(MqttConfig())
    assert topic == "homeassistant/device/example_gate/config"
    assert payload["o"]["name"] and payload["dev"]["ids"]
    cmps = payload["cmps"]
    assert {c["p"] for c in cmps.values()} == {"binary_sensor", "sensor"}
    assert len({c["unique_id"] for c in cmps.values()}) == len(cmps)
    assert set(cmps) >= {"binary", "state", "fetch_ms", "eval_ms", "m_p_min", "m_p_weighted"}
    assert cmps["binary"]["device_class"] == "garage_door"
    assert cmps["state"]["json_attributes_topic"] == "camstate/example_gate/attributes"
    env = jinja2.Environment()
    render = lambda tpl, **kw: env.from_string(tpl).render(**kw)  # noqa: E731
    tpl = cmps["binary"]["value_template"]
    assert [render(tpl, value=v) for v in ("closed", "not_closed", "unknown")] == ["OFF", "ON", "None"]
    tpl = cmps["m_p_min"]["value_template"]
    assert render(tpl, value_json={"measurements": {"p_min": 0.5}}) == "0.5"
    assert render(tpl, value_json={"measurements": {"p_min": -1.0}}) == "None"
    assert render(tpl, value_json={"measurements": {}}) == "None"
    json.dumps(payload)


def test_announce_publishes_discovery_and_online_retained() -> None:
    svc, pub = make(["closed"])
    svc.start()
    assert pub.will == ("camstate/example_gate/availability", "offline")
    assert pub.on_connect is not None
    pub.on_connect()
    topics = [t for t, _, r in pub.messages if r]
    assert "homeassistant/device/example_gate/config" in topics
    assert pub.topic("availability") == ["online"]
    pub.messages.clear()
    pub.subs["homeassistant/status"]("online")
    assert any(t.endswith("/config") for t, _, _ in pub.messages)


def test_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = {"mqtt": {"host": "a", "port": 1883}, "service": {"interval_s": 5}, "source": {"hass": {"token": "x"}}}
    env = {
        "CAMSTATE_MQTT__HOST": "broker",
        "CAMSTATE_MQTT__PASSWORD": "pw",
        "CAMSTATE_SERVICE__INTERVAL_S": "2.5",
        "CAMSTATE_SOURCE__HASS__TOKEN": "tok",
        "CAMSTATE_MQTT__USERNAME": "",
        "CAMSTATE_CONFIG_PATH": "/ignored",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert raw["mqtt"]["host"] == "a"
    mqtt = load_mqtt_config(raw)
    assert mqtt.host == "broker" and mqtt.password is not None and mqtt.password.get_secret_value() == "pw"
    assert mqtt.username is None
    assert load_service_config(raw).interval_s == 2.5
    assert load_source_config(raw).hass.resolve_token() == "tok"
    assert apply_env({}, {"CAMSTATE_DETECTOR__X": "1"}) == {}


def test_overrun_counts_and_resyncs() -> None:
    clock = Clock()
    waits: list[float] = []
    durations = iter([1.0, 7.0, 1.0])
    svc, pub = make(["closed"] * 3, clock=clock)

    original = svc._fetch

    def slow() -> bytes:
        clock.now += next(durations)
        return original()

    svc._fetch = slow

    def wait(timeout: float) -> bool:
        waits.append(round(timeout, 3))
        clock.now += timeout
        return len(waits) >= 2

    svc._wait = wait
    svc.run()
    assert svc.overruns == 1
    assert waits[0] == 4.0
    assert len(waits) == 2 and waits[1] == 4.0


def test_clean_shutdown_publishes_offline() -> None:
    svc, pub = make(["closed"] * 5, wait=lambda t: True)
    svc.start()
    svc.run()
    svc.shutdown()
    assert pub.messages[-1] == ("camstate/example_gate/availability", "offline", True)
    assert pub.stopped


def test_stop_event_ends_loop() -> None:
    svc, pub = make(["closed"] * 5)
    svc.stop()
    svc.run()
    assert pub.messages == []


def test_save_changes_cap_and_heartbeat(tmp_path: Path) -> None:
    states = ["closed", "closed", "not_closed", "not_closed", "closed", "closed"]
    hb = tmp_path / "hb"
    svc, _ = make(states, save_dir=tmp_path / "saved", heartbeat=hb)
    stamps = iter(range(10))
    svc._wall = lambda: datetime.datetime(2026, 1, 1, 0, 0, next(stamps), tzinfo=datetime.UTC)
    for _ in states:
        svc.cycle()
    names = sorted(p.name for p in (tmp_path / "saved").iterdir())
    assert len(names) == 2 and names[-1].endswith("_closed.jpg")
    assert hb.exists()
