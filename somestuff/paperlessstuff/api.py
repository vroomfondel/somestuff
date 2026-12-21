"""Typed Paperless-ngx REST client (stdlib ``urllib``, API version 9).

Responses are validated into pydantic models that keep only the fields paperless-hook reads,
request bodies are pydantic models as well. Custom fields are never written via PATCH
``custom_fields`` (that replaces the whole list), only via ``bulk_edit`` ``modify_custom_fields``
or as ``custom_fields`` of ``post_document``.
"""

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

type JSON = dict[str, JSON] | list[JSON] | str | int | float | bool | None
type Params = Mapping[str, str | int]
type CustomFieldValue = str | int | float | bool | list[int] | None

API_VERSION = 9


class PaperlessError(Exception):
    """A Paperless request failed or answered something unexpected.

    Attributes:
        status: HTTP status of the failed request, ``None`` for other failures.
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        """Create the error.

        Args:
            message: Error text.
            status: HTTP status of the failed request.
        """
        super().__init__(message)
        self.status = status


class _Response(BaseModel):
    """Base model of API responses; unknown fields are ignored."""

    model_config = ConfigDict(extra="ignore")


class NamedObject(_Response):
    """Tag, group or correspondent.

    Attributes:
        id: Object id.
        name: Object name.
    """

    id: int
    name: str


class UserObject(_Response):
    """Paperless user.

    Attributes:
        id: User id.
        username: Login name.
    """

    id: int
    username: str


class SelectOption(_Response):
    """Option of a select custom field.

    Attributes:
        id: Option id (string since API version 7).
        label: Visible label.
    """

    id: str
    label: str


class CustomFieldExtra(_Response):
    """``extra_data`` of a custom field.

    Attributes:
        select_options: Options of a select field.
    """

    select_options: list[SelectOption] | None = None


class CustomFieldObject(_Response):
    """Custom field definition.

    Attributes:
        id: Field id.
        name: Field name.
        data_type: Paperless data type (``string``, ``select``, ...).
        extra_data: Type specific data.
    """

    id: int
    name: str
    data_type: str = ""
    extra_data: CustomFieldExtra | None = None


class CustomFieldInstance(_Response):
    """Value of one custom field on a document.

    Attributes:
        field: Field id.
        value: Field value; select fields carry the option id.
    """

    field: int
    value: CustomFieldValue = None


class PermissionSet(BaseModel):
    """Users and groups of one permission.

    Attributes:
        users: User ids.
        groups: Group ids.
    """

    users: list[int] = Field(default_factory=list)
    groups: list[int] = Field(default_factory=list)


class Permissions(BaseModel):
    """``view`` and ``change`` permissions of a document.

    Attributes:
        view: View permission.
        change: Change permission.
    """

    view: PermissionSet = Field(default_factory=PermissionSet)
    change: PermissionSet = Field(default_factory=PermissionSet)


class DocumentObject(_Response):
    """Document as requested with ``full_perms`` and the field list of the hook.

    Attributes:
        id: Document id.
        title: Title.
        tags: Tag ids.
        owner: Owner user id.
        custom_fields: Custom field values.
        permissions: Permissions (only with ``full_perms``).
        added: Time the document was added.
        modified: Last modification.
        original_file_name: Original file name.
        correspondent: Correspondent id.
    """

    id: int
    title: str | None = None
    tags: list[int] = Field(default_factory=list)
    owner: int | None = None
    custom_fields: list[CustomFieldInstance] = Field(default_factory=list)
    permissions: Permissions | None = None
    added: datetime | None = None
    modified: datetime | None = None
    original_file_name: str | None = None
    correspondent: int | None = None


class DocumentId(_Response):
    """Document reduced to its id.

    Attributes:
        id: Document id.
    """

    id: int


class DuplicateRef(_Response):
    """Duplicate reported by a consume task.

    Attributes:
        id: Id of the existing document.
        title: Its title.
    """

    id: int
    title: str | None = None


class TaskObject(_Response):
    """Consume task in API version 9.

    Attributes:
        task_id: Celery task id.
        status: ``PENDING``, ``STARTED``, ``SUCCESS``, ``FAILURE`` or ``REVOKED``.
        result: Human readable result.
        related_document: New document id, or the duplicate's id.
        duplicate_documents: Existing documents with the same content.
    """

    task_id: str
    status: str
    result: str | None = None
    related_document: int | None = None
    duplicate_documents: list[DuplicateRef] = Field(default_factory=list)


class BulkEditResult(_Response):
    """Answer of ``bulk_edit``.

    Attributes:
        result: ``OK`` on success.
    """

    result: str | None = None


class ModifyCustomFields(BaseModel):
    """Parameters of ``modify_custom_fields``.

    Attributes:
        add_custom_fields: Field id (as string) -> value.
        remove_custom_fields: Field ids to remove.
    """

    add_custom_fields: dict[str, str]
    remove_custom_fields: list[int] = Field(default_factory=list)


class ModifyTags(BaseModel):
    """Parameters of ``modify_tags``.

    Attributes:
        add_tags: Tag ids to add.
        remove_tags: Tag ids to remove.
    """

    add_tags: list[int]
    remove_tags: list[int]


class BulkEdit(BaseModel):
    """Body of ``documents/bulk_edit/``.

    Attributes:
        documents: Document ids.
        method: Bulk edit method.
        parameters: Method parameters.
    """

    documents: list[int]
    method: Literal["modify_custom_fields", "modify_tags"]
    parameters: ModifyCustomFields | ModifyTags


class DocumentPatch(BaseModel):
    """Body of ``PATCH documents/<id>/``; unset fields are not sent.

    Attributes:
        owner: New owner id.
        set_permissions: Complete permissions.
    """

    owner: int | None = None
    set_permissions: Permissions | None = None


def _decode(content: bytes) -> JSON:
    """Decode a JSON answer.

    Args:
        content: Response body.

    Returns:
        The decoded value.
    """
    value: JSON = json.loads(content)
    return value


def _page(raw: JSON, path: str) -> tuple[list[JSON], str | None]:
    """Split one page of a paginated list.

    Args:
        raw: Decoded answer.
        path: Requested path, for the error message.

    Returns:
        The raw entries and the URL of the next page.

    Raises:
        PaperlessError: The answer is not a page.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("results"), list):
        raise PaperlessError(f"GET {path}: no paginated answer")
    results = raw["results"]
    nxt = raw.get("next")
    return (results if isinstance(results, list) else []), (nxt if isinstance(nxt, str) else None)


class Api:
    """Minimal Paperless REST client.

    Args:
        base: Base URL without ``/api``.
        token: API token.
        version: API version sent in the ``Accept`` header.
        timeout: Socket timeout per request in seconds.
    """

    def __init__(self, base: str, token: str, version: int = API_VERSION, timeout: int = 60) -> None:
        self.base = base.rstrip("/")
        self.token = token
        self.version = version
        self.timeout = timeout

    def req(
        self,
        method: str,
        path: str,
        params: Params | None = None,
        body: BaseModel | None = None,
        *,
        raw: bytes | None = None,
        content_type: str | None = None,
    ) -> JSON:
        """Send one request; GET is retried up to three times on network errors and 5xx.

        Args:
            method: HTTP method.
            path: Path below ``/api/``.
            params: Query parameters.
            body: JSON body; ``None`` fields are left out.
            raw: Raw body, used when ``body`` is ``None``.
            content_type: Content type of ``raw``.

        Returns:
            The decoded JSON answer, ``None`` for an empty answer.

        Raises:
            PaperlessError: HTTP error or network failure.
        """
        url = f"{self.base}/api/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        data = body.model_dump_json(exclude_none=True).encode() if body is not None else raw
        headers = {"Authorization": f"Token {self.token}", "Accept": f"application/json; version={self.version}"}
        if data is not None:
            headers["Content-Type"] = content_type or "application/json"
        last: PaperlessError | None = None
        for attempt in range(3 if method == "GET" else 1):
            try:
                r = urllib.request.Request(url, data=data, method=method, headers=headers)
                resp: http.client.HTTPResponse
                with urllib.request.urlopen(r, timeout=self.timeout) as resp:
                    content = resp.read()
                    return _decode(content) if content else None
            except urllib.error.HTTPError as e:
                msg = e.read()[:300].decode("utf-8", "replace")
                last = PaperlessError(f"{method} {path}: HTTP {e.code} {msg}", status=e.code)
                if e.code < 500:
                    break
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last = PaperlessError(f"{method} {path}: {e}")
            time.sleep(1 + attempt)
        if last is None:
            raise PaperlessError(f"{method} {path}: no attempt made")
        raise last

    def get[M: BaseModel](self, path: str, model: type[M], params: Params | None = None) -> M:
        """GET one object.

        Args:
            path: Path below ``/api/``.
            model: Response model.
            params: Query parameters.

        Returns:
            The validated object.
        """
        return model.model_validate(self.req("GET", path, params))

    def get_all[M: BaseModel](self, path: str, model: type[M], params: Params | None = None) -> Iterator[M]:
        """Iterate over all pages of a list endpoint.

        Args:
            path: Path below ``/api/``.
            model: Model of one entry.
            params: Query parameters, ``page``/``page_size`` are added.

        Yields:
            Validated entries.
        """
        page = 1
        while True:
            raw = self.req("GET", path, {"page_size": 100, "page": page, **(params or {})})
            results, nxt = _page(raw, path)
            yield from (model.model_validate(r) for r in results)
            if not nxt:
                return
            page += 1

    def get_list[M: BaseModel](self, path: str, model: type[M], params: Params | None = None) -> list[M]:
        """GET an endpoint that answers either a plain list or one page.

        Args:
            path: Path below ``/api/``.
            model: Model of one entry.
            params: Query parameters.

        Returns:
            Validated entries of the first page.
        """
        raw = self.req("GET", path, params)
        results = raw if isinstance(raw, list) else _page(raw, path)[0]
        return [model.model_validate(r) for r in results]

    def bulk_edit(self, body: BulkEdit) -> BulkEditResult:
        """Run one ``bulk_edit`` operation.

        Args:
            body: Operation.

        Returns:
            The answer, ``result == "OK"`` on success.

        Raises:
            PaperlessError: Request failed or the answer is not ``OK``.
        """
        answer = self.req("POST", "documents/bulk_edit/", body=body)
        r = BulkEditResult.model_validate(answer) if isinstance(answer, dict) else BulkEditResult()
        if r.result not in ("OK", None):
            raise PaperlessError(f"bulk_edit {body.method} {body.documents}: {r.result}")
        return r

    def post_document(self, filename: str, payload: bytes, form: list[tuple[str, str]]) -> str:
        """Upload a file via ``documents/post_document/``.

        Args:
            filename: File name sent in the multipart part.
            payload: File content.
            form: Additional form fields, e.g. ``("tags", "3")`` or ``("custom_fields", "{...}")``.

        Returns:
            The id of the consume task.

        Raises:
            PaperlessError: Upload failed or no task id returned.
        """
        boundary = f"----paperless-hook-{uuid.uuid4().hex}"
        quoted = filename.replace("\\", "_").replace('"', "_").replace("\r", "").replace("\n", "")
        parts: list[bytes] = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
            for name, value in form
        ]
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{quoted}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n".encode()
            + payload
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode())
        r = self.req(
            "POST",
            "documents/post_document/",
            raw=b"".join(parts),
            content_type=f"multipart/form-data; boundary={boundary}",
        )
        if not isinstance(r, str) or not r:
            raise PaperlessError(f"post_document: unexpected answer {r!r}")
        return r
