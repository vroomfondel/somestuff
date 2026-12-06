"""Typed configuration of jira2paperless, loaded from a TOML file outside the repository."""

import os
import re
import tomllib
from pathlib import Path

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

DEFAULT_CONFIG_PATH = "~/.config/paperlessstuff/jira2paperless.toml"
CONFIG_ENV = "J2P_CONFIG"


class _Strict(BaseModel):
    """Base model that rejects unknown keys."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class JiraConfig(_Strict):
    """Jira Server access.

    Attributes:
        base_url: Base URL of the Jira instance.
        token_file: File holding a bearer personal access token; used when the env var is unset.
        token_env: Name of the environment variable that takes precedence over the token file.
        default_jql: JQL used when ``--jql`` is not given.
    """

    base_url: str
    token_file: str | None = None
    token_env: str = "JIRA_TOKEN"
    default_jql: str = "attachments is not EMPTY ORDER BY key"


class PaperlessConfig(_Strict):
    """Paperless-ngx access and object names.

    Attributes:
        base_url: Base URL of Paperless-ngx; the env var ``url_env`` overrides it.
        url_env: Name of the environment variable overriding ``base_url``.
        token_file: File holding the API token; used when the env var is unset.
        token_env: Name of the environment variable that takes precedence over the token file.
        company_field_id: ID of the select custom field that carries the company.
        jira_url_field_id: ID of the URL custom field that links the Jira issue.
        source_tag: Tag marking documents imported from Jira.
        mail_tag: Tag of the mail intake, removed from Jira imports by ``--reconcile``.
        gpt_tag: Tag that triggers paperless-gpt.
        field_jira_url: Name of the Jira URL custom field.
        field_attachment_id: Name of the integer custom field with the Jira attachment id (idempotency key).
        field_period: Name of the string custom field with the booking period.
    """

    base_url: str
    url_env: str = "PAPERLESS_URL"
    token_file: str | None = None
    token_env: str = "PAPERLESS_TOKEN"
    company_field_id: int = Field(validation_alias=AliasChoices("company_field_id", "firma_field_id"))
    jira_url_field_id: int
    source_tag: str = "Source: Jira"
    mail_tag: str = "Source: Mail"
    gpt_tag: str = "paperless-gpt-auto"
    field_jira_url: str = "Jira"
    field_attachment_id: str = "Jira Attachment ID"
    field_period: str = "Booking Period"


class PathsConfig(_Strict):
    """Local state and cache locations.

    Attributes:
        state_db: SQLite state database.
        cache_dir: Download cache for attachments.
        state_db_env: Environment variable overriding ``state_db``.
        cache_dir_env: Environment variable overriding ``cache_dir``.
    """

    state_db: str = "~/.local/state/paperlessstuff/jira2paperless/state.db"
    cache_dir: str = "~/.cache/paperlessstuff/jira2paperless"
    state_db_env: str = "J2P_STATE_DB"
    cache_dir_env: str = "J2P_CACHE"


class CompanyConfig(_Strict):
    """One company.

    Attributes:
        name: Internal name used by the other rules.
        label: Label of the option in the company select field.
        tag: Paperless tag of the company.
        option_id: Expected option id; the run aborts if the live option has another id.
        title_regex: Searched in the lowercased issue title.
        title_unless: Vetoes a ``title_regex`` hit when it also matches the title.
        content_regex: Searched in the lowercased document text.
    """

    name: str
    label: str
    tag: str
    option_id: str | None = None
    title_regex: str | None = None
    title_unless: str | None = None
    content_regex: str | None = None


class ProjectCompany(_Strict):
    """Jira project key to company.

    Attributes:
        project: Jira project key.
        company: Name of the company.
    """

    project: str
    company: str = Field(validation_alias=AliasChoices("company", "firma"))


class TitleConflict(_Strict):
    """Drop a title hit when another company also matched.

    Attributes:
        drop: Company whose hit is dropped.
        when_with: Company that must have matched as well.
        unless_startswith: Keep the hit if the lowercased title starts with this text.
    """

    drop: str
    when_with: str
    unless_startswith: str | None = None


class FilenameCompany(_Strict):
    """File name pattern that names the issuing company.

    Attributes:
        regex: Searched case-insensitively in the original file name.
        company: Name of the company.
    """

    regex: str
    company: str = Field(validation_alias=AliasChoices("company", "firma"))


class DoctypeConfig(_Strict):
    """Extra regex fragments OR-ed with the built-in statement and depot keywords.

    Attributes:
        statement_task_extra: Extra keywords in the issue title that mark a statement task.
        statement_file_extra: Extra keywords in the file name that mark a bank statement.
        statement_prefix_extra: Extra file name prefixes whose date comes from the statement period.
        depot_file_extra: Extra keywords in the file name that mark a securities statement.
        depot_task: Keywords in the issue title that turn a statement task into a securities statement.
    """

    statement_task_extra: list[str] = Field(default_factory=list)
    statement_file_extra: list[str] = Field(default_factory=list)
    statement_prefix_extra: list[str] = Field(default_factory=list)
    depot_file_extra: list[str] = Field(default_factory=list)
    depot_task: list[str] = Field(default_factory=list)


class ReviewConfig(_Strict):
    """Settings of ``--company-review``.

    Attributes:
        private_pattern: Regex for personal names that hint at a private document.
        head_chars: Length of the document head that is checked first.
        filename_company: File name patterns that name the issuing company.
    """

    private_pattern: str | None = None
    head_chars: int = 1500
    filename_company: list[FilenameCompany] = Field(
        default_factory=list, validation_alias=AliasChoices("filename_company", "filename_firma")
    )


class Config(_Strict):
    """Complete configuration.

    Attributes:
        jira: Jira access.
        paperless: Paperless access and object names.
        paths: State and cache locations.
        companies: Companies and their detection rules (TOML ``[[company]]``, legacy ``[[firma]]``).
        entity_tags_extra: Company-like tags (e.g. "private") besides the tags of ``companies``.
        jira_project_company: Jira project to company rules (legacy ``jira_project_firma``).
        title_conflict: Rules that resolve ambiguous title hits.
        doctype: Document type keyword extensions.
        review: Settings of the company review.
    """

    jira: JiraConfig
    paperless: PaperlessConfig
    paths: PathsConfig = Field(default_factory=PathsConfig)
    companies: list[CompanyConfig] = Field(
        default_factory=list, validation_alias=AliasChoices("company", "companies", "firma")
    )
    entity_tags_extra: list[str] = Field(default_factory=list)
    jira_project_company: list[ProjectCompany] = Field(
        default_factory=list, validation_alias=AliasChoices("jira_project_company", "jira_project_firma")
    )
    title_conflict: list[TitleConflict] = Field(default_factory=list)
    doctype: DoctypeConfig = Field(default_factory=DoctypeConfig)
    review: ReviewConfig = Field(default_factory=ReviewConfig)

    @model_validator(mode="after")
    def _check(self) -> Config:
        """Validate cross references and regular expressions.

        Returns:
            The validated configuration.

        Raises:
            ValueError: On duplicate company names, unknown company references or invalid regexes.
        """
        names = [f.name for f in self.companies]
        if len(set(names)) != len(names):
            raise ValueError("companies: duplicate name")
        known = set(names)
        refs = (
            [p.company for p in self.jira_project_company]
            + [c.drop for c in self.title_conflict]
            + [c.when_with for c in self.title_conflict]
            + [r.company for r in self.review.filename_company]
        )
        for ref in refs:
            if ref not in known:
                raise ValueError(f"unknown company reference: {ref!r}")
        patterns = [p for f in self.companies for p in (f.title_regex, f.title_unless, f.content_regex) if p]
        patterns += [r.regex for r in self.review.filename_company] + [self.review.private_pattern or ""]
        patterns += self.doctype.statement_task_extra + self.doctype.statement_file_extra
        patterns += self.doctype.statement_prefix_extra + self.doctype.depot_file_extra + self.doctype.depot_task
        for p in patterns:
            try:
                re.compile(p)
            except re.error as exc:
                raise ValueError(f"invalid regex {p!r}: {exc}") from exc
        return self

    @property
    def entity_tags(self) -> set[str]:
        """All company-like tag names; at most one may sit on a document.

        Returns:
            Tags of all companies plus ``entity_tags_extra``.
        """
        return {f.tag for f in self.companies} | set(self.entity_tags_extra)

    def paperless_url(self) -> str:
        """Resolve the Paperless base URL.

        Returns:
            The environment override if set, else the configured URL, without trailing slash.
        """
        return (os.environ.get(self.paperless.url_env) or self.paperless.base_url).rstrip("/")

    def state_db(self) -> Path:
        """Resolve the state database path.

        Returns:
            The environment override if set, else the configured path, user directory expanded.
        """
        return Path(os.environ.get(self.paths.state_db_env) or self.paths.state_db).expanduser()

    def cache_dir(self) -> Path:
        """Resolve the download cache directory.

        Returns:
            The environment override if set, else the configured path, user directory expanded.
        """
        return Path(os.environ.get(self.paths.cache_dir_env) or self.paths.cache_dir).expanduser()

    def jira_token(self) -> str:
        """Read the Jira token.

        Returns:
            The token from the environment, else from the token file.
        """
        return _token(self.jira.token_env, self.jira.token_file)

    def paperless_token(self) -> str:
        """Read the Paperless token.

        Returns:
            The token from the environment, else from the token file.
        """
        return _token(self.paperless.token_env, self.paperless.token_file)


def _token(env: str, file: str | None) -> str:
    """Read a token from an environment variable, falling back to a file.

    Args:
        env: Environment variable name.
        file: Optional token file path.

    Returns:
        The token.

    Raises:
        SystemExit: If neither source is available.
    """
    if value := os.environ.get(env):
        return value
    if not file:
        raise SystemExit(f"no token: set ${env} or token_file in the config")
    return Path(file).expanduser().read_text().strip()


def resolve_config_path(path: str | None) -> Path:
    """Resolve the config path from the argument, ``J2P_CONFIG`` or the default.

    Args:
        path: Explicit path or ``None``.

    Returns:
        The path with the user directory expanded.
    """
    return Path(path or os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG_PATH).expanduser()


def load_config(path: str | Path | None = None) -> Config:
    """Load and validate the TOML configuration.

    Args:
        path: Explicit path or ``None`` for ``J2P_CONFIG`` / the default location.

    Returns:
        The validated configuration.

    Raises:
        SystemExit: If the file does not exist.
    """
    p = resolve_config_path(str(path) if path else None)
    if not p.is_file():
        raise SystemExit(f"config not found: {p} (--config or ${CONFIG_ENV}; see jira2paperless.example.toml)")
    with p.open("rb") as fh:
        return Config.model_validate(tomllib.load(fh))
