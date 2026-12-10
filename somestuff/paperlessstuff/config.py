"""Typed configuration of paperless-hook.

``companies.toml`` and ``rules.toml`` from the config directory are merged on the top level and
validated into :class:`HookConfig`. Unknown keys are rejected, so a mistyped condition or setting
fails at start instead of being ignored silently.
"""

import re
import tomllib
from pathlib import Path
from typing import Literal, Self

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

CONFIG_FILES = ("companies.toml", "rules.toml")
WILDCARD = "*"
type SetMode = Literal["off", "set", "set_ifempty"]
DEFAULT_EXTENSIONS = (
    "pdf",
    "png",
    "jpg",
    "jpeg",
    "gif",
    "tif",
    "tiff",
    "webp",
    "heic",
    "bmp",
    "doc",
    "docx",
    "xls",
    "xlsx",
    "ppt",
    "pptx",
    "odt",
    "ods",
    "odp",
    "odg",
    "rtf",
    "txt",
    "csv",
    "eml",
)
IMAP_TLS_PORT = 993
IMAP_PLAIN_PORT = 143


def _check_pattern(pattern: str) -> None:
    """Compile a regular expression.

    Args:
        pattern: Regular expression.

    Raises:
        ValueError: The pattern does not compile (pydantic turns it into a validation error).
    """
    try:
        re.compile(pattern)
    except re.error as e:
        raise ValueError(f"invalid regex {pattern!r}: {e}") from e


class _Strict(BaseModel):
    """Base model that rejects unknown keys."""

    model_config = ConfigDict(extra="forbid")


class FieldsConfig(_Strict):
    """Names of the two select custom fields that carry the companies.

    Attributes:
        firma: Name of the first company field.
        firma2: Name of the second company field.
    """

    company: str = Field(default="Company", validation_alias=AliasChoices("company", "firma"))
    company2: str = Field(default="Company 2", validation_alias=AliasChoices("company2", "firma2"))


class TagsConfig(_Strict):
    """Special tag names.

    Attributes:
        private: Tag removed as soon as a company is set.
    """

    private: str = "Private"


class BehaviorConfig(_Strict):
    """Switches of the decision logic.

    Attributes:
        strip_groups_without_firma: Also remove company groups from documents without a company.
    """

    strip_groups_without_company: bool = Field(
        default=False, validation_alias=AliasChoices("strip_groups_without_company", "strip_groups_without_firma")
    )


class SourceTagsConfig(_Strict):
    """Origin tags that only the uploader may set.

    Attributes:
        strip_guessed: Remove origin tags that the history shows as added together with ``guess_marker``.
        tags: Names of the origin tags.
        guess_marker: Tag that paperless-gpt adds in the same change as its suggested tags.
    """

    strip_guessed: bool = False
    tags: list[str] = Field(default_factory=list)
    guess_marker: str = "paperless-gpt-auto-complete"


class SweepConfig(_Strict):
    """Periodic sweep.

    The sweep also applies the rules to documents added within ``rules_window_hours``, to catch up
    on webhooks Paperless sent too early or not at all. It runs every few minutes, so overwriting
    there would undo manual corrections; ``rules_mode`` says how it applies them.

    Attributes:
        interval_seconds: Pause between two sweeps; ``0`` disables the sweep thread.
        buffer_seconds: Overlap subtracted from the last run for the ``modified`` filter.
        rules_mode: ``set_ifempty``: every ``set_*`` acts like ``set_ifempty_*``; ``as_written``:
            rules as configured (``set_*`` overwrites on every sweep); ``off``: no rules in the sweep.
        rules_window_hours: Documents added within this many hours get the rules in the sweep.
    """

    interval_seconds: int = Field(default=600, ge=0)
    buffer_seconds: int = Field(default=120, ge=0)
    rules_mode: Literal["off", "set_ifempty", "as_written"] = "set_ifempty"
    rules_window_hours: int = Field(default=24, ge=0)


class CompanyConfig(_Strict):
    """One company: select option label, Paperless group and company tag.

    Attributes:
        label: Option label in "Company" / "Company 2".
        group: Paperless group that gets view permission.
        tag: Company tag.
    """

    label: str
    group: str
    tag: str


class RecipientMatch(_Strict):
    """One recipient address with an optional address extension (``local+detail@domain``).

    Both patterns must match the whole value, case-insensitively, on the same address. ``*`` is a
    wildcard for anything.

    Attributes:
        address: Regex on the base address without ``+detail``, e.g. ``paperless@example\\.com``, or ``*``.
        detail: Regex on the detail; ``None`` or ``*`` accept any detail and none, ``""`` requires none.
    """

    address: str
    detail: str | None = None

    @field_validator("address", "detail")
    @classmethod
    def _compiles(cls, value: str | None) -> str | None:
        """Reject a regular expression that does not compile.

        Args:
            value: Pattern or ``None``.

        Returns:
            The unchanged pattern.
        """
        if value is not None and value != WILDCARD:
            _check_pattern(value)
        return value


class RuleEffects(_Strict):
    """Effects shared by ``[[origin]]`` rules and ``[[mail.route]]`` entries.

    Every ``set_*`` overwrites existing values (also those set by an earlier rule); every
    ``set_ifempty_*`` only fills a target that is still empty in the document and after the earlier
    rules. Both variants for the same target in one rule are an error.

    Attributes:
        set_company: Option label always set in the first company field.
        set_ifempty_company: Option label set in the first company field only when it is empty.
        set_company2: Option label always set in the second company field.
        set_ifempty_company2: Option label set in the second company field only when it is empty.
        set_owner: Username always set as owner.
        set_ifempty_owner: Username set as owner only when the document has none (API uploads always
            have one: the token user).
        set_from_plus: Always set both company fields from the plus extension of the matched recipient.
        set_ifempty_from_plus: Like ``set_from_plus``, only for empty company fields.
        add_tags: Tag names added to the document.
        add_groups: Group names given view permission (kept on later changes, unlike company groups).
        end_rules: Stop after this rule when it matches; ``false`` applies it and keeps checking the next rules.
    """

    set_company: str | None = None
    set_ifempty_company: str | None = None
    set_company2: str | None = None
    set_ifempty_company2: str | None = None
    set_owner: str | None = None
    set_ifempty_owner: str | None = None
    set_from_plus: bool = False
    set_ifempty_from_plus: bool = False
    add_tags: list[str] = Field(default_factory=list)
    add_groups: list[str] = Field(default_factory=list)
    end_rules: bool = True

    @model_validator(mode="after")
    def _one_variant_per_target(self) -> Self:
        """Reject ``set_X`` together with ``set_ifempty_X``.

        Returns:
            The unchanged model.

        Raises:
            ValueError: Both variants for one target.
        """
        pairs = (
            ("set_company", self.set_company, self.set_ifempty_company),
            ("set_company2", self.set_company2, self.set_ifempty_company2),
            ("set_owner", self.set_owner, self.set_ifempty_owner),
            ("set_from_plus", self.set_from_plus or None, self.set_ifempty_from_plus or None),
        )
        for name, always, ifempty in pairs:
            if always is not None and ifempty is not None:
                raise ValueError(f"{name} and {name.replace('set_', 'set_ifempty_', 1)} in one rule")
        return self

    def effects(self) -> dict[str, str | bool | list[str] | None]:
        """Effect fields by name.

        Returns:
            Field name -> value, for building an :class:`OriginRule` from a route.
        """
        return {name: getattr(self, name) for name in RuleEffects.model_fields}


class OriginRule(RuleEffects):
    """Origin rule: conditions on a new document and the effects applied when they hold.

    A rule matches when it has at least one condition and all of its conditions hold. Regular
    expressions are searched case-insensitively. Rules are checked top-down; a match ends the search
    unless ``end_rules = false``. With several applied rules, a later ``set_*`` overwrites an earlier
    one, ``set_ifempty_*`` only fills what is still empty; tags and groups accumulate.

    Attributes:
        name: Name used in log lines.
        match_tags_any: At least one of these tag names is set.
        match_tags_all: All of these tag names are set.
        match_owner: Username of the owner.
        match_filename_regex: Regex on the original file name.
        match_correspondent: Correspondent name.
        match_field: Custom field name -> regex on its value; every entry must match.
        match_mail_from: Regex on the mail sender field.
        match_mail_to: Regex matched against every address of the mail recipients field.
        match_mail_detail: Regex matched against every plus detail of the plus address.
        match_recipient: Recipient base address and extension that must occur on one address.
        match_folder: Regex on the intake subfolder field (``acme/invoices``; empty for the root).

    Effects: see :class:`RuleEffects`.
    """

    name: str = "?"
    match_tags_any: list[str] | None = None
    match_tags_all: list[str] | None = None
    match_owner: str | None = None
    match_filename_regex: str | None = None
    match_correspondent: str | None = None
    match_field: dict[str, str] | None = None
    match_mail_from: str | None = None
    match_mail_to: str | None = None
    match_mail_detail: str | None = None
    match_recipient: RecipientMatch | None = None
    match_folder: str | None = None

    @field_validator("match_filename_regex", "match_mail_from", "match_mail_to", "match_mail_detail", "match_folder")
    @classmethod
    def _compiles(cls, value: str | None) -> str | None:
        """Reject a regular expression that does not compile.

        Args:
            value: Pattern or ``None``.

        Returns:
            The unchanged pattern.
        """
        if value is not None:
            _check_pattern(value)
        return value

    @field_validator("match_field")
    @classmethod
    def _field_patterns_compile(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        """Reject a ``match_field`` pattern that does not compile.

        Args:
            value: Field name -> pattern, or ``None``.

        Returns:
            The unchanged mapping.
        """
        for pattern in (value or {}).values():
            _check_pattern(pattern)
        return value


class MailFieldsConfig(_Strict):
    """Text custom fields filled by the mail intake.

    Attributes:
        subject: Field for the decoded subject.
        sender: Field for ``Name <address>``.
        recipients: Field for the comma separated recipient addresses.
    """

    subject: str = "Mail Subject"
    sender: str = "Mail Sender"
    recipients: str = "Mail Recipients"


class PlusConfig(_Strict):
    """General plus rule: ``<local>+<detail>@<domain>`` resolves companies from the detail.

    Runs after all routes and origin rules.

    Attributes:
        mode: ``off``; ``set``: overwrite both company fields; ``set_ifempty``: only fill empty ones.
        address: Plain target address; only plus details of this address count. Empty means any.
    """

    mode: SetMode = "off"
    address: str | None = None


class MailRoute(RuleEffects):
    """Mapping for mails: recipient + address extension -> companies, owner, tags.

    Routes are checked top-down before ``[[origin]]``; a match ends the search unless
    ``end_rules = false``. ``*`` is a wildcard.

    Example::

        [[mail.route]]
        recipient = "paperless@example\\.com"
        detail = "(acme[.-])?globex"
        set_company = "ACME"
        set_company2 = "Globex"

        [[mail.route]]
        recipient = "paperless@example\\.com"
        detail = "*"
        set_ifempty_from_plus = true

    Attributes:
        name: Name used in log lines; defaults to recipient and detail.
        recipient: Regex on the base address without ``+detail`` (whole value, case-insensitive).
        detail: Regex on the extension; ``None`` accepts any extension and none, ``""`` requires none.

    Effects: see :class:`RuleEffects`.
    """

    name: str | None = None
    recipient: str
    detail: str | None = None

    @field_validator("recipient", "detail")
    @classmethod
    def _compiles(cls, value: str | None) -> str | None:
        """Reject a regular expression that does not compile.

        Args:
            value: Pattern, wildcard or ``None``.

        Returns:
            The unchanged pattern.
        """
        if value is not None and value != WILDCARD:
            _check_pattern(value)
        return value

    def to_rule(self) -> OriginRule:
        """Express the route as an origin rule with a ``match_recipient`` condition.

        Returns:
            The equivalent origin rule.
        """
        name = self.name or f"route {self.recipient}{'' if self.detail is None else ' +' + self.detail}"
        match = RecipientMatch(address=self.recipient, detail=self.detail)
        return OriginRule.model_validate({"name": name, "match_recipient": match, **self.effects()})


class MailConfig(_Strict):
    """IMAP mail intake. Credentials come from the environment, never from this file.

    Folder names use ``/`` as hierarchy separator and are translated to the server delimiter.

    Attributes:
        security: ``tls`` (implicit TLS), ``starttls`` or ``none``.
        port: IMAP port; ``None`` means 993 for ``tls``, otherwise 143.
        idle: Wait for new mail with IMAP IDLE (RFC 2177) instead of polling.
        idle_seconds: Maximum length of one IDLE before a full re-scan (below the 29 min of RFC 2177).
        interval_seconds: Poll interval without IDLE and pause after errors.
        delimiter: Hierarchy delimiter of the server; empty means detected via ``LIST``.
        inbox: Folder that is processed.
        folder_done: Target for processed mails and duplicates.
        folder_no_attachment: Target for mails without a consumable attachment.
        folder_error: Target for mails with a failed consume task.
        folder_rejected: Target for senders outside ``allowed_senders``.
        max_age_days: Only mails received within this many days (``SINCE``); ``0`` disables the limit.
        task_timeout_seconds: Maximum wait for one consume task.
        allowed_senders: Allowed sender addresses or ``@domain`` suffixes; empty allows everybody.
        tags: Tag names assigned to every uploaded document.
        extensions: Consumable file types (extensions, ``eml`` for forwarded mails).
        fields: Custom field names.
        plus: Plus rule settings.
        route: Recipient/extension mappings, checked before ``[[origin]]``.
    """

    security: Literal["tls", "starttls", "none"] = "tls"
    port: int | None = Field(default=None, ge=1, le=65535)
    idle: bool = True
    idle_seconds: int = Field(default=1500, ge=10, le=1740)
    interval_seconds: int = Field(default=60, ge=5)
    delimiter: str = Field(default="", max_length=1)
    inbox: str = "INBOX"
    folder_done: str = "Processed"
    folder_no_attachment: str = "No Attachment"
    folder_error: str = "Error"
    folder_rejected: str = "Rejected"
    max_age_days: int = Field(default=30, ge=0)
    task_timeout_seconds: int = Field(default=1800, ge=10)
    allowed_senders: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=lambda: ["Source: Mail", "paperless-gpt-auto", "paperless-gpt-ocr"])
    extensions: list[str] = Field(default_factory=lambda: list(DEFAULT_EXTENSIONS))
    fields: MailFieldsConfig = Field(default_factory=MailFieldsConfig)
    plus: PlusConfig = Field(default_factory=PlusConfig)
    route: list[MailRoute] = Field(default_factory=list)

    @field_validator("inbox", "folder_done", "folder_no_attachment", "folder_error", "folder_rejected")
    @classmethod
    def _ascii_folder(cls, value: str) -> str:
        """Require ASCII folder names (no modified UTF-7 encoding).

        Args:
            value: Folder name.

        Returns:
            The unchanged name.

        Raises:
            ValueError: The name is empty or not ASCII.
        """
        if not value or not value.isascii():
            raise ValueError(f"folder name {value!r} must be non-empty ASCII")
        return value

    @property
    def effective_port(self) -> int:
        """Configured port or the default of the security mode."""
        if self.port is not None:
            return self.port
        return IMAP_TLS_PORT if self.security == "tls" else IMAP_PLAIN_PORT

    @property
    def target_folders(self) -> list[str]:
        """All folders a mail can be moved to."""
        return [self.folder_done, self.folder_no_attachment, self.folder_error, self.folder_rejected]


class FolderConfig(_Strict):
    """Folder intake (NFS, polled). The root directory comes from ``HOOK_INTAKE_DIR``.

    Directories starting with ``.`` are never read; the targets below live there.

    Attributes:
        interval_seconds: Pause between two scans; a file is ready when size and mtime are unchanged
            across two scans.
        done_dir: Target for uploaded files and duplicates, as ``<done_dir>/<YYYY-MM-DD>/<subfolder>/``.
        error_dir: Target for failed consume tasks, as ``<error_dir>/<subfolder>/``.
        rejected_dir: Target for unsupported file types, as ``<rejected_dir>/<subfolder>/``.
        retention_days: Date folders in ``done_dir`` older than this are deleted; ``0`` keeps them.
        ignore: Glob patterns of file names that are never read.
        task_timeout_seconds: Maximum wait for one consume task.
        tags: Tag names assigned to every uploaded document.
        extensions: Consumable file types.
        field: Text custom field that gets the relative subfolder.
        segment_mode: Companies from the first subfolder segment (like the plus rule), after all rules:
            ``off``, ``set`` (overwrite) or ``set_ifempty`` (only empty company fields).
    """

    interval_seconds: int = Field(default=30, ge=5)
    done_dir: str = ".processed"
    error_dir: str = ".error"
    rejected_dir: str = ".rejected"
    retention_days: int = Field(default=30, ge=0)
    ignore: list[str] = Field(default_factory=lambda: [".*", "*.tmp", "*.part", "~*"])
    task_timeout_seconds: int = Field(default=1800, ge=10)
    tags: list[str] = Field(default_factory=lambda: ["Source: Folder", "paperless-gpt-auto", "paperless-gpt-ocr"])
    extensions: list[str] = Field(default_factory=lambda: list(DEFAULT_EXTENSIONS))
    field: str = "Intake Folder"
    segment_mode: SetMode = "off"

    @field_validator("done_dir", "error_dir", "rejected_dir")
    @classmethod
    def _hidden_dir(cls, value: str) -> str:
        """Require a single hidden directory name, so the scan never reads it.

        Args:
            value: Directory name.

        Returns:
            The unchanged name.

        Raises:
            ValueError: The name does not start with ``.`` or contains a path separator.
        """
        if not value.startswith(".") or "/" in value or value in (".", ".."):
            raise ValueError(f"{value!r} must be a single directory name starting with '.'")
        return value


class HookConfig(_Strict):
    """Complete paperless-hook configuration.

    Attributes:
        fields: Company field names.
        tags: Special tags.
        behavior: Decision switches.
        source_tags: Origin tags and the removal of guessed ones.
        sweep: Sweep timing.
        companies: Company mapping.
        origin: Origin rules, first match wins.
        mail: Mail intake and plus rule.
        folder: Folder intake and segment rule.
    """

    fields: FieldsConfig = Field(default_factory=FieldsConfig)
    tags: TagsConfig = Field(default_factory=TagsConfig)
    behavior: BehaviorConfig = Field(default_factory=BehaviorConfig)
    source_tags: SourceTagsConfig = Field(default_factory=SourceTagsConfig)
    sweep: SweepConfig = Field(default_factory=SweepConfig)
    companies: list[CompanyConfig] = Field(default_factory=list)
    origin: list[OriginRule] = Field(default_factory=list)
    mail: MailConfig = Field(default_factory=MailConfig)
    folder: FolderConfig = Field(default_factory=FolderConfig)

    @property
    def rules(self) -> list[OriginRule]:
        """Mail routes followed by the origin rules, in evaluation order."""
        return [r.to_rule() for r in self.mail.route] + self.origin


def load_config(path_dir: Path) -> HookConfig:
    """Read and validate ``companies.toml`` and ``rules.toml`` from a directory.

    Args:
        path_dir: Directory with the TOML files; a missing file is skipped.

    Returns:
        The validated configuration.

    Raises:
        pydantic.ValidationError: A key is unknown or a value has the wrong type.
        tomllib.TOMLDecodeError: A file is not valid TOML.
    """
    merged: dict[str, object] = {}
    for name in CONFIG_FILES:
        p = path_dir / name
        if p.exists():
            with p.open("rb") as f:
                merged.update(tomllib.load(f))
    return HookConfig.model_validate(merged)
