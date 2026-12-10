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
from collections.abc import Callable, Mapping
from typing import Any
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from loguru import logger as glogger
from pydantic import BaseModel, ConfigDict, Field

from somestuff.paperlessstuff.api import (
    Api,
    BulkEdit,
    CustomFieldObject,
    CustomFieldValue,
    DocumentId,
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
from somestuff.paperlessstuff.config import WILDCARD, HookConfig, OriginRule, RecipientMatch, SetMode

__all__ = [
    "Api",
    "Company",
    "Ctx",
    "Decision",
    "DecisionEvent",
    "DecisionListener",
    "Doc",
    "Hook",
    "PaperlessError",
    "SweepStats",
    "TraceStep",
    "company_keys",
    "decide",
    "format_trace",
    "folder_segment",
    "guessed_source_tags",
    "plus_details",
    "recipient_matches",
    "resolve_plus_detail",
    "split_addresses",
    "sweep_loop",
]

logger = glogger.bind(classname="hook")

DOC_FIELDS = "id,tags,owner,custom_fields,permissions,added,modified,original_file_name,correspondent"
CTX_TTL_SECONDS = 300
VISIBLE_RETRY_DELAYS = (0.5, 1.0, 2.0, 4.0)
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
        group_ids: Group name -> id.
        user_names: User id -> username.
        user_ids: Username -> user id.
        correspondent_names: Correspondent id -> name.
        origin_rules: Mail routes and origin rules in evaluation order.
        strip_groups_without_firma: Remove company groups without a company as well.
        field_names: Custom field id -> name.
        field_ids: Custom field name -> id.
        mail_from_field: Name of the mail sender field.
        mail_to_field: Name of the mail recipients field.
        plus_mode: Plus rule fallback: ``off``, ``set`` or ``set_ifempty``.
        plus_address: Plain target address of the plus rule.
        folder_field: Name of the intake subfolder field.
        folder_segment_mode: Folder segment fallback: ``off``, ``set`` or ``set_ifempty``.
        strip_guessed_source: Remove origin tags guessed by paperless-gpt.
        source_tag_ids: Ids of the origin tags.
        guess_marker_name: Name of the tag paperless-gpt adds together with its suggestions.
    """

    model_config = ConfigDict(validate_assignment=True, arbitrary_types_allowed=True)

    firma_field_id: int
    firma2_field_id: int
    option_label: dict[int, dict[str, str]] = Field(default_factory=dict)
    option_id: dict[int, dict[str, str]] = Field(default_factory=dict)
    companies: dict[str, Company] = Field(default_factory=dict)
    private_tag_id: int | None = None
    tag_names: dict[int, str] = Field(default_factory=dict)
    group_ids: dict[str, int] = Field(default_factory=dict)
    user_names: dict[int, str] = Field(default_factory=dict)
    user_ids: dict[str, int] = Field(default_factory=dict)
    correspondent_names: dict[int, str] = Field(default_factory=dict)
    origin_rules: list[OriginRule] = Field(default_factory=list)
    strip_groups_without_firma: bool = False
    field_names: dict[int, str] = Field(default_factory=dict)
    field_ids: dict[str, int] = Field(default_factory=dict)
    mail_from_field: str = "Mail Sender"
    mail_to_field: str = "Mail Recipients"
    plus_mode: SetMode = "off"
    plus_address: str | None = None
    folder_field: str = "Intake Folder"
    folder_segment_mode: SetMode = "off"
    strip_guessed_source: bool = False
    source_tag_ids: set[int] = Field(default_factory=set)
    guess_marker_name: str = "paperless-gpt-auto-complete"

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
        guessed_source_tags: Origin tag ids that only paperless-gpt added, from the document history.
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
    guessed_source_tags: set[int] = field(default_factory=set)


@dataclass(frozen=True)
class TraceStep:
    """One step of the rule evaluation, for :func:`format_trace` and ``on_decision`` plugins.

    Attributes:
        rule: Rule name, ``plus`` or ``folder``.
        step: ``condition``, ``match``, ``effect``, ``end_rules`` or ``fallback``.
        what: What was checked or set, with the compared value.
        result: Outcome, e.g. ``true``, ``no match``, ``set``, ``overwrote 'X'``, ``kept 'X' (not empty)``.
    """

    rule: str
    step: str
    what: str
    result: str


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
        trace: Step-by-step record of the rule evaluation.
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
    trace: list[TraceStep] = field(default_factory=list)

    def step(self, rule: str, step: str, what: str, result: str) -> None:
        """Append one trace step.

        Args:
            rule: Rule name, ``plus`` or ``folder``.
            step: Step kind.
            what: What was checked or set.
            result: Outcome.
        """
        self.trace.append(TraceStep(rule, step, what, result))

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


def _rule_checks(rule: OriginRule, doc: Doc, ctx: Ctx) -> list[tuple[str, bool]]:
    """Evaluate every condition of a rule.

    Args:
        rule: Rule.
        doc: Document.
        ctx: Resolved context.

    Returns:
        One ``(description with the compared value, result)`` per condition, in a fixed order.
    """
    names = {ctx.tag_names.get(t, "") for t in doc.tags}
    recipients = split_addresses(doc.fields.get(ctx.mail_to_field))
    sender = doc.fields.get(ctx.mail_from_field)
    folder = doc.fields.get(ctx.folder_field)
    checks: list[tuple[str, bool]] = []
    if rule.match_tags_any is not None:
        checks.append(
            (f"match_tags_any {rule.match_tags_any} on tags {sorted(names)}", bool(names & set(rule.match_tags_any)))
        )
    if rule.match_tags_all is not None:
        checks.append(
            (f"match_tags_all {rule.match_tags_all} on tags {sorted(names)}", set(rule.match_tags_all) <= names)
        )
    if rule.match_owner is not None:
        owner = ctx.user_names.get(doc.owner) if doc.owner is not None else None
        checks.append((f"match_owner '{rule.match_owner}' on owner '{owner}'", owner == rule.match_owner))
    if rule.match_filename_regex is not None:
        pattern = rule.match_filename_regex
        checks.append((f"match_filename_regex '{pattern}' on '{doc.filename}'", _search(pattern, doc.filename or "")))
    if rule.match_correspondent is not None:
        corr = ctx.correspondent_names.get(doc.correspondent) if doc.correspondent is not None else None
        checks.append(
            (f"match_correspondent '{rule.match_correspondent}' on '{corr}'", corr == rule.match_correspondent)
        )
    if rule.match_field is not None:
        for name, rx in rule.match_field.items():
            checks.append(
                (f"match_field '{name}' '{rx}' on '{doc.fields.get(name)}'", _search(rx, doc.fields.get(name)))
            )
    if rule.match_mail_from is not None:
        checks.append(
            (f"match_mail_from '{rule.match_mail_from}' on '{sender}'", _search(rule.match_mail_from, sender))
        )
    if rule.match_mail_to is not None:
        to_rx = rule.match_mail_to
        checks.append((f"match_mail_to '{to_rx}' on {recipients}", any(_search(to_rx, a) for a in recipients)))
    if rule.match_mail_detail is not None:
        detail_rx = rule.match_mail_detail
        details = plus_details(recipients, ctx.plus_address)
        checks.append((f"match_mail_detail '{detail_rx}' on {details}", any(_search(detail_rx, x) for x in details)))
    if rule.match_recipient is not None:
        m = rule.match_recipient
        checks.append(
            (
                f"match_recipient address '{m.address}' detail '{WILDCARD if m.detail is None else m.detail}' on {recipients}",
                recipient_matches(m, recipients),
            )
        )
    if rule.match_folder is not None:
        ok = folder is not None and _search(rule.match_folder, folder)
        checks.append((f"match_folder '{rule.match_folder}' on '{folder}'", ok))
    return checks


def _set_company(
    d: Decision, ctx: Ctx, rule: str, what: str, fid: int, label: str, doc_value: str | None, always: bool
) -> None:
    """Apply one company field effect and trace its outcome.

    Args:
        d: Decision to extend.
        ctx: Resolved context.
        rule: Rule name for notes and trace.
        what: Effect description, e.g. ``set_company 'ACME'``.
        fid: Company field id.
        label: Company label to set.
        doc_value: Option id the document has now.
        always: ``set`` (overwrite); otherwise ``set_ifempty``.
    """
    labels = ctx.option_label.get(fid, {})
    opt = ctx.option_id.get(fid, {}).get(label)
    current = d.set_fields.get(fid, doc_value)
    if opt is None:
        d.notes.append(f"{rule}: option '{label}' unknown")
        d.step(rule, "effect", what, "option unknown")
    elif not always and current is not None:
        d.step(rule, "effect", what, f"kept '{labels.get(current, current)}' (not empty)")
    elif current == opt:
        d.step(rule, "effect", what, "unchanged")
    else:
        result = "set" if current is None else f"overwrote '{labels.get(current, current)}'"
        if opt == doc_value:
            d.set_fields.pop(fid, None)
        else:
            d.set_fields[fid] = opt
        d.step(rule, "effect", what, result)


def _apply_plus_detail(d: Decision, ctx: Ctx, doc: Doc, rule: str, detail: str, always: bool) -> None:
    """Resolve a plus detail or folder segment into companies and set them in order.

    Args:
        d: Decision to extend.
        ctx: Resolved context.
        doc: Document.
        rule: Rule name, ``plus`` or ``folder``.
        detail: Extension after the ``+`` or first folder segment.
        always: ``set`` (overwrite); otherwise ``set_ifempty``.
    """
    labels, unknown, private = resolve_plus_detail(detail, company_keys(ctx))
    d.step(rule, "effect", f"resolve '{detail}'", f"{labels}" + (f", unknown {unknown}" if unknown else ""))
    if unknown:
        d.notes.append(f"{rule} '{detail}': {', '.join(unknown)} unknown")
    if private and not labels:
        d.notes.append(f"{rule} '{detail}': private, no company")
    verb = "set" if always else "set_ifempty"
    fields = ((ctx.firma_field_id, "company", doc.firma), (ctx.firma2_field_id, "company2", doc.firma2))
    for (fid, name, doc_value), label in zip(fields, labels):
        _set_company(d, ctx, rule, f"{verb}_{name} '{label}'", fid, label, doc_value, always)
    if labels:
        d.notes.append(f"{rule} '{detail}': {' + '.join(labels)}")


def _apply_rule(rule: OriginRule, d: Decision, doc: Doc, ctx: Ctx, ifempty_only: bool) -> tuple[set[int], set[int]]:
    """Write the effects of a matching rule into the decision and trace them.

    Args:
        rule: Matching rule.
        d: Decision to extend.
        doc: Document.
        ctx: Resolved context.
        ifempty_only: Treat every ``set_*`` like ``set_ifempty_*`` (sweep with ``rules_mode = "set_ifempty"``).

    Returns:
        Ids of the extra tags and of the extra view groups of the rule.
    """
    src = f"rule '{rule.name}'"
    for always, ifempty, fid, doc_value, name in (
        (rule.set_company, rule.set_ifempty_company, ctx.firma_field_id, doc.firma, "company"),
        (rule.set_company2, rule.set_ifempty_company2, ctx.firma2_field_id, doc.firma2, "company2"),
    ):
        label = always if always is not None else ifempty
        if label is None:
            continue
        overwrite = always is not None and not ifempty_only
        what = f"{'set' if always is not None else 'set_ifempty'}_{name} '{label}'"
        _set_company(
            d,
            ctx,
            src,
            what + (" (sweep: as set_ifempty)" if always and ifempty_only else ""),
            fid,
            label,
            doc_value,
            overwrite,
        )
    owner = rule.set_owner if rule.set_owner is not None else rule.set_ifempty_owner
    if owner is not None:
        what = f"{'set_owner' if rule.set_owner is not None else 'set_ifempty_owner'} '{owner}'"
        uid = ctx.user_ids.get(owner)
        current = d.set_owner if d.set_owner is not None else doc.owner
        current_name = ctx.user_names.get(current, str(current)) if current is not None else None
        if uid is None:
            d.notes.append(f"{src}: user '{owner}' unknown")
            d.step(src, "effect", what, "user unknown")
        elif not (rule.set_owner is not None and not ifempty_only) and current is not None:
            d.step(src, "effect", what, f"kept '{current_name}' (not empty)")
        elif current == uid:
            d.step(src, "effect", what, "unchanged")
        else:
            d.set_owner = None if uid == doc.owner else uid
            d.step(src, "effect", what, "set" if current is None else f"overwrote '{current_name}'")
    if rule.set_from_plus or rule.set_ifempty_from_plus:
        recipients = split_addresses(doc.fields.get(ctx.mail_to_field))
        if rule.match_recipient is not None:
            details = [x for x in matched_details(rule.match_recipient, recipients) if x]
        else:
            details = plus_details(recipients, ctx.plus_address)
        if details:
            _apply_plus_detail(d, ctx, doc, src, details[0], rule.set_from_plus and not ifempty_only)
        else:
            d.notes.append(f"{src}: no plus extension")
            d.step(
                src, "effect", "set_from_plus" if rule.set_from_plus else "set_ifempty_from_plus", "no plus extension"
            )
    tag_ids = ctx.tag_ids
    tags: set[int] = set()
    for name in rule.add_tags:
        if name in tag_ids:
            tags.add(tag_ids[name])
            d.step(src, "effect", f"add_tags '{name}'", "added" if tag_ids[name] not in doc.tags else "already set")
        else:
            d.notes.append(f"{src}: tag '{name}' unknown")
            d.step(src, "effect", f"add_tags '{name}'", "tag unknown")
    groups: set[int] = set()
    for name in rule.add_groups:
        if name in ctx.group_ids:
            groups.add(ctx.group_ids[name])
            gid = ctx.group_ids[name]
            d.step(src, "effect", f"add_groups '{name}'", "added" if gid not in doc.view_groups else "already set")
        else:
            d.notes.append(f"{src}: group '{name}' unknown")
            d.step(src, "effect", f"add_groups '{name}'", "group unknown")
    d.notes.append(src)
    return tags, groups


def folder_segment(folder: str | None) -> str | None:
    """First segment of an intake subfolder.

    Args:
        folder: Relative subfolder such as ``acme.globex/invoices``.

    Returns:
        ``acme.globex``; ``None`` for the root or no folder.
    """
    first = (folder or "").strip("/").split("/", 1)[0].strip()
    return first or None


def _apply_fallbacks(d: Decision, doc: Doc, ctx: Ctx, ifempty_only: bool) -> None:
    """Plus rule (``[mail.plus] mode``) and folder segment rule (``[folder] segment_mode``), in that order.

    Args:
        d: Decision to extend.
        doc: Document.
        ctx: Resolved context.
        ifempty_only: Treat ``set`` like ``set_ifempty``.
    """
    if ctx.plus_mode == "off":
        d.step("plus", "fallback", "mode off", "skipped")
    else:
        details = plus_details(split_addresses(doc.fields.get(ctx.mail_to_field)), ctx.plus_address)
        d.step(
            "plus", "fallback", f"mode {ctx.plus_mode}, details {details}", "run" if details else "no plus extension"
        )
        if len(details) > 1:
            d.notes.append(f"plus: several details {details}, using '{details[0]}'")
        if details:
            _apply_plus_detail(d, ctx, doc, "plus", details[0], ctx.plus_mode == "set" and not ifempty_only)
    if ctx.folder_segment_mode == "off":
        d.step("folder", "fallback", "segment_mode off", "skipped")
    else:
        segment = folder_segment(doc.fields.get(ctx.folder_field))
        d.step(
            "folder",
            "fallback",
            f"segment_mode {ctx.folder_segment_mode}, segment '{segment}'",
            "run" if segment else "no subfolder",
        )
        if segment is not None:
            always = ctx.folder_segment_mode == "set" and not ifempty_only
            _apply_plus_detail(d, ctx, doc, "folder", segment, always)


def decide(doc: Doc, ctx: Ctx, apply_origin: bool = False, ifempty_only: bool = False) -> Decision:
    """Compute the changes for one document (pure, no I/O); :attr:`Decision.trace` records each rule step.

    Rules run top-down; a matching rule with ``end_rules = true`` ends the chain, including the plus
    and folder segment fallbacks at its end.

    Args:
        doc: Document.
        ctx: Resolved context.
        apply_origin: Apply mail routes, origin rules and the fallbacks (new documents only).
        ifempty_only: Treat every ``set`` like ``set_ifempty`` (sweep catch-up).

    Returns:
        The decision; :attr:`Decision.noop` when nothing differs.
    """
    d = Decision(doc.id)
    extra_tags: set[int] = set()
    extra_groups: set[int] = set()
    if apply_origin:
        ended = False
        for rule in ctx.origin_rules:
            src = f"rule '{rule.name}'"
            checks = _rule_checks(rule, doc, ctx)
            for what, ok in checks:
                d.step(src, "condition", what, "true" if ok else "false")
            if not checks or not all(ok for _what, ok in checks):
                d.step(src, "match", "", "no conditions" if not checks else "no match")
                continue
            d.step(src, "match", "", "match")
            tags, groups = _apply_rule(rule, d, doc, ctx, ifempty_only)
            extra_tags |= tags
            extra_groups |= groups
            d.step(src, "end_rules", str(rule.end_rules).lower(), "stop" if rule.end_rules else "continue")
            if rule.end_rules:
                ended = True
                break
        if ended:
            d.step("plus", "fallback", "", "skipped: chain ended")
            d.step("folder", "fallback", "", "skipped: chain ended")
        else:
            _apply_fallbacks(d, doc, ctx, ifempty_only)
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
    if ctx.strip_guessed_source:
        guessed = (doc.tags & doc.guessed_source_tags & ctx.source_tag_ids) - extra_tags
        if guessed:
            d.remove_tags |= guessed
            d.notes.append(
                "origin tag guessed by paperless-gpt: "
                + ",".join(sorted(ctx.tag_names.get(i, str(i)) for i in guessed))
            )

    want_groups = {c.group_id for c in comps if c.group_id is not None}
    new = set(doc.view_groups)
    if has_firma or ctx.strip_groups_without_firma:
        new = (new - ctx.company_group_ids) | want_groups
    new |= extra_groups
    if new != doc.view_groups:
        d.view_groups = new
        d.add_groups = new - doc.view_groups
        d.remove_groups = doc.view_groups - new
    return d


def format_trace(trace: list[TraceStep]) -> list[str]:
    """Render a trace as log lines.

    Args:
        trace: Steps of :attr:`Decision.trace`.

    Returns:
        One line per step: ``<rule> | <step> <what> -> <result>``.
    """
    return [f"{t.rule} | {t.step}{' ' + t.what if t.what else ''} -> {t.result}" for t in trace]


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


def guessed_source_tags(history: list[Any], ctx: Ctx) -> set[int]:
    """Origin tags that paperless-gpt added and nobody else, from ``documents/<id>/history/``.

    paperless-gpt adds its suggested tags in one change together with :attr:`Ctx.guess_marker_name`.
    Any other addition (upload, UI, bulk edit) makes the tag legitimate.

    Args:
        history: Entries of the history endpoint.
        ctx: Resolved context.

    Returns:
        Origin tag ids added only in marker changes.
    """
    ids = ctx.tag_ids
    guessed: set[int] = set()
    legit: set[int] = set()
    for entry in history:
        change = (entry.get("changes") or {}).get("tags") if isinstance(entry, dict) else None
        if isinstance(change, dict) and change.get("operation") == "add":
            names = [str(n) for n in change.get("objects") or []]
            added = {ids[n] for n in names if n in ids} & ctx.source_tag_ids
            (guessed if ctx.guess_marker_name in names else legit).update(added)
        elif isinstance(change, list) and len(change) == 2:
            before, after = ({int(i) for i in part or []} for part in change)
            legit |= (after - before) & ctx.source_tag_ids
    return guessed - legit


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
        plus_mode=cfg.mail.plus.mode,
        plus_address=cfg.mail.plus.address or None,
        folder_field=cfg.folder.field,
        folder_segment_mode=cfg.folder.segment_mode,
        origin_rules=rules,
        strip_groups_without_firma=cfg.behavior.strip_groups_without_company,
    )
    for name in (fn, fn2):
        ctx.option_label[fields[name].id], ctx.option_id[fields[name].id] = _select_options(fields[name])
    tags = {t.name: t.id for t in api.get_all("tags/", NamedObject)}
    ctx.tag_names = {v: k for k, v in tags.items()}
    groups = {g.name: g.id for g in api.get_all("groups/", NamedObject)}
    ctx.group_ids = groups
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
    st = cfg.source_tags
    ctx.strip_guessed_source = st.strip_guessed
    ctx.source_tag_ids = {tags[n] for n in st.tags if n in tags}
    ctx.guess_marker_name = st.guess_marker
    for n in st.tags:
        if n not in tags:
            logger.warning(f"origin tag '{n}' does not exist")
    if any(r.match_owner is not None or r.set_owner is not None or r.set_ifempty_owner is not None for r in rules):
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


@dataclass(frozen=True)
class DecisionEvent:
    """A decision after it was applied (or logged in dry-run mode), for ``on_decision`` plugins.

    Attributes:
        source: ``added``, ``updated``, ``mail``, ``folder`` or ``sweep``.
        doc_id: Document id.
        document: Document as read before the decision.
        decision: The decision including :attr:`Decision.trace`.
        rules_applied: Rules and fallbacks were evaluated (``False`` for ``updated`` and old documents in the sweep).
        dry_run: The hook runs in dry-run mode.
        api: Paperless client with the hook's token.
    """

    source: str
    doc_id: int
    document: DocumentObject
    decision: Decision
    rules_applied: bool
    dry_run: bool
    api: Api


type DecisionListener = Callable[[DecisionEvent], object]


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
        self.decision_listener: DecisionListener | None = None

    def notify(self, source: str, raw: DocumentObject, d: Decision, rules_applied: bool) -> None:
        """Pass a decision to the listener when rules ran or something changed; errors are only logged.

        Args:
            source: Trigger.
            raw: Document as read before the decision.
            d: Applied decision.
            rules_applied: Rules were evaluated.
        """
        if self.decision_listener is None or not (rules_applied or not d.noop):
            return
        try:
            self.decision_listener(DecisionEvent(source, d.doc_id, raw, d, rules_applied, self.dry_run, self.api))
        except Exception as e:
            logger.error(f"doc={d.doc_id} source={source} decision listener failed: {type(e).__name__}: {e}")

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

    def wait_until_visible(self, doc_id: int) -> None:
        """Wait until a new document can be read; the "added" webhook may arrive before its commit.

        A 404 is retried after each of ``VISIBLE_RETRY_DELAYS`` seconds, other errors are raised at once.

        Args:
            doc_id: Document id.

        Raises:
            PaperlessError: Still 404 after the last pause, or another request error.
        """
        for pause in (*VISIBLE_RETRY_DELAYS, None):
            try:
                self.api.get(f"documents/{doc_id}/", DocumentId, {"fields": "id"})
                return
            except PaperlessError as e:
                if e.status != 404 or pause is None:
                    raise
            logger.debug(f"doc={doc_id} not visible yet, retry in {pause}s")
            time.sleep(pause)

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

    def load_guessed_source_tags(self, doc: Doc, ctx: Ctx, min_tags: int = 1) -> None:
        """Fill :attr:`Doc.guessed_source_tags` from the history when the document carries origin tags.

        Args:
            doc: Document, changed in place.
            ctx: Resolved context.
            min_tags: Read the history only with at least this many origin tags.
        """
        if not ctx.strip_guessed_source or len(doc.tags & ctx.source_tag_ids) < min_tags:
            return
        try:
            history = self.api.req("GET", f"documents/{doc.id}/history/")
        except PaperlessError as e:
            logger.warning(f"doc={doc.id} history not readable, origin tags kept: {e}")
            return
        doc.guessed_source_tags = guessed_source_tags(history if isinstance(history, list) else [], ctx)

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
            raw = self.fetch(doc_id)
            doc = normalize(raw, ctx)
            self.load_guessed_source_tags(doc, ctx)
            d = decide(doc, ctx, apply_origin=origin)
            self.apply(d, ctx, source)
        self.notify(source, raw, d, origin)
        return d

    def sweep(self, since: datetime | None) -> SweepStats:
        """Check all documents, or those modified after ``since``.

        Documents added within ``[sweep] rules_window_hours`` also get the rules, as ``[sweep] rules_mode`` says.

        Args:
            since: Lower bound for ``modified``; ``None`` for a full sweep.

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
        mode = self.cfg.sweep.rules_mode
        window = timedelta(hours=self.cfg.sweep.rules_window_hours)
        for raw in self.api.get_all("documents/", DocumentObject, params):
            stats.docs += 1
            try:
                doc = normalize(raw, ctx)
                self.load_guessed_source_tags(doc, ctx, min_tags=2)
                origin = mode != "off" and bool(doc.added and now - doc.added <= window)
                d = decide(doc, ctx, apply_origin=origin, ifempty_only=mode == "set_ifempty")
                if not d.noop:
                    stats.count(d)
                    with self.lock:  # lock per document only, otherwise webhooks wait for minutes
                        self.apply(d, ctx, "sweep")
                self.notify("sweep", raw, d, origin)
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
