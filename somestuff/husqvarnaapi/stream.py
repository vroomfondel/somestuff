"""Typed access to the Automower Connect WebSocket.

Rules of the endpoint (see Husqvarna's WebSocket documentation):

* a connection lives for at most two hours, then the server closes it;
* at most ten connections per user and one new connection per second;
* the stream is read-only, commands have to be sent via REST;
* a mower reports roughly every 15 minutes while it is idle.

:class:`EventStream` reconnects in a plain loop (never recursively from a
callback) and hands typed events to the consumer.
"""

import threading
import time
from collections.abc import Callable

import websocket
from loguru import logger

from somestuff.husqvarnaapi.auth import TokenSource
from somestuff.husqvarnaapi.events import StreamEvent, parse_event

WEBSOCKET_URL: str = "wss://ws.openapi.husqvarna.dev/v1"

type EventHandler = Callable[[StreamEvent], None]
type ConnectHandler = Callable[[], None]
type CloseHandler = Callable[[int | None, str | None], None]
type PongHandler = Callable[[], None]


class EventStream:
    """Receives mower events from the Automower Connect WebSocket.

    Example::

        def on_event(event: StreamEvent) -> None:
            match event:
                case PositionEvent():
                    print(event.id, event.attributes.position)

        EventStream(token_source, on_event=on_event).run_forever()
    """

    def __init__(
        self,
        token_source: TokenSource,
        *,
        on_event: EventHandler,
        on_connecting: ConnectHandler | None = None,
        on_close: CloseHandler | None = None,
        on_pong: PongHandler | None = None,
        url: str = WEBSOCKET_URL,
        ping_interval: int = 60,
        ping_timeout: int = 10,
        min_reconnect_delay: float = 5.0,
        max_reconnect_delay: float = 300.0,
    ) -> None:
        """Creates the stream; nothing is connected before :meth:`run_forever`.

        Args:
            token_source: Provides the access token (scopes ``iam:read amc:api``).
            on_event: Called for every received event.  Exceptions are logged
                and do not terminate the stream.
            on_connecting: Called before every (re)connect, e.g. to refresh a
                snapshot via REST so that no change is missed while offline.
            on_close: Called with close status code and reason after a
                connection ended; both are ``None`` if the connection was lost
                without a close frame.
            on_pong: Called for every keep-alive pong of the server.
            url: The WebSocket endpoint.
            ping_interval: Seconds between keep-alive pings.
            ping_timeout: Seconds to wait for a pong before the connection is
                considered dead.
            min_reconnect_delay: Seconds to wait before reconnecting; doubles
                after every connection that did not last, up to the maximum.
            max_reconnect_delay: Upper bound for the reconnect delay.
        """
        self._tokens: TokenSource = token_source
        self._on_event: EventHandler = on_event
        self._on_connecting: ConnectHandler | None = on_connecting
        self._on_close: CloseHandler | None = on_close
        self._on_pong: PongHandler | None = on_pong
        self._url: str = url
        self._ping_interval: int = ping_interval
        self._ping_timeout: int = ping_timeout
        self._min_delay: float = min_reconnect_delay
        self._max_delay: float = max_reconnect_delay

        self._stop = threading.Event()
        self._app: websocket.WebSocketApp | None = None

    # --- websocket-client callbacks ----------------------------------------------

    def _handle_message(self, app: websocket.WebSocketApp, frame: str | bytes) -> None:
        if not frame:
            return  # the server echoes empty keep-alive messages
        try:
            event: StreamEvent = parse_event(frame)
        except ValueError:
            logger.warning(f"ignoring WebSocket frame that is not JSON: {frame!r}")
            return
        try:
            self._on_event(event)
        except Exception as ex:
            logger.exception(ex)

    def _handle_error(self, app: websocket.WebSocketApp, error: Exception) -> None:
        logger.warning(f"WebSocket error: {type(error).__name__}: {error}")
        if isinstance(error, websocket.WebSocketBadStatusException) and error.status_code in (401, 403):
            # The handshake was rejected: do not retry with the same token.
            self._tokens.invalidate()

    def _handle_close(self, app: websocket.WebSocketApp, status_code: int | None, reason: str | None) -> None:
        logger.debug(f"WebSocket closed: {status_code=} {reason=}")
        if self._on_close is not None:
            try:
                self._on_close(status_code, reason)
            except Exception as ex:
                logger.exception(ex)

    def _handle_pong(self, app: websocket.WebSocketApp, payload: bytes) -> None:
        if self._on_pong is not None:
            try:
                self._on_pong()
            except Exception as ex:
                logger.exception(ex)

    # --- control -----------------------------------------------------------------

    def stop(self) -> None:
        """Ends :meth:`run_forever`; may be called from any thread."""
        self._stop.set()
        app: websocket.WebSocketApp | None = self._app
        if app is not None:
            app.close()

    def run_once(self) -> None:
        """Opens one connection and blocks until it is closed (after two hours at the latest)."""
        if self._on_connecting is not None:
            self._on_connecting()

        app = websocket.WebSocketApp(
            self._url,
            header=[f"Authorization: Bearer {self._tokens.get_access_token()}"],
            on_message=self._handle_message,
            on_error=self._handle_error,
            on_close=self._handle_close,
            on_pong=self._handle_pong,
        )
        self._app = app
        try:
            app.run_forever(ping_interval=self._ping_interval, ping_timeout=self._ping_timeout)
        finally:
            self._app = None

    def run_forever(self) -> None:
        """Keeps a connection open until :meth:`stop` is called or the process is interrupted.

        Reconnects after every close.  Connections that end quickly (or
        preparation steps that fail) back off exponentially so that neither
        the connection limit nor the REST quota is burnt in a failure loop.
        """
        delay: float = self._min_delay
        while not self._stop.is_set():
            started: float = time.monotonic()
            try:
                self.run_once()
            except Exception as ex:
                logger.exception(ex)

            if self._stop.is_set():
                break

            lasted: float = time.monotonic() - started
            delay = self._min_delay if lasted >= 60.0 else min(delay * 2, self._max_delay)
            logger.debug(f"WebSocket connection lasted {lasted:.0f}s, reconnecting in {delay:.0f}s")
            self._stop.wait(delay)
