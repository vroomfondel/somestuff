"""HTTP plumbing shared by the auth and the REST client."""

from collections.abc import Iterator
from contextlib import contextmanager

import httpx
from pydantic import ValidationError

from somestuff.husqvarnaapi.exceptions import TransportError, error_class_for
from somestuff.husqvarnaapi.jsonapi import ApiErrorDetail, ErrorDocument


@contextmanager
def wrap_transport_errors() -> Iterator[None]:
    """Turns httpx transport failures into :class:`TransportError`."""
    try:
        yield
    except httpx.HTTPError as ex:
        raise TransportError(f"{type(ex).__name__}: {ex}") from ex


def raise_for_status(response: httpx.Response) -> None:
    """Raises the matching :class:`~somestuff.husqvarnaapi.exceptions.ApiError` for a non-2xx response."""
    if response.is_success:
        return

    body: str = response.text
    errors: tuple[ApiErrorDetail, ...] = ()
    try:
        errors = ErrorDocument.model_validate_json(response.content).errors
    except ValidationError:
        pass  # not a JSON:API error document; the raw body is kept on the exception

    raise error_class_for(response.status_code)(response.status_code, errors, body)
