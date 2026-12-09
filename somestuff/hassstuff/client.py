"""Thin typed clients for the Home Assistant REST and WebSocket APIs.

REST covers states, services, history, logbook, templates and the automation/script config store.
The WebSocket API is needed for everything REST does not expose: entity/device/area registry,
helpers (``input_*``, ``counter``, ``timer``, ``schedule``), Lovelace dashboards and traces.
"""

import json
import logging
import os
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from types import TracebackType
from typing import Final
from typing import Self
from typing import cast
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

import httpx
from websockets.exceptions import WebSocketException
from websockets.sync.client import ClientConnection
from websockets.sync.client import connect

from somestuff.hassstuff.models import AreaRegistryEntry as AreaRegistryEntry
from somestuff.hassstuff.models import Context as Context
from somestuff.hassstuff.models import DeviceRegistryEntry as DeviceRegistryEntry
from somestuff.hassstuff.models import EntityRegistryEntry as EntityRegistryEntry
from somestuff.hassstuff.models import FloorRegistryEntry as FloorRegistryEntry
from somestuff.hassstuff.models import JsonObject as JsonObject
from somestuff.hassstuff.models import JsonValue as JsonValue
from somestuff.hassstuff.models import LabelRegistryEntry as LabelRegistryEntry
from somestuff.hassstuff.models import State as State
from somestuff.hassstuff.models import StateChangedData as StateChangedData
from somestuff.hassstuff.models import StateChangedEvent as StateChangedEvent
from somestuff.hassstuff.models import StatisticMeta as StatisticMeta

logger = logging.getLogger(__name__)

FALLBACK_URL: Final = "http://homeassistant.local:8123"
TOKEN_FILE_NAME: Final = "homeassistant_token.local.txt"
URL_FILE_NAME: Final = "homeassistant_url.local.txt"


def find_local_file(name: str) -> Path:
    """Locate a local file in the current directory or one of its parents, each also under ``secrets.local/``.

    Args:
        name: File name, e.g. ``homeassistant_token.local.txt``.

    Returns:
        The first existing candidate, otherwise the path in the current directory (for the error message).
    """
    cwd = Path.cwd()
    candidates = [path for base in (cwd, *cwd.parents) for path in (base / name, base / "secrets.local" / name)]
    return next((path for path in candidates if path.is_file()), candidates[0])


def default_url() -> str:
    """Resolve the Home Assistant base URL from ``HASS_URL``, then ``homeassistant_url.local.txt``.

    Returns:
        The configured URL, otherwise :data:`FALLBACK_URL`.
    """
    if url := os.environ.get("HASS_URL", "").strip():
        return url
    url_file = find_local_file(URL_FILE_NAME)
    if url_file.is_file() and (url := url_file.read_text(encoding="utf-8").strip()):
        return url
    return FALLBACK_URL


def default_token_file() -> Path:
    """Locate ``homeassistant_token.local.txt`` like :func:`find_local_file`.

    Returns:
        The token file path (may not exist).
    """
    return find_local_file(TOKEN_FILE_NAME)


class HassError(RuntimeError):
    """Raised when Home Assistant rejects a request or answers unexpectedly.

    Attributes:
        status_code: HTTP status of a rejected REST request, otherwise ``None``.
    """

    def __init__(self, message: str, status_code: int | None = None) -> None:
        """Store the message and the optional HTTP status.

        Args:
            message: Error text.
            status_code: HTTP status of a rejected REST request.
        """
        super().__init__(message)
        self.status_code = status_code


class HassConnectionError(HassError):
    """Raised when the WebSocket connection is missing, lost or closed while a request was pending."""


class HassTimeoutError(HassError, TimeoutError):
    """Raised when a WebSocket request or the connection handshake does not finish in time.

    Also a :class:`TimeoutError`, so callers that caught the bare timeout keep working.
    """


def _expect_list(value: JsonValue, what: str) -> list[JsonObject]:
    """Check that a decoded answer is a list of objects.

    Args:
        value: Decoded answer.
        what: Command or path for the error message.

    Returns:
        The answer as a list of objects.

    Raises:
        HassError: If the answer is not a list or an element is not an object.
    """
    if not isinstance(value, list):
        raise HassError(f"{what}: expected list, got {type(value).__name__}")
    items: list[JsonObject] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise HassError(f"{what}: expected object at index {index}, got {type(item).__name__}")
        items.append(item)
    return items


def _expect_object(value: JsonValue, what: str) -> JsonObject:
    """Check that a decoded answer is an object.

    Args:
        value: Decoded answer.
        what: Command or path for the error message.

    Returns:
        The answer as an object.

    Raises:
        HassError: If the answer is not an object.
    """
    if not isinstance(value, dict):
        raise HassError(f"{what}: expected object, got {type(value).__name__}")
    return value


@dataclass(frozen=True, slots=True)
class HassConfig:
    """Connection settings for one Home Assistant instance.

    Attributes:
        url: Base URL without trailing ``/api``, e.g. ``https://ha.example.org``.
        token: Long-lived access token.
        verify_tls: Whether to verify the server certificate.
        timeout: Per-request timeout in seconds (REST) resp. overall deadline per WebSocket request and for the
            connect handshake.
    """

    url: str
    token: str = field(repr=False)
    verify_tls: bool = True
    timeout: float = 30.0

    @property
    def ws_url(self) -> str:
        """WebSocket endpoint derived from :attr:`url`.

        Returns:
            The ``ws://``/``wss://`` URL of ``/api/websocket``.
        """
        parts = urlsplit(self.url.rstrip("/"))
        scheme = "wss" if parts.scheme == "https" else "ws"
        return urlunsplit((scheme, parts.netloc, parts.path + "/api/websocket", "", ""))


def load_token(token: str | None, token_file: Path | None) -> str:
    """Resolve the access token from an explicit value or a file.

    Args:
        token: Token given directly; wins over ``token_file``.
        token_file: File holding the token on its first line.

    Returns:
        The stripped token.

    Raises:
        HassError: If neither source yields a token.
    """
    if token:
        return token.strip()
    if token_file and token_file.is_file():
        value = token_file.read_text(encoding="utf-8").strip()
        if value:
            return value
    raise HassError(f"no token: pass --token, set HASS_TOKEN or provide {token_file}")


class HassRest:
    """Synchronous client for ``/api/*`` REST endpoints."""

    def __init__(self, config: HassConfig, transport: httpx.BaseTransport | None = None) -> None:
        """Create the HTTP client.

        Args:
            config: Connection settings.
            transport: Custom httpx transport, e.g. ``httpx.MockTransport`` in tests.
        """
        self._client = httpx.Client(
            base_url=config.url.rstrip("/") + "/api",
            headers={"Authorization": f"Bearer {config.token}"},
            verify=config.verify_tls,
            timeout=config.timeout,
            transport=transport,
        )

    def __enter__(self) -> Self:
        """Enter the context.

        Returns:
            This client.
        """
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        """Close the HTTP client.

        Args:
            exc_type: Exception type, if any.
            exc: Exception instance, if any.
            tb: Traceback, if any.
        """
        self._client.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: JsonValue = None,
    ) -> JsonValue:
        """Send one request and decode the JSON (or text) answer.

        Args:
            method: HTTP method.
            path: Path below ``/api``, starting with ``/``.
            params: Query parameters.
            body: JSON body; omitted when ``None``.

        Returns:
            Decoded JSON, or the raw text for non-JSON answers (``/api/template``).

        Raises:
            HassError: On any status >= 400, carrying ``status_code``.
        """
        resp = self._client.request(method, path, params=params, json=body)
        if resp.status_code >= 400:
            raise HassError(f"{method} {path} -> HTTP {resp.status_code}: {resp.text[:500]}", resp.status_code)
        if not resp.content:
            return None
        if resp.headers.get("content-type", "").startswith("application/json"):
            result: JsonValue = resp.json()
            return result
        return resp.text

    def get(self, path: str, params: dict[str, str] | None = None) -> JsonValue:
        """GET shortcut.

        Args:
            path: Path below ``/api``.
            params: Query parameters.

        Returns:
            Decoded answer.
        """
        return self.request("GET", path, params=params)

    def get_list(self, path: str, params: dict[str, str] | None = None) -> list[JsonObject]:
        """GET an endpoint that answers with a list of objects.

        Args:
            path: Path below ``/api``.
            params: Query parameters.

        Returns:
            Decoded answer.

        Raises:
            HassError: If the answer is not a list of objects.
        """
        return _expect_list(self.get(path, params), path)

    def get_object(self, path: str, params: dict[str, str] | None = None) -> JsonObject:
        """GET an endpoint that answers with an object.

        Args:
            path: Path below ``/api``.
            params: Query parameters.

        Returns:
            Decoded answer.

        Raises:
            HassError: If the answer is not an object.
        """
        return _expect_object(self.get(path, params), path)

    def states(self) -> list[State]:
        """Fetch all entity states.

        Returns:
            One state per entity.

        Raises:
            HassError: If the answer is not a list of objects.
        """
        return cast(list[State], self.get_list("/states"))

    def state(self, entity_id: str) -> State:
        """Fetch the state of one entity.

        Args:
            entity_id: Entity id, e.g. ``sensor.outdoor_temperature``.

        Returns:
            The entity state.

        Raises:
            HassError: If the answer is not an object.
        """
        return cast(State, self.get_object(f"/states/{entity_id}"))

    def post(self, path: str, body: JsonValue = None, params: dict[str, str] | None = None) -> JsonValue:
        """POST shortcut.

        Args:
            path: Path below ``/api``.
            body: JSON body.
            params: Query parameters.

        Returns:
            Decoded answer.
        """
        return self.request("POST", path, params=params, body=body)

    def post_object(self, path: str, body: JsonValue = None, params: dict[str, str] | None = None) -> JsonObject:
        """POST to an endpoint that answers with an object.

        Args:
            path: Path below ``/api``.
            body: JSON body.
            params: Query parameters.

        Returns:
            Decoded answer.

        Raises:
            HassError: If the answer is not an object.
        """
        return _expect_object(self.post(path, body, params), path)

    def delete(self, path: str) -> JsonValue:
        """DELETE shortcut.

        Args:
            path: Path below ``/api``.

        Returns:
            Decoded answer.
        """
        return self.request("DELETE", path)


def _redact(text: str, token: str) -> str:
    """Remove the access token from a text destined for an exception or log message.

    Args:
        text: Original text.
        token: Access token to hide.

    Returns:
        ``text`` with every occurrence of the token replaced by ``***``.
    """
    return text.replace(token, "***") if token else text


class _Pending:
    """One request waiting for its ``result`` frame."""

    __slots__ = ("done", "frame", "error")

    def __init__(self) -> None:
        """Create an unresolved waiter."""
        self.done = threading.Event()
        self.frame: JsonObject | None = None
        self.error: HassError | None = None


class _Session:
    """State of exactly one physical connection; a reconnect creates a new one."""

    def __init__(self, conn: ClientConnection) -> None:
        """Wrap a freshly authenticated connection.

        Args:
            conn: Authenticated connection.
        """
        self.conn = conn
        self.send_lock = threading.Lock()
        self.pending: dict[int, _Pending] = {}
        self.subscriptions: dict[int, Callable[[JsonObject], None]] = {}
        self.ended = False
        self.thread: threading.Thread | None = None


class HassWebSocket:
    """Thread-safe synchronous client for the ``/api/websocket`` command protocol.

    After :meth:`connect` (or ``with``) one daemon *reader thread* owns ``recv()`` and routes frames: ``result``
    frames wake the :meth:`call` waiting for that message id, ``event`` frames go to the callback registered by
    :meth:`subscribe_events` / :meth:`subscribe_trigger` for that subscription id. Frames for unknown ids are dropped.

    Threading rules:

    * :meth:`call` and all wrappers may be used from any number of threads concurrently.
    * Event callbacks and the ``on_disconnect`` hook run **on the reader thread**. They must be quick, because
      a slow callback delays every other frame, and must not call :meth:`call` (or a wrapper, subscribe or
      unsubscribe): that would deadlock the reader, so it raises :class:`HassError` instead. Hand work to another
      thread or queue.
    * Exceptions raised by callbacks and by the hook are logged with ``logging.getLogger(__name__)``
      (``somestuff.hassstuff.client``, level ERROR, with traceback) and otherwise ignored.

    The library never reconnects by itself. After :meth:`close` or a lost connection :meth:`connect` may be called
    again on the same instance; it opens a fresh socket, authenticates anew and starts with **no subscriptions**:
    the caller must re-subscribe and re-read whatever state it needs. Message ids keep counting across connects.

    Attributes:
        ha_version: Home Assistant version from the hello frame of the current/last connection, ``None`` if unknown.
    """

    def __init__(
        self,
        config: HassConfig,
        on_disconnect: Callable[[BaseException | None], None] | None = None,
    ) -> None:
        """Store settings; the connection opens in :meth:`connect` / :meth:`__enter__`.

        Args:
            config: Connection settings.
            on_disconnect: Called once, on the reader thread, when a connection ends *unexpectedly* (peer closed,
                socket error). Not called after :meth:`close`, nor for a failed :meth:`connect`. Receives the
                exception that ended the connection. At that time :attr:`is_connected` is already ``False`` and
                all pending calls have been failed with :class:`HassConnectionError`.
        """
        self._config = config
        self._on_disconnect = on_disconnect
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._local = threading.local()
        self._session: _Session | None = None
        self._next_id = 0
        self.ha_version: str | None = None

    # ---- lifecycle -------------------------------------------------------------------------------------------

    @property
    def is_connected(self) -> bool:
        """Whether an authenticated connection is currently usable.

        Returns:
            ``False`` before :meth:`connect`, after :meth:`close` and as soon as a loss was detected.
        """
        with self._lock:
            return self._session is not None and not self._session.ended

    def __enter__(self) -> Self:
        """Connect and authenticate.

        Returns:
            This client.

        Raises:
            HassError: If connecting or authenticating fails.
        """
        self.connect()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        """Close the connection.

        Args:
            exc_type: Exception type, if any.
            exc: Exception instance, if any.
            tb: Traceback, if any.
        """
        self.close()

    def connect(self) -> None:
        """Open the socket, run the auth handshake and start the reader thread.

        May be called again after :meth:`close` or after a lost connection; old subscriptions do not survive.

        Raises:
            HassConnectionError: If already connected, or the socket cannot be opened / breaks during the handshake.
            HassTimeoutError: If the handshake does not finish within ``config.timeout``.
            HassError: If the hello frame is unexpected or authentication is rejected.
        """
        with self._lifecycle_lock:
            if self.is_connected:
                raise HassConnectionError("websocket already connected")
            token = self._config.token
            ssl_ctx: ssl.SSLContext | None = None
            if self._config.ws_url.startswith("wss://"):
                ssl_ctx = ssl.create_default_context()
                if not self._config.verify_tls:
                    ssl_ctx.check_hostname = False
                    ssl_ctx.verify_mode = ssl.CERT_NONE
            conn: ClientConnection | None = None
            try:
                conn = connect(self._config.ws_url, ssl=ssl_ctx, max_size=None, open_timeout=self._config.timeout)
                ha_version = self._handshake(conn)
            except HassError:
                self._discard(conn)
                raise
            except TimeoutError as exc:
                self._discard(conn)
                raise HassTimeoutError(f"websocket connect timed out: {_redact(str(exc), token)}") from exc
            except (OSError, WebSocketException) as exc:
                self._discard(conn)
                detail = _redact(f"{type(exc).__name__}: {exc}", token)
                raise HassConnectionError(f"websocket connect failed: {detail}") from exc
            except BaseException:
                self._discard(conn)
                raise
            session = _Session(conn)
            session.thread = threading.Thread(
                target=self._read_loop, args=(session,), name="hassstuff-reader", daemon=True
            )
            self.ha_version = ha_version
            with self._lock:
                self._session = session
            session.thread.start()

    def _handshake(self, conn: ClientConnection) -> str | None:
        """Check the hello frame and authenticate.

        Args:
            conn: Freshly opened connection.

        Returns:
            The Home Assistant version from the hello frame, ``None`` if absent.

        Raises:
            HassError: If the hello frame is unexpected or authentication is rejected.
        """
        token = self._config.token
        hello = self._decode(conn.recv(timeout=self._config.timeout))
        if hello.get("type") != "auth_required":
            raise HassError(f"unexpected websocket hello: type={_redact(str(hello.get('type')), token)}")
        version = hello.get("ha_version")
        conn.send(json.dumps({"type": "auth", "access_token": token}))
        answer = self._decode(conn.recv(timeout=self._config.timeout))
        if answer.get("type") != "auth_ok":
            reason = answer.get("message", answer.get("type"))
            raise HassError(f"websocket auth failed: {_redact(str(reason), token)}")
        return version if isinstance(version, str) else None

    @staticmethod
    def _discard(conn: ClientConnection | None) -> None:
        """Close a connection that never became a session, ignoring errors.

        Args:
            conn: Connection or ``None``.
        """
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logger.debug("closing a failed websocket connection raised", exc_info=True)

    def close(self) -> None:
        """Close the connection deliberately.

        Pending calls fail with :class:`HassConnectionError`, subscriptions are dropped and ``on_disconnect`` is
        *not* called. Idempotent. When called from an event callback the reader thread is not joined.
        """
        with self._lock:
            session = self._session
        if session is None:
            return
        self._end(session, None, deliberate=True)
        thread = session.thread
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=self._config.timeout)

    def _end(self, session: _Session, cause: BaseException | None, *, deliberate: bool) -> None:
        """End a session exactly once: mark it dead, fail waiters, close the socket, maybe call the hook.

        Args:
            session: Session to end.
            cause: Exception that ended the connection, ``None`` for a deliberate close.
            deliberate: ``True`` for :meth:`close`; suppresses the ``on_disconnect`` hook.
        """
        with self._lock:
            if session.ended:
                return
            session.ended = True
            if self._session is session:
                self._session = None
            waiting = list(session.pending.values())
            session.pending.clear()
            session.subscriptions.clear()
        if deliberate:
            reason = "websocket closed"
        else:
            reason = _redact(f"websocket connection lost: {type(cause).__name__}: {cause}", self._config.token)
        error = HassConnectionError(reason)
        for pending in waiting:
            pending.error = error
            pending.done.set()
        self._discard(session.conn)
        if not deliberate and self._on_disconnect is not None:
            try:
                self._on_disconnect(cause)
            except Exception:
                logger.exception("on_disconnect hook raised")

    # ---- reader thread ---------------------------------------------------------------------------------------

    @staticmethod
    def _decode(raw: str | bytes) -> JsonObject:
        """Decode one frame.

        Args:
            raw: Text or binary frame.

        Returns:
            The decoded object.

        Raises:
            HassError: If the frame is not valid JSON or not an object.
        """
        try:
            frame = json.loads(raw)
        except ValueError as exc:
            raise HassError("unexpected websocket frame: not JSON") from exc
        if not isinstance(frame, dict):
            raise HassError(f"unexpected websocket frame: {type(frame).__name__}")
        return frame

    def _read_loop(self, session: _Session) -> None:
        """Reader thread body: route frames until the connection ends.

        Args:
            session: Session whose socket this thread owns.
        """
        self._local.in_reader = True
        cause: BaseException | None = None
        try:
            while True:
                raw = session.conn.recv()
                try:
                    frame = self._decode(raw)
                except HassError:
                    logger.warning("dropping undecodable websocket frame")
                    continue
                self._route(session, frame)
        except Exception as exc:
            cause = exc
        self._end(session, cause, deliberate=False)

    def _route(self, session: _Session, frame: JsonObject) -> None:
        """Deliver one frame to its waiter or subscription.

        Args:
            session: Session the frame belongs to.
            frame: Decoded frame.
        """
        frame_id = frame.get("id")
        if not isinstance(frame_id, int):
            return
        kind = frame.get("type")
        if kind == "result":
            with self._lock:
                pending = session.pending.pop(frame_id, None)
            if pending is not None:
                pending.frame = frame
                pending.done.set()
        elif kind == "event":
            with self._lock:
                callback = session.subscriptions.get(frame_id)
            event = frame.get("event")
            if callback is None or not isinstance(event, dict):
                return
            try:
                callback(event)
            except Exception:
                logger.exception("event callback of subscription %d raised", frame_id)

    # ---- requests --------------------------------------------------------------------------------------------

    def request(
        self,
        msg_type: str,
        payload: JsonObject | None = None,
        *,
        timeout: float | None = None,
    ) -> JsonValue:
        """Run one command and wait for its ``result`` frame; thread-safe.

        Args:
            msg_type: Command type, e.g. ``config/entity_registry/list``.
            payload: Additional command fields; must not contain ``id`` or ``type``.
            timeout: Overall deadline in seconds for sending and waiting; ``config.timeout`` if ``None``.

        Returns:
            The ``result`` member of the answer.

        Raises:
            HassError: If Home Assistant reports ``success: false``, the payload contains ``id``/``type``, or this is
                called on the reader thread (from an event callback or the disconnect hook).
            HassConnectionError: If not connected, or the connection is lost before the answer arrived.
            HassTimeoutError: If no answer arrives within the deadline. A late answer is dropped.
        """
        return self._request(msg_type, payload, timeout, None)[1]

    def _request(
        self,
        msg_type: str,
        payload: JsonObject | None,
        timeout: float | None,
        subscriber: Callable[[JsonObject], None] | None,
    ) -> tuple[int, JsonValue]:
        """Implement :meth:`request`, optionally registering an event subscriber under the new message id.

        Args:
            msg_type: Command type.
            payload: Additional command fields.
            timeout: Overall deadline in seconds, ``None`` for ``config.timeout``.
            subscriber: Event callback to register under the message id before the frame is sent.

        Returns:
            The message id and the ``result`` member of the answer.
        """
        if getattr(self._local, "in_reader", False):
            raise HassError(
                f"{msg_type}: cannot be called from the reader thread (event callback / on_disconnect hook); "
                "hand the work to another thread"
            )
        fields = payload or {}
        clash = sorted({"id", "type"} & fields.keys())
        if clash:
            raise HassError(f"{msg_type}: payload must not contain {', '.join(clash)}")
        deadline = time.monotonic() + (self._config.timeout if timeout is None else timeout)
        pending = _Pending()
        with self._lock:
            session = self._session
            if session is None or session.ended:
                raise HassConnectionError("websocket not connected")
            self._next_id += 1
            msg_id = self._next_id
            session.pending[msg_id] = pending
            if subscriber is not None:
                session.subscriptions[msg_id] = subscriber
        try:
            data = json.dumps({**fields, "id": msg_id, "type": msg_type})
            with session.send_lock:
                session.conn.send(data)
        except BaseException as exc:
            self._forget(session, msg_id, drop_subscription=True)
            if isinstance(exc, (OSError, WebSocketException)):
                # A broken socket: make the reader notice so that the hook fires.
                self._discard(session.conn)
                detail = _redact(f"{type(exc).__name__}: {exc}", self._config.token)
                raise HassConnectionError(f"{msg_type}: send failed: {detail}") from exc
            raise
        if not pending.done.wait(max(0.0, deadline - time.monotonic())):
            self._forget(session, msg_id, drop_subscription=True)
            if not pending.done.is_set():
                raise HassTimeoutError(f"{msg_type}: no answer within the deadline")
        if pending.error is not None:
            raise pending.error
        frame = pending.frame
        if frame is None:
            raise HassConnectionError(f"{msg_type}: no answer")
        if not frame.get("success"):
            if subscriber is not None:
                self._forget(session, msg_id, drop_subscription=True)
            error = frame.get("error")
            raise HassError(f"{msg_type}: {json.dumps(error, ensure_ascii=False)}")
        return msg_id, frame.get("result")

    def _forget(self, session: _Session, msg_id: int, *, drop_subscription: bool) -> None:
        """Remove the bookkeeping of one request.

        Args:
            session: Session the request ran on.
            msg_id: Message id.
            drop_subscription: Also remove an event subscription registered under the id.
        """
        with self._lock:
            session.pending.pop(msg_id, None)
            if drop_subscription:
                session.subscriptions.pop(msg_id, None)

    def call(self, msg_type: str, **payload: JsonValue) -> JsonValue:
        """Run one command and wait for its ``result`` frame; see :meth:`request` for threading and timeouts.

        Args:
            msg_type: Command type, e.g. ``config/entity_registry/list``.
            **payload: Additional command fields; ``id`` and ``type`` are reserved.

        Returns:
            The ``result`` member of the answer.

        Raises:
            HassError: If Home Assistant reports ``success: false`` or the payload uses a reserved key.
            HassConnectionError: If not connected or the connection is lost meanwhile.
            HassTimeoutError: If no answer arrives within ``config.timeout``.
        """
        return self.request(msg_type, payload)

    def call_list(self, msg_type: str, **payload: JsonValue) -> list[JsonObject]:
        """Run a command whose result is a list of objects.

        Args:
            msg_type: Command type.
            **payload: Additional command fields.

        Returns:
            The ``result`` member.

        Raises:
            HassError: If the command fails or the result is not a list of objects.
        """
        return _expect_list(self.call(msg_type, **payload), msg_type)

    def call_object(self, msg_type: str, **payload: JsonValue) -> JsonObject:
        """Run a command whose result is an object.

        Args:
            msg_type: Command type.
            **payload: Additional command fields.

        Returns:
            The ``result`` member.

        Raises:
            HassError: If the command fails or the result is not an object.
        """
        return _expect_object(self.call(msg_type, **payload), msg_type)

    # ---- subscriptions ---------------------------------------------------------------------------------------

    def subscribe_events(self, callback: Callable[[JsonObject], None], event_type: str | None = None) -> int:
        """Subscribe to bus events, e.g. ``state_changed``.

        The callback receives the ``event`` object of every matching event frame (``event_type``, ``data``,
        ``origin``, ``time_fired``, ``context``; see :class:`StateChangedEvent`) and runs on the reader thread, see
        the class docstring. The subscription ends with :meth:`unsubscribe`, :meth:`close` or a lost connection.

        Args:
            callback: Receiver of the event objects.
            event_type: Event type to listen for; all events if ``None``.

        Returns:
            The subscription id for :meth:`unsubscribe`.

        Raises:
            HassError: As :meth:`call`.
        """
        payload: JsonObject = {} if event_type is None else {"event_type": event_type}
        return self._subscribe("subscribe_events", payload, callback)

    def subscribe_trigger(self, callback: Callable[[JsonObject], None], trigger: JsonObject | list[JsonObject]) -> int:
        """Subscribe to an automation trigger definition.

        Args:
            callback: Receiver of the event objects (``variables`` and ``context``); runs on the reader thread.
            trigger: One trigger or a list of triggers, in the automation trigger syntax.

        Returns:
            The subscription id for :meth:`unsubscribe`.

        Raises:
            HassError: As :meth:`call`.
        """
        return self._subscribe("subscribe_trigger", {"trigger": cast(JsonValue, trigger)}, callback)

    def _subscribe(self, msg_type: str, payload: JsonObject, callback: Callable[[JsonObject], None]) -> int:
        """Send a subscribing command, registering the callback before the frame goes out.

        Args:
            msg_type: Subscribing command type.
            payload: Command fields.
            callback: Event receiver.

        Returns:
            The subscription id (the message id of the command).
        """
        subscription_id, _ = self._request(msg_type, payload, None, callback)
        return subscription_id

    def unsubscribe(self, subscription_id: int) -> None:
        """Cancel a subscription.

        An id that is not (or no longer) known, e.g. because the connection was lost and re-established, is
        ignored without contacting Home Assistant.

        Args:
            subscription_id: Id returned by a ``subscribe_*`` method.

        Raises:
            HassError: As :meth:`call`, if the cancel command itself fails.
        """
        with self._lock:
            session = self._session
            known = session is not None and session.subscriptions.pop(subscription_id, None) is not None
        if known:
            self.call("unsubscribe_events", subscription=subscription_id)

    # ---- typed wrappers --------------------------------------------------------------------------------------

    def get_states(self) -> list[State]:
        """Fetch all entity states.

        Returns:
            One state per entity.

        Raises:
            HassError: If the command fails or the result is not a list of objects.
        """
        return cast(list[State], self.call_list("get_states"))

    def get_config(self) -> JsonObject:
        """Fetch the Home Assistant core configuration.

        Returns:
            The configuration object.

        Raises:
            HassError: If the command fails or the result is not an object.
        """
        return self.call_object("get_config")

    def get_services(self) -> JsonObject:
        """Fetch the service descriptions, keyed by domain and service.

        Returns:
            Mapping ``domain -> service -> description``.

        Raises:
            HassError: If the command fails or the result is not an object.
        """
        return self.call_object("get_services")

    def call_service(
        self,
        domain: str,
        service: str,
        *,
        target: JsonObject | None = None,
        service_data: JsonObject | None = None,
        return_response: bool = False,
    ) -> JsonValue:
        """Call a Home Assistant service.

        Args:
            domain: Service domain, e.g. ``light``.
            service: Service name, e.g. ``turn_on``.
            target: ``entity_id`` / ``device_id`` / ``area_id`` / ``label_id`` / ``floor_id`` selection.
            service_data: Service fields.
            return_response: Ask Home Assistant to return the service response (only for services that support it).

        Returns:
            The ``result`` member: an object with ``context`` and, if requested, ``response``.

        Raises:
            HassError: As :meth:`call`.
        """
        payload: JsonObject = {"domain": domain, "service": service}
        if target is not None:
            payload["target"] = target
        if service_data is not None:
            payload["service_data"] = service_data
        if return_response:
            payload["return_response"] = True
        return self.request("call_service", payload)

    def entity_registry(self) -> list[EntityRegistryEntry]:
        """Fetch the entity registry.

        Returns:
            All registry entries.

        Raises:
            HassError: If the command fails or the result is not a list of objects.
        """
        return cast(list[EntityRegistryEntry], self.call_list("config/entity_registry/list"))

    def device_registry(self) -> list[DeviceRegistryEntry]:
        """Fetch the device registry.

        Returns:
            All registry entries.

        Raises:
            HassError: If the command fails or the result is not a list of objects.
        """
        return cast(list[DeviceRegistryEntry], self.call_list("config/device_registry/list"))

    def area_registry(self) -> list[AreaRegistryEntry]:
        """Fetch the area registry.

        Returns:
            All registry entries.

        Raises:
            HassError: If the command fails or the result is not a list of objects.
        """
        return cast(list[AreaRegistryEntry], self.call_list("config/area_registry/list"))

    def label_registry(self) -> list[LabelRegistryEntry]:
        """Fetch the label registry.

        Returns:
            All registry entries.

        Raises:
            HassError: If the command fails or the result is not a list of objects.
        """
        return cast(list[LabelRegistryEntry], self.call_list("config/label_registry/list"))

    def floor_registry(self) -> list[FloorRegistryEntry]:
        """Fetch the floor registry.

        Returns:
            All registry entries.

        Raises:
            HassError: If the command fails or the result is not a list of objects.
        """
        return cast(list[FloorRegistryEntry], self.call_list("config/floor_registry/list"))

    def statistic_ids(self, statistic_type: str | None = None) -> list[StatisticMeta]:
        """Fetch the statistics known to the recorder.

        Args:
            statistic_type: Restrict to ``mean`` or ``sum`` statistics; omitted when ``None``.

        Returns:
            One metadata entry per statistic.

        Raises:
            HassError: If the command fails or the result is not a list of objects.
        """
        payload: JsonObject = {} if statistic_type is None else {"statistic_type": statistic_type}
        return cast(list[StatisticMeta], self.call_list("recorder/list_statistic_ids", **payload))
