"""Typed structures for the Jira and Paperless JSON payloads and for the import plan."""

from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict

type CfValue = str | int
type Status = Literal["conflict", "unconfirmed", "review", "auto", "ok"]


class JiraAttachment(TypedDict):
    """Attachment of a Jira issue."""

    id: str
    filename: str
    size: int
    content: str
    created: str


class JiraComment(TypedDict):
    """Comment of a Jira issue."""

    body: str


class JiraCommentList(TypedDict):
    """Comment container of a Jira issue."""

    comments: list[JiraComment]


class JiraFields(TypedDict):
    """Requested fields of a Jira issue."""

    summary: str
    description: NotRequired[str | None]
    attachment: NotRequired[list[JiraAttachment] | None]
    comment: NotRequired[JiraCommentList | None]


class JiraIssue(TypedDict):
    """Jira issue as returned by the search API."""

    key: str
    fields: JiraFields


class JiraSearch(TypedDict):
    """Page of the Jira search API."""

    issues: list[JiraIssue]
    total: int


class CustomFieldValue(TypedDict):
    """Custom field value on a Paperless document."""

    field: int
    value: CfValue | None


class Document(TypedDict):
    """Paperless document; only the keys requested from the API are present."""

    id: int
    title: NotRequired[str]
    created: NotRequired[str]
    added: NotRequired[str]
    tags: NotRequired[list[int]]
    document_type: NotRequired[int | None]
    custom_fields: NotRequired[list[CustomFieldValue]]
    content: NotRequired[str | None]
    original_file_name: NotRequired[str]


class Named(TypedDict):
    """Paperless object with id and name (tag, correspondent, document type, custom field)."""

    id: int
    name: str


class Page[T](TypedDict):
    """Paginated Paperless list response."""

    results: list[T]
    next: str | None


class SelectOption(TypedDict):
    """Option of a select custom field."""

    id: str
    label: str


class SelectExtra(TypedDict):
    """Extra data of a select custom field."""

    select_options: list[SelectOption]


class CustomFieldDef(TypedDict):
    """Definition of a select custom field."""

    extra_data: SelectExtra


class TaskInfo(TypedDict):
    """Paperless task."""

    status: str
    related_document: NotRequired[int | str | None]
    result: NotRequired[str | None]


class Note(TypedDict):
    """Note on a Paperless document."""

    note: str


class Grants(TypedDict):
    """Users and groups of a permission set."""

    users: list[int]
    groups: list[int]


class Permissions(TypedDict):
    """View and change permissions of a document."""

    view: Grants
    change: Grants


class DocumentPerms(TypedDict):
    """Document with full permissions."""

    permissions: Permissions


class PatchBody(TypedDict, total=False):
    """Fields that are PATCHed on a document."""

    tags: list[int]
    created: str
    document_type: int


class ModifyCustomFields(TypedDict):
    """Parameters of the ``modify_custom_fields`` bulk edit."""

    add_custom_fields: dict[str, CfValue]
    remove_custom_fields: list[int]


class ModifyTags(TypedDict):
    """Parameters of the ``modify_tags`` bulk edit."""

    add_tags: list[int]
    remove_tags: list[int]


@dataclass(frozen=True, slots=True)
class Plan:
    """What to do with one Jira attachment; the field order is the column order of the plan CSV."""

    attachment_id: int
    issue: str
    issue_url: str
    summary: str
    filename: str
    size: int
    content_url: str
    att_created: str
    title: str
    created: str
    date_src: str
    period: str
    entity: str
    document_type: str
    correspondent: str
    skip: str


@dataclass(frozen=True, slots=True)
class UploadMeta:
    """Metadata sent with an upload."""

    title: str
    created: str
    tags: list[int]
    document_type: int | None
    correspondent: int | None
    custom_fields: dict[int, CfValue]


@dataclass(frozen=True, slots=True)
class CompanyRef:
    """Live option of the company field for one configured company."""

    option_id: str
    tag: str


@dataclass(frozen=True, slots=True)
class ReviewRow:
    """Row of the company review CSV; the field order is the column order."""

    status: Status
    doc_id: int
    link: str
    issue: str
    file: str
    title: str
    company_current: str
    suggestion: str
    reason: str
    excerpt: str
    decision: str
