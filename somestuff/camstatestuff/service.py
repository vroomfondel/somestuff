"""Poll loop: fetch, evaluate, debounce, publish to MQTT with Home Assistant discovery."""

import datetime
import json
import math
import signal
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from somestuff.camstatestuff import __version__
from somestuff.camstatestuff.publisher import PahoPublisher, Publisher
from somestuff.camstatestuff.settings import apply_env

type State = Literal["closed", "not_closed", "unknown"]

ORIGIN_URL = "https://github.com/vroomfondel/somestuff"
HA_STATUS_TOPIC = "homeassistant/status"
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ServiceConfig(_Model):
    interval_s: Annotated[float, Field(gt=0)] = 5.0
    debounce: Annotated[int, Field(ge=1)] = 2
    unknown_after: Annotated[int, Field(ge=1)] = 3
    reference_dir: Path | None = None
    save_changes_dir: Path | None = None
    save_changes_max: Annotated[int, Field(ge=1)] = 200
    heartbeat_file: Path | None = None


class MqttConfig(_Model):
    enabled: bool = True
    host: str = "mosquitto.local"
    port: Annotated[int, Field(ge=1, le=65535)] = 1883
    username: str | None = None
    password: SecretStr | None = None
    client_id: str = ""
    qos: Annotated[int, Field(ge=0, le=2)] = 1
    keepalive: Annotated[int, Field(ge=5)] = 60
    tls: bool = False
    tls_ca: str | None = None
    tls_cert: str | None = None
    tls_key: str | None = None
    tls_insecure: bool = False
    base_topic: str = "camstate"
    object_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")] = "example_gate"
    device_name: str = "Example gate"
    discovery: bool = True
    discovery_prefix: str = "homeassistant"
    device_class: str | None = "garage_door"
    diagnostic_measurements: list[str] = Field(default_factory=lambda: ["p_min", "p_weighted"])

    @property
    def topic(self) -> str:
        return f"{self.base_topic.strip('/')}/{self.object_id}"


def load_service_config(raw: Mapping[str, Any]) -> ServiceConfig:
    return ServiceConfig.model_validate(apply_env(raw).get("service") or {})


def load_mqtt_config(raw: Mapping[str, Any]) -> MqttConfig:
    return MqttConfig.model_validate(apply_env(raw).get("mqtt") or {})


@dataclass(frozen=True)
class Analysis:
    state: State
    reason: str
    night: bool
    measurements: dict[str, float] = field(default_factory=dict)


@dataclass
class CycleTimings:
    fetch_ms: float = 0.0
    eval_ms: float = 0.0
    cycle_ms: float = 0.0
    frame_bytes: int = 0


def discovery_message(cfg: MqttConfig) -> tuple[str, dict[str, Any]]:
    """Single device-based discovery message (``<prefix>/device/<object_id>/config``)."""
    base = cfg.topic
    state_topic = f"{base}/state"
    attr_topic = f"{base}/attributes"
    oid = cfg.object_id
    binary: dict[str, Any] = {
        "p": "binary_sensor",
        "unique_id": f"{oid}_binary",
        "name": None,
        "state_topic": state_topic,
        "value_template": "{% if value == 'closed' %}OFF{% elif value == 'not_closed' %}ON{% else %}None{% endif %}",
        "payload_on": "ON",
        "payload_off": "OFF",
    }
    if cfg.device_class:
        binary["device_class"] = cfg.device_class
    components: dict[str, dict[str, Any]] = {
        "binary": binary,
        "state": {
            "p": "sensor",
            "unique_id": f"{oid}_state",
            "name": "State",
            "state_topic": state_topic,
            "device_class": "enum",
            "options": ["closed", "not_closed", "unknown"],
            "json_attributes_topic": attr_topic,
        },
    }
    for key, label in (("fetch_ms", "Fetch time"), ("eval_ms", "Evaluation time")):
        components[key] = _diagnostic(oid, key, label, attr_topic, f"value_json.{key}", "ms")
    for name in cfg.diagnostic_measurements:
        expr = f"(value_json.measurements.{name} | default(-1)) if (value_json.measurements.{name} | default(-1)) >= 0 else none"
        components[f"m_{name}"] = _diagnostic(oid, f"m_{name}", name, attr_topic, expr, None)
    payload: dict[str, Any] = {
        "dev": {"ids": [f"camstate_{oid}"], "name": cfg.device_name, "mdl": "camstatestuff"},
        "o": {"name": "somestuff-camstatestuff", "sw": __version__, "url": ORIGIN_URL},
        "availability_topic": f"{base}/availability",
        "payload_available": "online",
        "payload_not_available": "offline",
        "qos": cfg.qos,
        "cmps": components,
    }
    return f"{cfg.discovery_prefix.strip('/')}/device/{oid}/config", payload


def _diagnostic(oid: str, key: str, label: str, topic: str, expr: str, unit: str | None) -> dict[str, Any]:
    component: dict[str, Any] = {
        "p": "sensor",
        "unique_id": f"{oid}_{key}",
        "name": label,
        "state_topic": topic,
        "value_template": "{{ " + expr + " }}",
        "state_class": "measurement",
        "entity_category": "diagnostic",
        "suggested_display_precision": 2 if unit is None else 0,
    }
    if unit:
        component["unit_of_measurement"] = unit
    return component


class CamStateService:
    def __init__(
        self,
        service: ServiceConfig,
        mqtt: MqttConfig,
        *,
        fetch: Callable[[], bytes],
        analyze: Callable[[bytes], Analysis],
        publisher: Publisher | None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(datetime.UTC),
        wait: Callable[[float], bool] | None = None,
    ) -> None:
        self.service = service
        self.mqtt = mqtt
        self._fetch = fetch
        self._analyze = analyze
        self._pub = publisher
        self._clock = clock
        self._wall = wall
        self._stop = threading.Event()
        self._wait = wait or self._stop.wait
        self._lock = threading.Lock()
        self.published: State | None = None
        self.candidate: State | None = None
        self.candidate_count = 0
        self.unknown_run = 0
        self.overruns = 0
        self.last_change: str | None = None
        self.last_frame: str | None = None
        self._attributes: dict[str, Any] | None = None

    def stop(self) -> None:
        self._stop.set()

    def start(self, announce: bool = True) -> None:
        if self._pub is None:
            return
        if announce:
            self._pub.set_on_connect(self._announce)
            self._pub.subscribe(HA_STATUS_TOPIC, self._on_ha_status)
        self._pub.start(f"{self.mqtt.topic}/availability", "offline")

    def shutdown(self, offline: bool = True) -> None:
        if self._pub is None:
            return
        if offline:
            self._pub.publish(f"{self.mqtt.topic}/availability", "offline")
        self._pub.stop()

    def _announce(self) -> None:
        if self._pub is None:
            return
        with self._lock:
            if self.mqtt.discovery:
                topic, payload = discovery_message(self.mqtt)
                self._pub.publish(topic, json.dumps(payload))
            if self.published is not None:
                self._pub.publish(f"{self.mqtt.topic}/state", self.published)
            if self._attributes is not None:
                self._pub.publish(f"{self.mqtt.topic}/attributes", json.dumps(self._attributes))
            self._pub.publish(f"{self.mqtt.topic}/availability", "online")

    def _on_ha_status(self, payload: str) -> None:
        if payload.strip() == "online":
            logger.info("Home Assistant came online, republishing discovery")
            self._announce()

    def _measure(self) -> tuple[Analysis, bytes | None, CycleTimings]:
        timings = CycleTimings()
        data: bytes | None = None
        t0 = self._clock()
        try:
            data = self._fetch()
            t1 = self._clock()
            timings.fetch_ms = (t1 - t0) * 1000
            timings.frame_bytes = len(data)
            analysis = self._analyze(data)
            timings.eval_ms = (self._clock() - t1) * 1000
        except Exception as exc:
            if data is None:
                timings.fetch_ms = (self._clock() - t0) * 1000
            logger.warning(f"cycle failed: {type(exc).__name__}: {exc}")
            analysis = Analysis("unknown", f"error: {type(exc).__name__}: {exc}", False)
        return analysis, data, timings

    def _debounce(self, state: State) -> State | None:
        if state == "unknown":
            self.unknown_run += 1
            if self.unknown_run >= self.service.unknown_after:
                return "unknown"
            return None
        self.unknown_run = 0
        if state == self.candidate:
            self.candidate_count += 1
        else:
            self.candidate = state
            self.candidate_count = 1
        if self.candidate_count >= self.service.debounce:
            return state
        return None

    def cycle(self) -> Analysis:
        started = self._clock()
        analysis, data, timings = self._measure()
        timings.cycle_ms = (self._clock() - started) * 1000
        now = self._wall().isoformat(timespec="seconds")
        self.last_frame = now
        decided = self._debounce(analysis.state)
        changed = decided is not None and decided != self.published
        if changed and decided is not None:
            previous = self.published
            self.published = decided
            self.last_change = now
            logger.info(f"state {previous or 'none'} -> {decided} ({analysis.reason})")
            if data is not None:
                self._save_change(data, decided)
        attributes = self._build_attributes(analysis, timings)
        with self._lock:
            self._attributes = attributes
        if self._pub is not None:
            if changed and self.published is not None:
                self._pub.publish(f"{self.mqtt.topic}/state", self.published)
            self._pub.publish(f"{self.mqtt.topic}/attributes", json.dumps(attributes))
        self._touch_heartbeat()
        logger.debug(
            f"raw={analysis.state} published={self.published} fetch={timings.fetch_ms:.0f}ms "
            f"eval={timings.eval_ms:.0f}ms cycle={timings.cycle_ms:.0f}ms bytes={timings.frame_bytes}"
        )
        return analysis

    def _build_attributes(self, analysis: Analysis, timings: CycleTimings) -> dict[str, Any]:
        return {
            "raw_state": analysis.state,
            "reason": analysis.reason,
            "night": analysis.night,
            "measurements": {
                k: (round(float(v), 4) if math.isfinite(v) else None) for k, v in analysis.measurements.items()
            },
            "fetch_ms": round(timings.fetch_ms, 1),
            "eval_ms": round(timings.eval_ms, 1),
            "cycle_ms": round(timings.cycle_ms, 1),
            "frame_bytes": timings.frame_bytes,
            "consecutive": self.unknown_run if analysis.state == "unknown" else self.candidate_count,
            "last_change": self.last_change,
            "last_frame": self.last_frame,
            "overruns": self.overruns,
            "interval_s": self.service.interval_s,
            "version": __version__,
        }

    def _save_change(self, data: bytes, state: State) -> None:
        directory = self.service.save_changes_dir
        if directory is None:
            return
        try:
            directory.mkdir(parents=True, exist_ok=True)
            stamp = self._wall().strftime("%Y%m%dT%H%M%S")
            (directory / f"{stamp}_{state}.jpg").write_bytes(data)
            files = sorted(p for p in directory.glob("*.jpg"))
            for old in files[: max(0, len(files) - self.service.save_changes_max)]:
                old.unlink()
        except OSError as exc:
            logger.warning(f"saving frame failed: {exc}")

    def _touch_heartbeat(self) -> None:
        path = self.service.heartbeat_file
        if path is None:
            return
        try:
            path.touch()
        except OSError as exc:
            logger.warning(f"heartbeat {path}: {exc}")

    def run(self) -> None:
        interval = self.service.interval_s
        due = self._clock()
        while not self._stop.is_set():
            self.cycle()
            due += interval
            now = self._clock()
            if now > due:
                self.overruns += 1
                logger.warning(f"cycle overran the {interval:g}s interval by {(now - due) * 1000:.0f} ms")
                due = now
            elif self._wait(due - now):
                break

    def once(self) -> Analysis:
        started = self._clock()
        data = self._fetch()
        fetched = self._clock()
        analysis = self._analyze(data)
        done = self._clock()
        timings = CycleTimings((fetched - started) * 1000, (done - fetched) * 1000, (done - started) * 1000, len(data))
        self.last_frame = self.last_change = self._wall().isoformat(timespec="seconds")
        self.published = analysis.state
        attributes = self._build_attributes(analysis, timings)
        self._attributes = attributes
        if self._pub is not None:
            self._pub.publish(f"{self.mqtt.topic}/state", analysis.state)
            self._pub.publish(f"{self.mqtt.topic}/attributes", json.dumps(attributes))
        print(json.dumps({"state": analysis.state, **attributes}, indent=2))
        return analysis


def _build_analyzer(raw: Mapping[str, Any], reference_dir: Path | None) -> Callable[[bytes], Analysis]:
    from somestuff.camstatestuff.config import load_detector_config
    from somestuff.camstatestuff.detector import build_references, decode_image, evaluate

    detector_config = load_detector_config(raw)
    images = []
    if reference_dir is not None and reference_dir.is_dir():
        for path in sorted(reference_dir.iterdir()):
            if path.suffix.lower() in IMAGE_SUFFIXES:
                images.append(decode_image(path.read_bytes()))
    if not images:
        logger.warning(f"no reference images in {reference_dir}; alignment and edge comparison are degraded")
    else:
        logger.info(f"{len(images)} reference image(s) loaded from {reference_dir}")
    references = build_references(images, detector_config)

    def analyze(data: bytes) -> Analysis:
        result = evaluate(decode_image(data), detector_config, references)
        return Analysis(result.state, result.reason, result.night, dict(result.measurements))

    return analyze


def run_service(raw_config: Mapping[str, Any], once: bool = False) -> None:
    from somestuff.camstatestuff.source import FrameSource, load_source_config

    service_cfg = load_service_config(raw_config)
    mqtt_cfg = load_mqtt_config(raw_config)
    source = FrameSource(load_source_config(raw_config))
    analyze = _build_analyzer(raw_config, service_cfg.reference_dir)
    password = mqtt_cfg.password.get_secret_value() if mqtt_cfg.password else None
    publisher: Publisher | None = None
    if mqtt_cfg.enabled:
        publisher = PahoPublisher(
            mqtt_cfg.host,
            mqtt_cfg.port,
            mqtt_cfg.username,
            password,
            client_id=mqtt_cfg.client_id,
            qos=mqtt_cfg.qos,
            keepalive=mqtt_cfg.keepalive,
            tls=mqtt_cfg.tls,
            tls_ca=mqtt_cfg.tls_ca,
            tls_cert=mqtt_cfg.tls_cert,
            tls_key=mqtt_cfg.tls_key,
            tls_insecure=mqtt_cfg.tls_insecure,
        )
    svc = CamStateService(service_cfg, mqtt_cfg, fetch=source.fetch, analyze=analyze, publisher=publisher)
    if not once:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: svc.stop())
    svc.start(announce=not once)
    try:
        if once:
            svc.once()
        else:
            logger.info(
                f"polling every {service_cfg.interval_s:g}s, debounce {service_cfg.debounce}, "
                f"unknown after {service_cfg.unknown_after}"
            )
            svc.run()
    finally:
        svc.shutdown(offline=not once)
        source.close()
