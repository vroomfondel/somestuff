"""Exceptions raised by the Husqvarna API client."""

from somestuff.husqvarnaapi.jsonapi import ApiErrorDetail


class HusqvarnaError(Exception):
    """Base class of all errors raised by this package."""


class TransportError(HusqvarnaError):
    """The request did not produce an HTTP response (DNS, TLS, timeout, ...)."""


class UnexpectedResponseError(HusqvarnaError):
    """The API answered successfully but the body does not match the models."""

    def __init__(self, message: str, body: str) -> None:
        super().__init__(message)
        #: The response body as received.
        self.body: str = body


class ApiError(HusqvarnaError):
    """The API answered with an HTTP error status."""

    def __init__(self, status_code: int, errors: tuple[ApiErrorDetail, ...], body: str) -> None:
        details: str = "; ".join(
            " - ".join(part for part in (error.code, error.title, error.detail) if part) for error in errors
        )
        super().__init__(f"HTTP {status_code}" + (f": {details}" if details else f": {body[:200]}" if body else ""))
        self.status_code: int = status_code
        #: Parsed JSON:API error objects; empty if the body was not an error document.
        self.errors: tuple[ApiErrorDetail, ...] = errors
        #: The response body as received.
        self.body: str = body


class BadRequestError(ApiError):
    """HTTP 400/415: the request was rejected as invalid."""


class AuthenticationError(ApiError):
    """HTTP 401/403: missing, invalid or expired credentials - or the quota is exhausted.

    Husqvarna documents that exceeding the rate limit "generates an
    authorization error", so this may also mean "too many requests".
    """


class NotFoundError(ApiError):
    """HTTP 404: unknown mower / resource (the auth API also uses it for expired tokens)."""


class RateLimitError(ApiError):
    """HTTP 429: too many requests."""


class ServerError(ApiError):
    """HTTP 5xx: Husqvarna's side failed; the mower may also be unreachable."""


def error_class_for(status_code: int) -> type[ApiError]:
    """Returns the most specific :class:`ApiError` subclass for an HTTP status code."""
    if status_code in (400, 415):
        return BadRequestError
    if status_code in (401, 403):
        return AuthenticationError
    if status_code == 404:
        return NotFoundError
    if status_code == 429:
        return RateLimitError
    if status_code >= 500:
        return ServerError
    return ApiError
