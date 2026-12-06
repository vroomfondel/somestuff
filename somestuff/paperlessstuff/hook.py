"""paperless-hook core: company fields -> company tags and visibility of Paperless-ngx documents.

Per document:

a) Mail routes (``[[mail.route]]``), origin rules (``[[origin]]``) and the plus rule set the two
   company fields (only when empty), optionally the owner and extra tags; only on ``/added``, for mail
   uploads and in the sweep for documents added within the last 24 h.
b) Company tags: exactly the tags of both company fields (other company tags removed), "Private"
   removed once a company is set. Other tags stay.
c) ``view.groups`` = (``view.groups`` without all company groups) + groups of the selected companies.

Writes happen only on a difference, so the ``updated`` webhook caused by the hook's own change ends
as a no-op. HTTP service and CLI: :mod:`somestuff.paperlessstuff.hook_api`.
"""

import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from loguru import logger as glogger
from pydantic import BaseModel, ConfigDict, Field

from somestuff.paperlessstuff.api import (
    Api,
    BulkEdit,
    CustomFieldObject,
    CustomFieldValue,
    DocumentObject,
    DocumentPatch,
    ModifyCustomFields,
    ModifyTags,
    NamedObject,
    PaperlessError,
    Permissions,
    PermissionSet,
    UserObject,
)
from somestuff.paperlessstuff.config import WILDCARD, HookConfig, OriginRule, RecipientMatch

__all__ = [
    "Api",
    "Company",
    "Ctx",
    "Decision",
    "Doc",
    "Hook",
    "PaperlessError",
    "SweepStats",
    "company_keys",
    "decide",
    "folder_segment",
    "plus_details",
    "recipient_matches",
    "resolve_plus_detail",
    "split_addresses",
    "sweep_loop",
]

logger = glogger.bind(classname="hook")

DOC_FIELDS = "id,tags,owner,custom_fields,permissions,added,modified,original_file_name,correspondent"
CTX_TTL_SECONDS = 300
PRIVATE_DETAILS = ("private", "privat")


@dataclass
class Company:
    """Company resolved against Paperless.

    Attributes:
        label: Option label in Company / Company 2.
        group_name: Name of the view group.
        tag_name: Name of the company tag.
        group_id: Resolved group id.
        tag_id: Resolved tag id.
    """

    label: str
    group_name: str
    tag_name: str
    group_id: int | None = None
    tag_id: int | None = None

    @property
    def active(self) -> bool:
        """Group and tag exist in Paperless."""
        return self.group_id is not None and self.tag_id is not None


class Ctx(BaseModel):
    """Names resolved to ids plus the rules; cached for :data:`CTX_TTL_SECONDS`.

    Attributes:
        firma_field_id: Id of the first company field.
        firma2_field_id: Id of the second company field.
        option_label: Field id -> {option id: label}.
        option_id: Field id -> {label: option id}.
        companies: Label -> company.
        private_tag_id: Id of the private tag.
        tag_names: Tag id -> name.
        user_names: User id -> username.
        user_ids: Username -> user id.
        correspondent_names: Correspondent id -> name.
        origin_rules: Mail routes and origin rules in evaluation order.
        strip_groups_without_firma: Remove company groups without a company as well.
        field_names: Custom field id -> name.
        field_ids: Custom field name -> id.
        mail_from_field: Name of the mail sender field.
        mail_to_field: Name of the mail recipients field.
        plus_enabled: Apply the plus rule.
        plus_address: Plain target address of the plus rule.
        folder_field: Name of the intake subfolder field.
        folder_segment_enabled: Apply the folder segment rule.
    """

    model_config = ConfigDict(validate_assignment=True, arbitrary_types_allowed=True)

    firma_field_id: int
    firma2_field_id: int
    option_label: dict[int, dict[str, str]] = Field(default_factory=dict)
    option_id: dict[int, dict[str, str]] = Field(default_factory=dict)
    companies: dict[str, Company] = Field(default_factory=dict)
    private_tag_id: int | None = None
    tag_names: dict[int, str] = Field(default_factory=dict)
    user_names: dict[int, str] = Field(default_factory=dict)
    user_ids: dict[str, int] = Field(default_factory=dict)
    correspondent_names: dict[int, str] = Field(default_factory=dict)
    origin_rules: list[OriginRule] = Field(default_factory=list)
    strip_groups_without_firma: bool = False
    field_names: dict[int, str] = Field(default_factory=dict)
    field_ids: dict[str, int] = Field(default_factory=dict)
    mail_from_field: str = "Mail Sender"
    mail_to_field: str = "Mail Recipients"
    plus_enabled: bool = False
    plus_address: str | None = None
    folder_field: str = "Intake Folder"
    folder_segment_enabled: bool = False

    @property
    def company_group_ids(self) -> set[int]:
        """Group ids of all companies."""
        return {c.group_id for c in self.companies.values() if c.group_id is not None}

    @property
    def company_tag_ids(self) -> set[int]:
        """Tag ids of all companies."""
        return {c.tag_id for c in self.companies.values() if c.tag_id is not None}

    @property
    def tag_ids(self) -> dict[str, int]:
        """Tag name -> id."""
        return {name: tid for tid, name in self.tag_names.items()}


@dataclass
class Doc:
    """Document reduced to what :func:`decide` reads.

    Attributes:
        id: Document id.
        tags: Tag ids.
        owner: Owner id.
        firma: Option id in the first company field.
        firma2: Option id in the second company field.
        view_groups: Groups with view permission.
        added: Time added.
        filename: Original file name.
        correspondent: Correspondent id.
        fields: Other custom fields as name -> value string.
    """

    id: int
    tags: set[int]
    owner: int | None
    firma: str | None
    firma2: str | None
    view_groups: set[int]
    added: datetime | None = None
    filename: str = ""
    correspondent: int | None = None
    fields: dict[str, str] = field(default_factory=dict)


@dataclass
class Decision:
    """Changes for one document.

    Attributes:
        doc_id: Document id.
        set_fields: Field id -> option id to set.
        set_owner: New owner id.
        add_tags: Tag ids to add.
        remove_tags: Tag ids to remove.
        view_groups: New complete set of view groups, ``None`` for unchanged.
        add_groups: View groups added (for logging).
        remove_groups: View groups removed (for logging).
        notes: Rule notes for the log.
    """

    doc_id: int
    set_fields: dict[int, str] = field(default_factory=dict)
    set_owner: int | None = None
    add_tags: set[int] = field(default_factory=set)
    remove_tags: set[int] = field(default_factory=set)
    view_groups: set[int] | None = None
    add_groups: set[int] = field(default_factory=set)
    remove_groups: set[int] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)

    @property
    def noop(self) -> bool:
        """Nothing to write."""
        return not (
            self.set_fields
            or self.set_owner is not None
            or self.add_tags
            or self.remove_tags
            or self.view_groups is not None
        )


def split_addresses(value: str | None) -> list[str]:
    """Split a comma separated address list.

    Args:
        value: Field value such as ``"a@x, b@y"``.

    Returns:
        Stripped, non-empty entries.
    """
    return [a.strip() for a in (value or "").split(",") if a.strip()]


def split_plus(address: str) -> tuple[str, str | None]:
    """Split an address into base address and plus detail.

    Args:
        address: Address such as ``paperless+acme@example.com``.

    Returns:
        Lower-case ``("paperless@example.com", "acme")``; the detail is ``None`` without ``+``.
    """
    local, _, domain = address.lower().rpartition("@")
    base, sep, detail = local.partition("+")
    return f"{base}@{domain}", (detail if sep else None)


def plus_details(addresses: list[str], target: str | None) -> list[str]:
    """Extract the plus details (``local+detail@domain``) of the addresses.

    Args:
        addresses: Recipient addresses.
        target: Plain target address; when set, only its plus addresses count.

    Returns:
        Lower-case details in order of appearance, without duplicates.
    """
    out: list[str] = []
    for addr in addresses:
        base, detail = split_plus(addr)
        if not detail or (target and base != target.lower()):
            continue
        if detail not in out:
            out.append(detail)
    return out


def _full(pattern: str | None, value: str) -> bool:
    """Whole-value, case-insensitive match; ``None`` and ``*`` match everything.

    Args:
        pattern: Regex, wildcard or ``None``.
        value: Text.

    Returns:
        Whether the value matches.
    """
    return pattern is None or pattern == WILDCARD or re.fullmatch(pattern, value, re.I) is not None


def matched_details(match: RecipientMatch, addresses: list[str]) -> list[str | None]:
    """Extensions of all addresses that satisfy a recipient condition.

    Args:
        match: Condition with patterns on base address and detail.
        addresses: Recipient addresses.

    Returns:
        The detail of every matching address (``None`` for an address without ``+``).
    """
    out: list[str | None] = []
    for addr in addresses:
        base, detail = split_plus(addr)
        if _full(match.address, base) and _full(match.detail, detail or ""):
            out.append(detail)
    return out


def recipient_matches(match: RecipientMatch, addresses: list[str]) -> bool:
    """Check whether one address matches base address and extension of a recipient condition.

    Args:
        match: Condition with patterns on base address and detail.
        addresses: Recipient addresses.

    Returns:
        ``True`` when one address satisfies both patterns.
    """
    return bool(matched_details(match, addresses))


def norm_key(name: str) -> str:
    """Normalize a company name for plus details: lower case, no whitespace, dots or dashes.

    Args:
        name: Label or tag name.

    Returns:
        The comparison key.
    """
    return re.sub(r"[\s.\-]", "", name.lower())


def company_keys(ctx: Ctx) -> dict[str, str]:
    """Map normalized tag names and labels to company labels.

    Args:
        ctx: Resolved context.

    Returns:
        Key -> company label.
    """
    keys: dict[str, str] = {}
    for comp in ctx.companies.values():
        for name in (comp.tag_name, comp.label):
            keys[norm_key(name)] = comp.label
    return keys


def resolve_plus_detail(detail: str, keys: Mapping[str, str]) -> tuple[list[str], list[str], bool]:
    """Resolve a plus detail like ``acme.globex`` into company labels.

    The detail is split on ``.`` and ``-``; the longest run of consecutive tokens whose
    concatenation is a company key wins, so ``umbrella-corp`` still finds "UMBRELLA-CORP".

    Args:
        detail: Detail after the ``+``.
        keys: Output of :func:`company_keys`.

    Returns:
        Company labels in order (without duplicates), unknown tokens, and whether ``private``/``privat`` occurred.
    """
    tokens = [t for t in re.split(r"[.\-]", detail.lower()) if isinstance(t, str) and t]
    labels: list[str] = []
    unknown: list[str] = []
    private = False
    i = 0
    while i < len(tokens):
        for j in range(len(tokens), i, -1):
            label = keys.get("".join(tokens[i:j]))
            if label is not None:
                if label not in labels:
                    labels.append(label)
                i = j
                break
        else:
            if tokens[i] in PRIVATE_DETAILS:
                private = True
            else:
                unknown.append(tokens[i])
            i += 1
    return labels, unknown, private


def _search(pattern: str, value: str | None) -> bool:
    """Case-insensitive regex search; ``None`` never matches.

    Args:
        pattern: Regular expression.
        value: Text or ``None``.

    Returns:
        Whether the pattern occurs.
    """
    return value is not None and re.search(pattern, value, re.I) is not None


def _rule_matches(rule: OriginRule, doc: Doc, ctx: Ctx) -> bool:
    """Check all conditions of an origin rule.

    Args:
        rule: Origin rule.
        doc: Document.
        ctx: Resolved context.

    Returns:
        ``True`` when the rule has at least one condition and all hold.
    """
    names = {ctx.tag_names.get(t, "") for t in doc.tags}
    recipients = split_addresses(doc.fields.get(ctx.mail_to_field))
    checks: list[bool] = []
    if rule.match_tags_any is not None:
        checks.append(bool(names & set(rule.match_tags_any)))
    if rule.match_tags_all is not None:
        checks.append(set(rule.match_tags_all) <= names)
    if rule.match_owner is not None:
        checks.append(doc.owner is not None and ctx.user_names.get(doc.owner) == rule.match_owner)
    if rule.match_filename_regex is not None:
        checks.append(_search(rule.match_filename_regex, doc.filename or ""))
    if rule.match_correspondent is not None:
        corr = ctx.correspondent_names.get(doc.correspondent) if doc.correspondent is not None else None
        checks.append(corr == rule.match_correspondent)
    if rule.match_field is not None:
        checks.append(all(_search(rx, doc.fields.get(name)) for name, rx in rule.match_field.items()))
    if rule.match_mail_from is not None:
        checks.append(_search(rule.match_mail_from, doc.fields.get(ctx.mail_from_field)))
    if rule.match_mail_to is not None:
        to_rx = rule.match_mail_to
        checks.append(any(_search(to_rx, a) for a in recipients))
    if rule.match_mail_detail is not None:
        detail_rx = rule.match_mail_detail
        checks.append(any(_search(detail_rx, d) for d in plus_details(recipients, ctx.plus_address)))
    if rule.match_recipient is not None:
        checks.append(recipient_matches(rule.match_recipient, recipients))
    if rule.match_folder is not None:
        folder = doc.fields.get(ctx.folder_field)
        checks.append(folder is not None and _search(rule.match_folder, folder))
    return bool(checks) and all(checks)


def _apply_rule(rule: OriginRule, d: Decision, doc: Doc, ctx: Ctx) -> set[int]:
    """Write the effects of a matching origin rule into the decision.

    Args:
        rule: Matching rule.
        d: Decision to extend.
        doc: Document.
        ctx: Resolved context.

    Returns:
        Ids of the extra tags of the rule.
    """
    for label, fid, cur in (
        (rule.set_company, ctx.firma_field_id, doc.firma),
        (rule.set_company2, ctx.firma2_field_id, doc.firma2),
    ):
        if not label:
            continue
        opt = ctx.option_id.get(fid, {}).get(label)
        if opt is None:
            d.notes.append(f"rule '{rule.name}': option '{label}' unknown")
        elif cur is None:
            d.set_fields[fid] = opt
    if rule.set_owner is not None:
        uid = ctx.user_ids.get(rule.set_owner)
        if uid is None:
            d.notes.append(f"rule '{rule.name}': user '{rule.set_owner}' unknown")
        elif doc.owner != uid and (doc.owner is None or not rule.owner_only_if_unowned):
            d.set_owner = uid
    tag_ids = ctx.tag_ids
    extra: set[int] = set()
    for name in rule.add_tags:
        if name in tag_ids:
            extra.add(tag_ids[name])
        else:
            d.notes.append(f"rule '{rule.name}': tag '{name}' unknown")
    d.notes.append(f"rule '{rule.name}'")
    if rule.resolve_plus:
        recipients = split_addresses(doc.fields.get(ctx.mail_to_field))
        if rule.match_recipient is not None:
            details = [x for x in matched_details(rule.match_recipient, recipients) if x]
        else:
            details = plus_details(recipients, ctx.plus_address)
        firma = d.set_fields.get(ctx.firma_field_id, doc.firma)
        if details and firma is None:
            _apply_plus_detail(d, details[0], ctx, d.set_fields.get(ctx.firma2_field_id, doc.firma2))
    return extra


def folder_segment(folder: str | None) -> str | None:
    """First segment of an intake subfolder.

    Args:
        folder: Relative subfolder such as ``acme.globex/invoices``.

    Returns:
        ``acme.globex``; ``None`` for the root or no folder.
    """
    first = (folder or "").strip("/").split("/", 1)[0].strip()
    return first or None


def _apply_plus(d: Decision, doc: Doc, ctx: Ctx, firma2: str | None) -> None:
    """Apply the general plus rule (fallback after all rules) while the first company field is empty.

    Args:
        d: Decision to extend.
        doc: Document.
        ctx: Resolved context.
        firma2: Current option id of the second company field after the origin rules.
    """
    details = plus_details(split_addresses(doc.fields.get(ctx.mail_to_field)), ctx.plus_address)
    if not details:
        return
    if len(details) > 1:
        d.notes.append(f"plus: several details {details}, using '{details[0]}'")
    _apply_plus_detail(d, details[0], ctx, firma2)


def _apply_folder_segment(d: Decision, doc: Doc, ctx: Ctx, firma2: str | None) -> None:
    """Apply the folder segment rule (fallback after all rules) while the first company field is empty.

    Args:
        d: Decision to extend.
        doc: Document.
        ctx: Resolved context.
        firma2: Current option id of the second company field after the origin rules.
    """
    segment = folder_segment(doc.fields.get(ctx.folder_field))
    if segment is not None:
        _apply_plus_detail(d, segment, ctx, firma2, kind="folder")


def _apply_plus_detail(d: Decision, detail: str, ctx: Ctx, firma2: str | None, kind: str = "plus") -> None:
    """Resolve a plus detail or folder segment: first company -> first field, second -> second field (only when empty).

    Args:
        d: Decision to extend.
        detail: Extension after the ``+`` or first folder segment.
        ctx: Resolved context.
        firma2: Current option id of the second company field.
        kind: Prefix of the notes (``plus``, ``folder``).
    """
    labels, unknown, private = resolve_plus_detail(detail, company_keys(ctx))
    if unknown:
        d.notes.append(f"{kind} '{detail}': {', '.join(unknown)} unknown")
    if private and not labels:
        d.notes.append(f"{kind} '{detail}': private, no company")
    for fid, label in zip((ctx.firma_field_id, ctx.firma2_field_id), labels):
        opt = ctx.option_id.get(fid, {}).get(label)
        if opt is None:
            d.notes.append(f"{kind} '{detail}': option '{label}' unknown")
        elif fid == ctx.firma_field_id or firma2 is None:
            d.set_fields[fid] = opt
    if labels:
        d.notes.append(f"{kind} '{detail}': {' + '.join(labels)}")


def decide(doc: Doc, ctx: Ctx, apply_origin: bool = False) -> Decision:
    """Compute the changes for one document (pure, no I/O).

    Args:
        doc: Document.
        ctx: Resolved context.
        apply_origin: Apply mail routes, origin rules and the plus rule (new documents only).

    Returns:
        The decision; :attr:`Decision.noop` when nothing differs.
    """
    d = Decision(doc.id)
    extra_tags: set[int] = set()
    if apply_origin:
        for rule in ctx.origin_rules:
            if _rule_matches(rule, doc, ctx):
                extra_tags = _apply_rule(rule, d, doc, ctx)
                break
        if ctx.plus_enabled and d.set_fields.get(ctx.firma_field_id, doc.firma) is None:
            _apply_plus(d, doc, ctx, d.set_fields.get(ctx.firma2_field_id, doc.firma2))
        if ctx.folder_segment_enabled and d.set_fields.get(ctx.firma_field_id, doc.firma) is None:
            _apply_folder_segment(d, doc, ctx, d.set_fields.get(ctx.firma2_field_id, doc.firma2))
    firma = d.set_fields.get(ctx.firma_field_id, doc.firma)
    firma2 = d.set_fields.get(ctx.firma2_field_id, doc.firma2)

    comps: list[Company] = []
    for fid, opt in ((ctx.firma_field_id, firma), (ctx.firma2_field_id, firma2)):
        if opt is not None:
            lab = ctx.option_label.get(fid, {}).get(opt)
            comp = ctx.companies.get(lab) if lab is not None else None
            if comp is not None and comp.active:
                comps.append(comp)
    has_firma = firma is not None or firma2 is not None

    want_tags = {c.tag_id for c in comps if c.tag_id is not None}
    d.add_tags = (want_tags | extra_tags) - doc.tags
    d.remove_tags = (doc.tags & ctx.company_tag_ids) - want_tags
    if has_firma and ctx.private_tag_id is not None and ctx.private_tag_id in doc.tags:
        d.remove_tags.add(ctx.private_tag_id)

    want_groups = {c.group_id for c in comps if c.group_id is not None}
    if has_firma or ctx.strip_groups_without_firma:
        new = (doc.view_groups - ctx.company_group_ids) | want_groups
        if new != doc.view_groups:
            d.view_groups = new
            d.add_groups = new - doc.view_groups
            d.remove_groups = doc.view_groups - new
    return d


def fmt_decision(d: Decision, ctx: Ctx) -> str:
    """Format a decision as one log fragment.

    Args:
        d: Decision.
        ctx: Context for names.

    Returns:
        ``"no-op"`` or ``key=value`` parts.
    """

    def tn(i: int) -> str:
        """Tag name or id.

        Args:
            i: Tag id.

        Returns:
            Name if known, else the id.
        """
        return ctx.tag_names.get(i, str(i))

    parts: list[str] = []
    if d.set_fields:
        parts.append(
            "fields=" + ",".join(f"{f}:{ctx.option_label.get(f, {}).get(o, o)}" for f, o in d.set_fields.items())
        )
    if d.set_owner is not None:
        parts.append(f"owner={ctx.user_names.get(d.set_owner, d.set_owner)}")
    if d.add_tags:
        parts.append("tags+=" + ",".join(sorted(tn(i) for i in d.add_tags)))
    if d.remove_tags:
        parts.append("tags-=" + ",".join(sorted(tn(i) for i in d.remove_tags)))
    if d.add_groups:
        parts.append("groups+=" + ",".join(map(str, sorted(d.add_groups))))
    if d.remove_groups:
        parts.append("groups-=" + ",".join(map(str, sorted(d.remove_groups))))
    return " ".join(parts) or "no-op"


def _select_value(value: CustomFieldValue) -> str | None:
    """Option id of a select field value.

    Args:
        value: Raw custom field value.

    Returns:
        The option id, ``None`` for an empty field.
    """
    if value is None or value == "" or isinstance(value, list):
        return None
    return str(value)


def normalize(raw: DocumentObject, ctx: Ctx) -> Doc:
    """Reduce an API document to :class:`Doc`.

    Args:
        raw: Document from the API.
        ctx: Resolved context.

    Returns:
        The document for :func:`decide`.
    """
    cf = {c.field: c.value for c in raw.custom_fields}
    named = {
        ctx.field_names[k]: (",".join(map(str, v)) if isinstance(v, list) else str(v))
        for k, v in cf.items()
        if k in ctx.field_names and v is not None
    }
    view = raw.permissions.view if raw.permissions else PermissionSet()
    return Doc(
        id=raw.id,
        tags=set(raw.tags),
        owner=raw.owner,
        firma=_select_value(cf.get(ctx.firma_field_id)),
        firma2=_select_value(cf.get(ctx.firma2_field_id)),
        view_groups=set(view.groups),
        added=raw.added,
        filename=raw.original_file_name or "",
        correspondent=raw.correspondent,
        fields=named,
    )


def _select_options(f: CustomFieldObject) -> tuple[dict[str, str], dict[str, str]]:
    """Option maps of a select field.

    Args:
        f: Custom field definition.

    Returns:
        ``({option id: label}, {label: option id})``.
    """
    opts = (f.extra_data.select_options if f.extra_data else None) or []
    return {o.id: o.label for o in opts}, {o.label: o.id for o in opts}


def resolve(api: Api, cfg: HookConfig) -> Ctx:
    """Resolve all names of the configuration against Paperless.

    Args:
        api: Paperless client.
        cfg: Configuration.

    Returns:
        The context.

    Raises:
        PaperlessError: A company field does not exist or a request failed.
    """
    fields = {f.name: f for f in api.get_all("custom_fields/", CustomFieldObject)}
    fn, fn2 = cfg.fields.company, cfg.fields.company2
    for n in (fn, fn2):
        if n not in fields:
            raise PaperlessError(f"custom field '{n}' does not exist")
    rules = cfg.rules
    ctx = Ctx(
        firma_field_id=fields[fn].id,
        firma2_field_id=fields[fn2].id,
        field_names={f.id: name for name, f in fields.items()},
        field_ids={name: f.id for name, f in fields.items()},
        mail_from_field=cfg.mail.fields.sender,
        mail_to_field=cfg.mail.fields.recipients,
        plus_enabled=cfg.mail.plus.enabled,
        plus_address=cfg.mail.plus.address or None,
        folder_field=cfg.folder.field,
        folder_segment_enabled=cfg.folder.segment_rule,
        origin_rules=rules,
        strip_groups_without_firma=cfg.behavior.strip_groups_without_company,
    )
    for name in (fn, fn2):
        ctx.option_label[fields[name].id], ctx.option_id[fields[name].id] = _select_options(fields[name])
    tags = {t.name: t.id for t in api.get_all("tags/", NamedObject)}
    ctx.tag_names = {v: k for k, v in tags.items()}
    groups = {g.name: g.id for g in api.get_all("groups/", NamedObject)}
    for c in cfg.companies:
        comp = Company(c.label, c.group, c.tag, groups.get(c.group), tags.get(c.tag))
        if not comp.active:
            logger.warning(
                f"company '{comp.label}' inactive: group '{comp.group_name}' ({comp.group_id}) / "
                f"tag '{comp.tag_name}' ({comp.tag_id}) not found"
            )
        if comp.label not in ctx.option_id[ctx.firma_field_id]:
            logger.warning(f"company '{comp.label}' is no option of field '{fn}'")
        ctx.companies[comp.label] = comp
    ctx.private_tag_id = tags.get(cfg.tags.private)
    if any(r.match_owner is not None or r.set_owner is not None for r in rules):
        users = list(api.get_all("users/", UserObject))
        ctx.user_names = {u.id: u.username for u in users}
        ctx.user_ids = {u.username: u.id for u in users}
    if any(r.match_correspondent is not None for r in rules):
        ctx.correspondent_names = {c.id: c.name for c in api.get_all("correspondents/", NamedObject)}
    return ctx


@dataclass
class SweepStats:
    """Counters of one sweep.

    Attributes:
        docs: Documents read.
        changed: Documents with changes.
        errors: Documents that failed.
        hits: Change kind (``tags_add``, ``tags_remove``, ``groups_add``, ``groups_remove``, ``fields``,
            ``owner``) -> number of documents.
        examples: Change kind -> document ids.
    """

    docs: int = 0
    changed: int = 0
    errors: int = 0
    hits: dict[str, int] = field(default_factory=dict)
    examples: dict[str, list[int]] = field(default_factory=dict)

    def count(self, d: Decision) -> None:
        """Count one non-empty decision.

        Args:
            d: Decision.
        """
        self.changed += 1
        kinds = {
            "tags_add": bool(d.add_tags),
            "tags_remove": bool(d.remove_tags),
            "groups_add": bool(d.add_groups),
            "groups_remove": bool(d.remove_groups),
            "fields": bool(d.set_fields),
            "owner": d.set_owner is not None,
        }
        for kind, hit in kinds.items():
            if hit:
                self.hits[kind] = self.hits.get(kind, 0) + 1
                self.examples.setdefault(kind, []).append(d.doc_id)

    def summary(self) -> dict[str, int]:
        """Counters without examples.

        Returns:
            Counter name -> value.
        """
        return {"docs": self.docs, "changed": self.changed, "errors": self.errors, **self.hits}


class Hook:
    """Applies decisions to Paperless; one lock serializes webhooks, mail uploads and sweep writes.

    Args:
        api: Paperless client.
        cfg: Configuration, a mapping is validated into :class:`HookConfig`.
        dry_run: Only log what would change.
    """

    def __init__(self, api: Api, cfg: HookConfig | Mapping[str, object], dry_run: bool = False) -> None:
        self.api = api
        self.cfg = cfg if isinstance(cfg, HookConfig) else HookConfig.model_validate(dict(cfg))
        self.dry_run = dry_run
        self.lock = threading.Lock()
        self.ctx: Ctx | None = None
        self.ctx_time = 0.0

    def get_ctx(self, force: bool = False) -> Ctx:
        """Return the cached context, resolving it again after the TTL.

        Args:
            force: Resolve even if the cache is fresh.

        Returns:
            The context.
        """
        if force or self.ctx is None or time.time() - self.ctx_time > CTX_TTL_SECONDS:
            self.ctx = resolve(self.api, self.cfg)
            self.ctx_time = time.time()
        return self.ctx

    def fetch(self, doc_id: int) -> DocumentObject:
        """Read one document with full permissions.

        Args:
            doc_id: Document id.

        Returns:
            The document.
        """
        return self.api.get(f"documents/{doc_id}/", DocumentObject, {"full_perms": "true", "fields": DOC_FIELDS})

    def apply(self, d: Decision, ctx: Ctx, source: str) -> None:
        """Write a decision (or log it in dry-run mode).

        Args:
            d: Decision.
            ctx: Context for names.
            source: Trigger for the log line.

        Raises:
            PaperlessError: A request failed.
        """
        line = fmt_decision(d, ctx)
        notes = (" | " + "; ".join(d.notes)) if d.notes else ""
        if d.noop:
            logger.debug(f"doc={d.doc_id} source={source} no-op{notes}")
            return
        if self.dry_run:
            logger.info(f"doc={d.doc_id} source={source} DRY-RUN {line}{notes}")
            return
        if d.set_fields:
            self.api.bulk_edit(
                BulkEdit(
                    documents=[d.doc_id],
                    method="modify_custom_fields",
                    parameters=ModifyCustomFields(add_custom_fields={str(k): v for k, v in d.set_fields.items()}),
                )
            )
        if d.add_tags or d.remove_tags:
            self.api.bulk_edit(
                BulkEdit(
                    documents=[d.doc_id],
                    method="modify_tags",
                    parameters=ModifyTags(add_tags=sorted(d.add_tags), remove_tags=sorted(d.remove_tags)),
                )
            )
        patch = DocumentPatch(owner=d.set_owner)
        if d.view_groups is not None:
            # set_permissions replaces everything: change.* and view.users are re-read and sent along.
            cur = self.api.get(
                f"documents/{d.doc_id}/", DocumentObject, {"full_perms": "true", "fields": "id,permissions"}
            )
            perms = cur.permissions or Permissions()
            patch.set_permissions = Permissions(
                view=PermissionSet(users=perms.view.users, groups=sorted(d.view_groups)),
                change=perms.change,
            )
        if patch.owner is not None or patch.set_permissions is not None:
            self.api.req("PATCH", f"documents/{d.doc_id}/", body=patch)
        logger.info(f"doc={d.doc_id} source={source} applied {line}{notes}")

    def process_doc(self, doc_id: int, source: str, origin: bool) -> Decision:
        """Decide and apply for one document.

        Args:
            doc_id: Document id.
            source: Trigger for the log line (``added``, ``updated``, ``mail``).
            origin: Apply mail routes, origin rules and the plus rule.

        Returns:
            The applied decision.
        """
        with self.lock:
            ctx = self.get_ctx()
            d = decide(normalize(self.fetch(doc_id), ctx), ctx, apply_origin=origin)
            self.apply(d, ctx, source)
            return d

    def sweep(self, since: datetime | None, origin_window: timedelta = timedelta(hours=24)) -> SweepStats:
        """Check all documents, or those modified after ``since``.

        Args:
            since: Lower bound for ``modified``; ``None`` for a full sweep.
            origin_window: Documents added within this window get origin rules.

        Returns:
            Counters.
        """
        stats = SweepStats()
        with self.lock:
            ctx = self.get_ctx(force=True)
        params: dict[str, str | int] = {"full_perms": "true", "fields": DOC_FIELDS, "ordering": "id"}
        if since is not None:
            params["modified__gt"] = since.isoformat()
        now = datetime.now(timezone.utc)
        for raw in self.api.get_all("documents/", DocumentObject, params):
            stats.docs += 1
            try:
                doc = normalize(raw, ctx)
                origin = bool(doc.added and now - doc.added <= origin_window)
                d = decide(doc, ctx, apply_origin=origin)
                if d.noop:
                    continue
                stats.count(d)
                with self.lock:  # lock per document only, otherwise webhooks wait for minutes
                    self.apply(d, ctx, "sweep")
            except Exception as e:
                stats.errors += 1
                logger.error(f"doc={raw.id} sweep error: {e}")
        return stats


def sweep_loop(hook: Hook, interval: int, buffer: int, stop: threading.Event) -> None:
    """Sweep once fully, then incrementally every ``interval`` seconds until ``stop`` is set.

    Args:
        hook: Hook instance.
        interval: Pause between sweeps in seconds.
        buffer: Overlap subtracted from the last run.
        stop: Stop signal.
    """
    last: datetime | None = None
    while not stop.is_set():
        started = datetime.now(timezone.utc)
        try:
            st = hook.sweep(None if last is None else last - timedelta(seconds=buffer))
            kind = "full" if last is None else "incremental"
            logger.info(f"sweep {kind}: {st.summary()}")
            last = started
        except Exception as e:
            logger.error(f"sweep failed: {e}")
        stop.wait(interval)
