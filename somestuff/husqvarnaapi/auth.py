"""Husqvarna Authentication API (OAuth2) and access token handling.

Husqvarna allows only three tokens per user and client and asks to reuse a
token until it expires.  :class:`ClientCredentialsTokenSource` therefore caches
the token - in memory by default, or in any :class:`TokenCache` (e.g. Redis)
so that several processes share it.
"""

import threading
import time
from typing import Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from somestuff.husqvarnaapi._http import raise_for_status, wrap_transport_errors
from somestuff.husqvarnaapi.exceptions import UnexpectedResponseError

AUTH_BASE_URL: str = "https://api.authentication.husqvarnagroup.dev/v1"

type GrantType = Literal["client_credentials", "authorization_code", "refresh_token"]


class Token(BaseModel):
    """Response of ``POST /oauth2/token``."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    #: The JWT to send as ``Authorization: Bearer``.
    access_token: str = Field(repr=False)
    #: Lifetime in seconds.
    expires_in: int
    token_type: str = "Bearer"
    #: E.g. ``"iam:read amc:api"``; the WebSocket needs both scopes.
    scope: str | None = None
    provider: str | None = None
    user_id: str | None = None
    #: Only issued by the authorization code flow.
    refresh_token: str | None = Field(default=None, repr=False)


class AuthClient:
    """Client for the Husqvarna Authentication API."""

    def __init__(
        self,
        *,
        base_url: str = AUTH_BASE_URL,
        timeout: float = 30.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        """Creates the client.

        Args:
            base_url: Base URL of the Authentication API.
            timeout: Timeout in seconds for every request.
            http_client: Optional preconfigured client (mainly for tests); it
                is then *not* closed by :meth:`close`.
        """
        self._owns_http: bool = http_client is None
        self._http: httpx.Client = http_client or httpx.Client(timeout=timeout)
        self._base_url: str = base_url.rstrip("/")

    def close(self) -> None:
        """Closes the underlying HTTP client if it was created by this instance."""
        if self._owns_http:
            self._http.close()

    def _token_request(self, form: dict[str, str]) -> Token:
        with wrap_transport_errors():
            response: httpx.Response = self._http.post(f"{self._base_url}/oauth2/token", data=form)
        raise_for_status(response)
        try:
            return Token.model_validate_json(response.content)
        except ValidationError as ex:
            raise UnexpectedResponseError(f"unexpected token response: {ex}", "<redacted>") from ex

    def client_credentials(self, client_id: str, client_secret: str, scope: str | None = None) -> Token:
        """Obtains a token for the owner of the application (no refresh token).

        Args:
            client_id: Application key from the developer portal.
            client_secret: Application secret from the developer portal.
            scope: Optional scopes to request.
        """
        form: dict[str, str] = {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
        if scope is not None:
            form["scope"] = scope
        return self._token_request(form)

    def authorization_code(
        self,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        state: str | None = None,
    ) -> Token:
        """Exchanges an authorization code for a token (includes a refresh token)."""
        form: dict[str, str] = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
        }
        if state is not None:
            form["state"] = state
        return self._token_request(form)

    def refresh(self, client_id: str, refresh_token: str) -> Token:
        """Obtains a new token from a refresh token (valid for one day)."""
        return self._token_request(
            {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh_token}
        )

    def revoke(self, token: str) -> None:
        """Revokes an access token and its refresh tokens."""
        with wrap_transport_errors():
            response: httpx.Response = self._http.post(
                f"{self._base_url}/oauth2/revoke",
                data={"token": token},
                headers={"Authorization": f"Bearer {token}"},
            )
        raise_for_status(response)


class TokenSource(Protocol):
    """Something that hands out a valid access token."""

    def get_access_token(self) -> str:
        """Returns a currently valid access token."""
        ...

    def invalidate(self) -> None:
        """Discards the current token; called when the API rejected it."""
        ...


class TokenCache(Protocol):
    """Storage for one access token, shared between processes if desired."""

    def load(self) -> str | None:
        """Returns the cached token, or ``None`` if there is none or it expired."""
        ...

    def store(self, access_token: str, ttl_seconds: int) -> None:
        """Stores a token that must not be returned after ``ttl_seconds``."""
        ...

    def clear(self) -> None:
        """Removes the cached token."""
        ...


class InMemoryTokenCache:
    """A :class:`TokenCache` that lives in this process."""

    def __init__(self) -> None:
        self._access_token: str | None = None
        self._expires_at: float = 0.0

    def load(self) -> str | None:
        if self._access_token is not None and time.monotonic() < self._expires_at:
            return self._access_token
        return None

    def store(self, access_token: str, ttl_seconds: int) -> None:
        self._access_token = access_token
        self._expires_at = time.monotonic() + ttl_seconds

    def clear(self) -> None:
        self._access_token = None
        self._expires_at = 0.0


class ClientCredentialsTokenSource:
    """A :class:`TokenSource` using the client credentials grant with caching."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        *,
        auth_client: AuthClient | None = None,
        cache: TokenCache | None = None,
        leeway_seconds: int = 60,
    ) -> None:
        """Creates the token source.

        Args:
            client_id: Application key from the developer portal.
            client_secret: Application secret from the developer portal.
            auth_client: Optional preconfigured :class:`AuthClient`.
            cache: Where to keep the token; in memory by default.
            leeway_seconds: The token is renewed this long before it expires.
        """
        self._client_id: str = client_id
        self._client_secret: str = client_secret
        self._auth: AuthClient = auth_client or AuthClient()
        self._cache: TokenCache = cache if cache is not None else InMemoryTokenCache()
        self._leeway: int = leeway_seconds
        self._lock = threading.Lock()

    def get_access_token(self) -> str:
        with self._lock:
            cached: str | None = self._cache.load()
            if cached:
                return cached
            token: Token = self._auth.client_credentials(self._client_id, self._client_secret)
            ttl: int = token.expires_in - self._leeway
            if ttl > 0:
                self._cache.store(token.access_token, ttl)
            return token.access_token

    def invalidate(self) -> None:
        with self._lock:
            self._cache.clear()
