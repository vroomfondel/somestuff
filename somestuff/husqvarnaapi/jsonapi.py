"""JSON:API envelopes used by the Automower Connect API.

Every response is ``{"data": {"type": ..., "id": ..., "attributes": {...}}}``
(or a list of such objects); errors are ``{"errors": [...]}``.
"""

from uuid import UUID

from somestuff.husqvarnaapi._base import ApiModel
from somestuff.husqvarnaapi.models import (
    CommandResult,
    Messages,
    MowerAttributes,
    Profile,
    StayOutZones,
    WorkAreaDetail,
)


class Resource[IdT, AttributesT](ApiModel):
    """A JSON:API resource object."""

    type: str
    id: IdT
    attributes: AttributesT


class Document[DataT](ApiModel):
    """A JSON:API document; ``data`` is a resource or a tuple of resources."""

    data: DataT


class ApiErrorDetail(ApiModel):
    """A JSON:API error object."""

    id: str | None = None
    #: HTTP status code as a string.
    status: str | None = None
    #: Application specific error code.
    code: str | None = None
    title: str | None = None
    detail: str | None = None


class ErrorDocument(ApiModel):
    """A JSON:API error document."""

    errors: tuple[ApiErrorDetail, ...] = ()


MowerResource = Resource[UUID, MowerAttributes]
MessagesResource = Resource[str, Messages]
StayOutZonesResource = Resource[str, StayOutZones]
#: The API delivers the work area id as a string in ``id`` (the spec says
#: integer); pydantic converts numeric strings.
WorkAreaResource = Resource[int, WorkAreaDetail]
ProfileResource = Resource[int, Profile]

MowerDocument = Document[MowerResource]
MowerListDocument = Document[tuple[MowerResource, ...]]
MessagesDocument = Document[MessagesResource]
StayOutZonesDocument = Document[StayOutZonesResource]
WorkAreaDocument = Document[WorkAreaResource]
WorkAreaListDocument = Document[tuple[WorkAreaResource, ...]]
ProfileDocument = Document[ProfileResource]
ProfileListDocument = Document[tuple[ProfileResource, ...]]
CommandDocument = Document[CommandResult]
CommandListDocument = Document[tuple[CommandResult, ...]]
