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
    ctx = Ctx(firma_field_id=F1, firma2_field_id=F2, plus_enabled=plus, plus_address=TARGET)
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
    route = MailRoute(recipient=r"paperless@example\.org", detail="*", resolve_plus=True, add_tags=["Important"])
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
    assert cfg.mail.plus.enabled
    assert cfg.mail.effective_port == 143


def test_german_config_keys_stay_accepted() -> None:
    cfg = HookConfig.model_validate(
        {
            "fields": {"firma": "Firma", "firma2": "Firma 2"},
            "behavior": {"strip_groups_without_firma": True},
            "origin": [{"match_tags_any": ["x"], "set_firma": "A", "set_firma2": "B"}],
            "mail": {"route": [{"recipient": "*", "set_firma": "C"}]},
        }
    )
    assert (cfg.fields.company, cfg.fields.company2) == ("Firma", "Firma 2")
    assert cfg.behavior.strip_groups_without_company
    assert [(r.set_company, r.set_company2) for r in cfg.rules] == [("C", None), ("A", "B")]
