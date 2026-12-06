from pathlib import Path

import pytest
from pydantic import ValidationError

from somestuff.paperlessstuff.config import HookConfig, MailRoute, OriginRule, RecipientMatch, load_config
from somestuff.paperlessstuff.hook import (
    Company,
    Ctx,
    Doc,
    company_keys,
    decide,
    plus_details,
    recipient_matches,
    resolve_plus_detail,
    split_plus,
)

F1, F2 = 4, 6
COMPANIES = {"ACME": ("ACME", 101, 1), "Globex": ("Globex", 102, 2), "Initech Ltd": ("INITECH", 103, 3)}
COMPANIES["UMBRELLA-CORP"] = ("UMBRELLA-CORP", 104, 4)
OPT = {label: f"o{i}" for i, label in enumerate(COMPANIES)}
TARGET = "paperless@example.org"
TO = "Mail Recipients"


def make_ctx(rules: list[OriginRule] | None = None, plus: bool = True) -> Ctx:
    ctx = Ctx(firma_field_id=F1, firma2_field_id=F2, plus_mode="set_ifempty" if plus else "off", plus_address=TARGET)
    for fid in (F1, F2):
        ctx.option_id[fid] = dict(OPT)
        ctx.option_label[fid] = {v: k for k, v in OPT.items()}
    for label, (tag, gid, tid) in COMPANIES.items():
        ctx.companies[label] = Company(label, label, tag, gid, tid)
    ctx.tag_names = {tid: tag for tag, _gid, tid in COMPANIES.values()} | {50: "Inbox Mail", 51: "Important"}
    ctx.origin_rules = rules or []
    return ctx


def mail_doc(to: str, firma: str | None = None, **fields: str) -> Doc:
    return Doc(
        id=1,
        tags=set(),
        owner=None,
        firma=OPT[firma] if firma else None,
        firma2=None,
        view_groups=set(),
        fields={TO: to, **fields},
    )


def labels(ctx: Ctx, set_fields: dict[int, str]) -> dict[int, str]:
    return {f: ctx.option_label[f][o] for f, o in set_fields.items()}


@pytest.mark.parametrize(
    "addr,expected",
    [
        ("paperless+acme@example.org", ("paperless@example.org", "acme")),
        ("Paperless+ACME.Globex@Example.org", ("paperless@example.org", "acme.globex")),
        ("paperless@example.org", ("paperless@example.org", None)),
        ("paperless+@example.org", ("paperless@example.org", "")),
    ],
)
def test_split_plus(addr: str, expected: tuple[str, str | None]) -> None:
    assert split_plus(addr) == expected


def test_plus_details_only_target_address() -> None:
    addrs = ["paperless+acme@example.org", "other+foo@example.org", "paperless+acme@example.org", "a@b.c"]
    assert plus_details(addrs, TARGET) == ["acme"]
    assert plus_details(addrs, None) == ["acme", "foo"]


@pytest.mark.parametrize(
    "detail,expected",
    [
        ("acme", (["ACME"], [], False)),
        ("ACME.globex", (["ACME", "Globex"], [], False)),
        ("acme-globex", (["ACME", "Globex"], [], False)),
        ("initech", (["Initech Ltd"], [], False)),
        ("initechltd", (["Initech Ltd"], [], False)),
        ("umbrella-corp.acme", (["UMBRELLA-CORP", "ACME"], [], False)),
        ("privat", ([], [], True)),
        ("foo.acme", (["ACME"], ["foo"], False)),
        ("acme.acme", (["ACME"], [], False)),
    ],
)
def test_resolve_plus_detail(detail: str, expected: tuple[list[str], list[str], bool]) -> None:
    assert resolve_plus_detail(detail, company_keys(make_ctx())) == expected


def test_plus_rule_sets_both_companies() -> None:
    ctx = make_ctx()
    d = decide(mail_doc("paperless+acme.globex@example.org, office@example.org"), ctx, apply_origin=True)
    assert labels(ctx, d.set_fields) == {F1: "ACME", F2: "Globex"}
    assert d.add_tags == {1, 2}
    assert d.view_groups == {101, 102}


def test_plus_rule_privat_sets_nothing_but_notes() -> None:
    d = decide(mail_doc("paperless+privat@example.org"), make_ctx(), apply_origin=True)
    assert d.set_fields == {}
    assert any("privat" in n for n in d.notes)


def test_plus_rule_only_while_firma_empty() -> None:
    d = decide(mail_doc("paperless+globex@example.org", firma="ACME"), make_ctx(), apply_origin=True)
    assert d.set_fields == {}


def test_plus_rule_disabled() -> None:
    assert decide(mail_doc("paperless+acme@example.org"), make_ctx(plus=False), apply_origin=True).set_fields == {}


def test_plus_rule_not_on_updated() -> None:
    assert decide(mail_doc("paperless+acme@example.org"), make_ctx(), apply_origin=False).set_fields == {}


def test_plus_rule_other_address_ignored() -> None:
    assert decide(mail_doc("rechnung+acme@example.org"), make_ctx(), apply_origin=True).set_fields == {}


def test_match_field() -> None:
    rule = OriginRule(name="f", match_field={"Mail Sender": r"@supplier\.de>?$"}, set_company="Globex")
    ctx = make_ctx([rule], plus=False)
    hit = mail_doc("x@y.z", **{"Mail Sender": "Shop <invoice@supplier.de>"})
    miss = mail_doc("x@y.z", **{"Mail Sender": "Shop <invoice@other.de>"})
    assert labels(ctx, decide(hit, ctx, apply_origin=True).set_fields) == {F1: "Globex"}
    assert decide(miss, ctx, apply_origin=True).set_fields == {}
    assert decide(mail_doc("x@y.z"), ctx, apply_origin=True).set_fields == {}


def test_match_mail_from_to_detail() -> None:
    rules = [
        OriginRule(name="from", match_mail_from="boss@", set_company="ACME"),
        OriginRule(name="to", match_mail_to=r"^accounting@", set_company="Globex"),
        OriginRule(name="detail", match_mail_detail=r"^kk$", set_company="UMBRELLA-CORP"),
    ]
    ctx = make_ctx(rules, plus=False)

    def firma(doc: Doc) -> str | None:
        return labels(ctx, decide(doc, ctx, apply_origin=True).set_fields).get(F1)

    assert firma(mail_doc("a@b.c", **{"Mail Sender": "Boss <boss@x.de>"})) == "ACME"
    assert firma(mail_doc("a@b.c, accounting@x.de")) == "Globex"
    assert firma(mail_doc("paperless+kk@example.org")) == "UMBRELLA-CORP"
    assert firma(mail_doc("paperless+kkk@example.org")) is None


@pytest.mark.parametrize(
    "match,addrs,expected",
    [
        (RecipientMatch(address=r"paperless@example\.org", detail="acme"), ["paperless+acme@example.org"], True),
        (RecipientMatch(address=r"paperless@example\.org", detail="acme"), ["paperless+acme2@example.org"], False),
        (RecipientMatch(address=r"paperless@example\.org"), ["paperless@example.org"], True),
        (RecipientMatch(address=r"paperless@example\.org", detail=""), ["paperless+x@example.org"], False),
        (RecipientMatch(address=r"paperless@example\.org", detail=""), ["paperless@example.org"], True),
        (RecipientMatch(address="*", detail="globex"), ["foo+globex@bar.de"], True),
        (RecipientMatch(address="*", detail="*"), ["foo@bar.de"], True),
        (RecipientMatch(address="*"), [], False),
        (RecipientMatch(address=r"paperless@example\.org", detail="a"), ["x+a@y.z", "paperless+b@example.org"], False),
    ],
)
def test_recipient_matches(match: RecipientMatch, addrs: list[str], expected: bool) -> None:
    assert recipient_matches(match, addrs) is expected


def test_routes_first_match_wins_with_wildcard_fallback() -> None:
    cfg = HookConfig.model_validate(
        {
            "mail": {
                "route": [
                    {"recipient": r"paperless@example\.org", "detail": "rk", "set_company": "Initech Ltd"},
                    {"recipient": r"paperless@example\.org", "detail": "a.*", "set_company": "ACME"},
                    {"recipient": "*", "set_company": "Globex", "add_tags": ["Inbox Mail"]},
                ]
            }
        }
    )
    ctx = make_ctx(cfg.rules, plus=False)

    def result(to: str) -> tuple[str | None, set[int]]:
        d = decide(mail_doc(to), ctx, apply_origin=True)
        return labels(ctx, d.set_fields).get(F1), d.add_tags

    assert result("paperless+rk@example.org") == ("Initech Ltd", {3})
    assert result("paperless+acme-whatever@example.org") == ("ACME", {1})
    assert result("someone@else.de") == ("Globex", {2, 50})


def test_route_resolve_plus_and_tags() -> None:
    route = MailRoute(recipient=r"paperless@example\.org", detail="*", set_from_plus=True, add_tags=["Important"])
    ctx = make_ctx([route.to_rule()], plus=False)
    d = decide(mail_doc("paperless+globex.acme@example.org"), ctx, apply_origin=True)
    assert labels(ctx, d.set_fields) == {F1: "Globex", F2: "ACME"}
    assert d.add_tags == {1, 2, 51}


def test_route_wins_over_global_plus_rule() -> None:
    route = MailRoute(recipient=r"paperless@example\.org", detail="acme", set_company="UMBRELLA-CORP")
    ctx = make_ctx([route.to_rule()], plus=True)
    d = decide(mail_doc("paperless+acme@example.org"), ctx, apply_origin=True)
    assert labels(ctx, d.set_fields) == {F1: "UMBRELLA-CORP"}


def test_route_unknown_tag_noted() -> None:
    ctx = make_ctx([MailRoute(recipient="*", add_tags=["Missing"]).to_rule()], plus=False)
    d = decide(mail_doc("a@b.c"), ctx, apply_origin=True)
    assert any("Missing" in n for n in d.notes)


def test_wildcard_route_does_not_hit_documents_without_mail() -> None:
    ctx = make_ctx([MailRoute(recipient="*", set_company="ACME").to_rule()], plus=False)
    doc = Doc(id=1, tags=set(), owner=None, firma=None, firma2=None, view_groups=set())
    assert decide(doc, ctx, apply_origin=True).set_fields == {}


def test_config_rejects_unknown_keys_and_bad_regex() -> None:
    with pytest.raises(ValidationError):
        HookConfig.model_validate({"origin": [{"match_tags_anyy": ["x"]}]})
    with pytest.raises(ValidationError):
        HookConfig.model_validate({"mail": {"route": [{"recipient": "(", "set_company": "X"}]}})
    with pytest.raises(ValidationError):
        HookConfig.model_validate({"mail": {"security": "ssl"}})


def test_sample_config_validates() -> None:
    cfg = load_config(Path(__file__).parent.parent / "somestuff" / "paperlessstuff")
    assert cfg.mail.plus.mode == "set_ifempty"
    assert cfg.folder.segment_mode == "set_ifempty"
    assert cfg.sweep.rules_mode == "set_ifempty"
    assert cfg.mail.effective_port == 143


def test_german_field_keys_stay_accepted() -> None:
    cfg = HookConfig.model_validate(
        {"fields": {"firma": "Firma", "firma2": "Firma 2"}, "behavior": {"strip_groups_without_firma": True}}
    )
    assert (cfg.fields.company, cfg.fields.company2) == ("Firma", "Firma 2")
    assert cfg.behavior.strip_groups_without_company


@pytest.mark.parametrize(
    "rule",
    [
        {"match_tags_any": ["x"], "set_firma": "A"},
        {"match_tags_any": ["x"], "set_owner": "jane", "owner_only_if_unowned": True},
        {"match_tags_any": ["x"], "resolve_plus": True},
        {"match_tags_any": ["x"], "set_company": "A", "set_ifempty_company": "B"},
        {"match_tags_any": ["x"], "set_owner": "jane", "set_ifempty_owner": "joe"},
        {"match_tags_any": ["x"], "set_from_plus": True, "set_ifempty_from_plus": True},
    ],
)
def test_removed_and_contradicting_effects_are_rejected(rule: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        HookConfig.model_validate({"origin": [rule]})
    with pytest.raises(ValidationError):
        HookConfig.model_validate({"mail": {"route": [{"recipient": "*", **rule}]}})


def chain_ctx(*rules: OriginRule) -> Ctx:
    ctx = make_ctx(list(rules), plus=False)
    ctx.user_ids = {"jane": 7, "joe": 8}
    ctx.group_ids = {"Accounting": 900, "Auditors": 901}
    return ctx


def filename_doc(filename: str, sender: str) -> Doc:
    doc = mail_doc("a@b.c", **{"Mail Sender": sender})
    doc.filename = filename
    return doc


def test_end_rules_default_stops_after_first_match() -> None:
    ctx = chain_ctx(
        OriginRule(name="sender", match_mail_from="supplier", set_owner="jane"),
        OriginRule(name="file", match_filename_regex="^initech", set_company="Initech Ltd"),
    )
    d = decide(filename_doc("INITECH-1.pdf", "x@supplier.example"), ctx, apply_origin=True)
    assert (d.set_owner, d.set_fields) == (7, {})
    assert "rule 'file'" not in d.notes


def test_end_rules_false_keeps_searching() -> None:
    ctx = chain_ctx(
        OriginRule(name="sender", match_mail_from="supplier", set_owner="jane", end_rules=False),
        OriginRule(name="file", match_filename_regex="^initech", set_company="Initech Ltd"),
        OriginRule(name="never", match_filename_regex=".", set_company="Globex"),
    )
    d = decide(filename_doc("INITECH-1.pdf", "x@supplier.example"), ctx, apply_origin=True)
    assert d.set_owner == 7
    assert labels(ctx, d.set_fields) == {F1: "Initech Ltd"}
    assert [n for n in d.notes if n.startswith("rule ")] == ["rule 'sender'", "rule 'file'"]


def test_later_set_overwrites_tags_and_groups_accumulate() -> None:
    ctx = chain_ctx(
        OriginRule(
            name="a",
            match_mail_from="supplier",
            set_company="ACME",
            set_owner="jane",
            add_tags=["Inbox Mail"],
            add_groups=["Accounting"],
            end_rules=False,
        ),
        OriginRule(
            name="b",
            match_filename_regex="^initech",
            set_company="Globex",
            set_company2="UMBRELLA-CORP",
            set_owner="joe",
            add_tags=["Important"],
            add_groups=["Auditors"],
        ),
    )
    d = decide(filename_doc("INITECH-1.pdf", "x@supplier.example"), ctx, apply_origin=True)
    assert labels(ctx, d.set_fields) == {F1: "Globex", F2: "UMBRELLA-CORP"}
    assert d.set_owner == 8
    assert {50, 51} <= d.add_tags
    assert {900, 901} <= d.add_groups


def test_later_set_ifempty_keeps_earlier_value() -> None:
    ctx = chain_ctx(
        OriginRule(name="a", match_mail_from="supplier", set_company="ACME", set_owner="jane", end_rules=False),
        OriginRule(name="b", match_filename_regex="^initech", set_ifempty_company="Globex", set_ifempty_owner="joe"),
    )
    d = decide(filename_doc("INITECH-1.pdf", "x@supplier.example"), ctx, apply_origin=True)
    assert labels(ctx, d.set_fields) == {F1: "ACME"}
    assert d.set_owner == 7


def owned_doc(firma: str | None, owner: int | None) -> Doc:
    doc = filename_doc("INITECH-1.pdf", "x@y.z")
    doc.firma = OPT[firma] if firma else None
    doc.owner = owner
    return doc


def test_set_overwrites_existing_values() -> None:
    ctx = chain_ctx(OriginRule(name="f", match_filename_regex="^initech", set_company="Globex", set_owner="jane"))
    d = decide(owned_doc("ACME", 3), ctx, apply_origin=True)
    assert (labels(ctx, d.set_fields), d.set_owner) == ({F1: "Globex"}, 7)


def test_set_ifempty_keeps_existing_values() -> None:
    rule = OriginRule(name="f", match_filename_regex="^initech", set_ifempty_company="Globex", set_ifempty_owner="jane")
    ctx = chain_ctx(rule)
    d = decide(owned_doc("ACME", 3), ctx, apply_origin=True)
    assert (d.set_fields, d.set_owner) == ({}, None)
    d = decide(owned_doc(None, None), ctx, apply_origin=True)
    assert (labels(ctx, d.set_fields), d.set_owner) == ({F1: "Globex"}, 7)


def test_set_to_the_current_value_is_no_change() -> None:
    ctx = chain_ctx(OriginRule(name="f", match_filename_regex="^initech", set_company="ACME", set_owner="jane"))
    d = decide(owned_doc("ACME", 7), ctx, apply_origin=True)
    assert (d.set_fields, d.set_owner) == ({}, None)


def test_sweep_mode_treats_set_as_set_ifempty() -> None:
    ctx = chain_ctx(OriginRule(name="f", match_filename_regex="^initech", set_company="Globex", set_owner="jane"))
    d = decide(owned_doc("ACME", 3), ctx, apply_origin=True, ifempty_only=True)
    assert (d.set_fields, d.set_owner) == ({}, None)
    d = decide(owned_doc(None, None), ctx, apply_origin=True, ifempty_only=True)
    assert (labels(ctx, d.set_fields), d.set_owner) == ({F1: "Globex"}, 7)


def test_end_rules_true_also_stops_plus_fallback() -> None:
    stop = OriginRule(name="owner", match_mail_to="paperless", set_owner="jane")
    go_on = stop.model_copy(update={"end_rules": False})
    doc = mail_doc("paperless+globex@example.org")
    assert decide(doc, make_ctx([stop]), apply_origin=True).set_fields == {}
    ctx = make_ctx([go_on])
    assert labels(ctx, decide(doc, ctx, apply_origin=True).set_fields) == {F1: "Globex"}


def test_plus_mode_set_overwrites_rule_company() -> None:
    rule = OriginRule(name="r", match_mail_to="paperless", set_company="ACME", end_rules=False)
    ctx = make_ctx([rule])
    ctx.plus_mode = "set"
    assert labels(ctx, decide(mail_doc("paperless+globex@example.org"), ctx, apply_origin=True).set_fields) == {
        F1: "Globex"
    }
    ctx.plus_mode = "set_ifempty"
    assert labels(ctx, decide(mail_doc("paperless+globex@example.org"), ctx, apply_origin=True).set_fields) == {
        F1: "ACME"
    }


def test_route_with_end_rules_false_continues_into_origin_rules() -> None:
    route = MailRoute(recipient=r"paperless@example\.org", add_groups=["Accounting"], end_rules=False)
    rule = OriginRule(name="file", match_filename_regex="^initech", set_company="Initech Ltd")
    cfg = HookConfig(mail={"route": [route.model_dump()]}, origin=[rule])
    ctx = chain_ctx(*cfg.rules)
    doc = filename_doc("INITECH-1.pdf", "x@y.z")
    doc.fields["Mail Recipients"] = "paperless@example.org"
    d = decide(doc, ctx, apply_origin=True)
    assert 900 in d.add_groups
    assert labels(ctx, d.set_fields) == {F1: "Initech Ltd"}


README_END_RULES = {
    "mail": {
        "plus": {"mode": "set_ifempty", "address": "paperless@example.com"},
        "route": [
            {
                "name": "accounting inbox: owner, group, tag",
                "recipient": r"invoices@example\.com",
                "set_owner": "jane",
                "add_groups": ["Accounting"],
                "add_tags": ["Invoice"],
                "end_rules": False,
            }
        ],
    },
    "origin": [
        {"name": "Initech invoices", "match_filename_regex": "^INITECH[-_]", "set_company": "Initech Ltd"},
        {"name": "Globex statements", "match_mail_from": r"@globex\.example>?$", "set_company": "Globex"},
    ],
}


@pytest.mark.parametrize(
    "to,sender,filename,owner,company",
    [
        ("invoices@example.com", "a@b.c", "INITECH-4711.pdf", 7, "Initech Ltd"),
        ("invoices@example.com", "billing@globex.example", "x.pdf", 7, "Globex"),
        ("invoices@example.com", "a@b.c", "x.pdf", 7, None),
        ("paperless@example.com", "a@b.c", "INITECH-4711.pdf", None, "Initech Ltd"),
    ],
)
def test_readme_end_rules_example(to: str, sender: str, filename: str, owner: int | None, company: str | None) -> None:
    cfg = HookConfig.model_validate(README_END_RULES)
    opts = {"Initech Ltd": "oI", "Globex": "oG"}
    ctx = Ctx(firma_field_id=F1, firma2_field_id=F2, origin_rules=cfg.rules, plus_mode="set_ifempty")
    ctx.plus_address = "paperless@example.com"
    for fid in (F1, F2):
        ctx.option_id[fid] = dict(opts)
        ctx.option_label[fid] = {v: k for k, v in opts.items()}
    ctx.companies = {"Initech Ltd": Company("Initech Ltd", "Initech", "Initech", 300, 30)}
    ctx.companies["Globex"] = Company("Globex", "Globex", "Globex", 301, 31)
    ctx.tag_names = {30: "Initech", 31: "Globex", 60: "Invoice"}
    ctx.user_ids = {"jane": 7}
    ctx.group_ids = {"Accounting": 900}
    doc = mail_doc(to, **{"Mail Sender": sender})
    doc.filename = filename
    d = decide(doc, ctx, apply_origin=True)
    assert d.set_owner == owner
    assert labels(ctx, d.set_fields).get(F1) == company
    via_route = to.startswith("invoices@")
    assert (900 in d.add_groups, 60 in d.add_tags) == (via_route, via_route)
