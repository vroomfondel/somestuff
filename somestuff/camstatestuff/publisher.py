"""MQTT publisher on paho (mqttstuff offers no last will, which the availability topic needs)."""

import ssl
import threading
from collections.abc import Callable
from typing import Protocol

import paho.mqtt.client as mqtt
from loguru import logger


class Publisher(Protocol):
    def start(self, will_topic: str, will_payload: str) -> None: ...
    def publish(self, topic: str, payload: str, retain: bool = True) -> None: ...
    def subscribe(self, topic: str, callback: Callable[[str], None]) -> None: ...
    def set_on_connect(self, callback: Callable[[], None]) -> None: ...
    def stop(self) -> None: ...


class PahoPublisher:
    def __init__(
        self,
        host: str,
        port: int = 1883,
        username: str | None = None,
        password: str | None = None,
        *,
        client_id: str = "",
        qos: int = 1,
        keepalive: int = 60,
        tls: bool = False,
        tls_ca: str | None = None,
        tls_cert: str | None = None,
        tls_key: str | None = None,
        tls_insecure: bool = False,
    ) -> None:
        self._host = host
        self._port = port
        self._qos = qos
        self._keepalive = keepalive
        self._on_connect: Callable[[], None] | None = None
        self._subs: dict[str, Callable[[str], None]] = {}
        self._connected = threading.Event()
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        if username:
            self._client.username_pw_set(username, password)
        if tls:
            self._client.tls_set(ca_certs=tls_ca, certfile=tls_cert, keyfile=tls_key, cert_reqs=ssl.CERT_REQUIRED)
            if tls_insecure:
                self._client.tls_insecure_set(True)
                logger.warning("MQTT TLS hostname verification disabled")
        self._client.on_connect = self._handle_connect
        self._client.on_disconnect = self._handle_disconnect
        self._client.on_message = self._handle_message
        self._client.reconnect_delay_set(min_delay=1, max_delay=30)

    def set_on_connect(self, callback: Callable[[], None]) -> None:
        self._on_connect = callback

    def start(self, will_topic: str, will_payload: str) -> None:
        self._client.will_set(will_topic, will_payload, qos=self._qos, retain=True)
        logger.info(f"MQTT connecting to {self._host}:{self._port}")
        self._client.connect_async(self._host, self._port, keepalive=self._keepalive)
        self._client.loop_start()
        if not self._connected.wait(timeout=10):
            logger.warning("MQTT broker not reachable yet, paho keeps retrying in the background")

    def publish(self, topic: str, payload: str, retain: bool = True) -> None:
        info = self._client.publish(topic, payload, qos=self._qos, retain=retain)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            logger.warning(f"MQTT publish to {topic} not queued (rc={info.rc})")

    def subscribe(self, topic: str, callback: Callable[[str], None]) -> None:
        self._subs[topic] = callback
        if self._connected.is_set():
            self._client.subscribe(topic, qos=self._qos)

    def stop(self) -> None:
        try:
            self._client.disconnect()
            self._client.loop_stop()
        except Exception:
            logger.exception("MQTT disconnect failed")

    def _handle_connect(
        self, client: mqtt.Client, userdata: object, flags: object, reason_code: object, props: object
    ) -> None:
        if getattr(reason_code, "is_failure", False):
            logger.warning(f"MQTT connect refused: {reason_code}")
            return
        logger.info("MQTT connected")
        self._connected.set()
        for topic in self._subs:
            client.subscribe(topic, qos=self._qos)
        if self._on_connect is not None:
            try:
                self._on_connect()
            except Exception:
                logger.exception("MQTT on_connect handler failed")

    def _handle_disconnect(
        self, client: mqtt.Client, userdata: object, flags: object, reason_code: object, props: object
    ) -> None:
        self._connected.clear()
        logger.warning(f"MQTT disconnected: {reason_code}")

    def _handle_message(self, client: mqtt.Client, userdata: object, msg: mqtt.MQTTMessage) -> None:
        callback = self._subs.get(msg.topic)
        if callback is not None:
            try:
                callback(msg.payload.decode("utf-8", errors="replace"))
            except Exception:
                logger.exception(f"MQTT handler for {msg.topic} failed")
