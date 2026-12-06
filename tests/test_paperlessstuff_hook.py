from typing import Any

import pytest

from somestuff.paperlessstuff.hook import Company, Ctx, Doc, decide

F1, F2 = 4, 6
OPT = {"ACME": "oX", "UMBRELLA-CORP": "oK", "hooli": "oE"}
TAGS = {
    1: "ACME",
    2: "UMBRELLA-CORP",
    3: "hooli",
    10: "Privat",
    11: "Project Alpha",
    12: "Rechnung",
    20: "Eingang: jd@example.com",
}
GROUPS = {"ACME": 101, "UMBRELLA-CORP": 102, "hooli": 103}
NON_COMPANY_GROUP = 900
RULE = {
    "name": "kg",
    "match_tags_any": ["Eingang: jd@example.com"],
    "set_ifempty_company": "ACME",
    "set_ifempty_owner": "jd@example.com",
}


def make_ctx(**kw: Any) -> Ctx:
    ctx = Ctx(firma_field_id=F1, firma2_field_id=F2)
    for fid in (F1, F2):
        ctx.option_id[fid] = dict(OPT)
        ctx.option_label[fid] = {v: k for k, v in OPT.items()}
    for i, (label, gid) in enumerate(GROUPS.items(), start=1):
        ctx.companies[label] = Company(label, label, label, gid, i)
    ctx.private_tag_id = 10
    ctx.tag_names = dict(TAGS)
    ctx.user_names = {7: "jd@example.com"}
    ctx.user_ids = {"jd@example.com": 7}
    for k, v in kw.items():
        setattr(ctx, k, v)
    return ctx


def doc(
    tags: Any = (),
    firma: str | None = None,
    firma2: str | None = None,
    groups: Any = (),
    owner: int | None = 2,
    **kw: Any,
) -> Doc:
    return Doc(
        id=1,
        tags=set(tags),
        owner=owner,
        firma=OPT.get(firma) if firma else None,
        firma2=OPT.get(firma2) if firma2 else None,
        view_groups=set(groups),
        **kw,
    )


def test_noop_correct_document() -> None:
    assert decide(doc(tags={1, 12}, firma="ACME", groups={101, NON_COMPANY_GROUP}), make_ctx()).noop


def test_noop_second_run_after_own_change() -> None:
    ctx = make_ctx()
    assert not decide(doc(tags={2, 10}, firma="ACME", groups={102}), ctx).noop
    assert decide(doc(tags={1}, firma="ACME", groups={101}), ctx).noop


def test_firmenwechsel() -> None:
    d = decide(doc(tags={1}, firma="UMBRELLA-CORP", groups={101}), make_ctx())
    assert d.add_tags == {2}
    assert d.remove_tags == {1}
    assert d.view_groups == {102}
    assert (d.add_groups, d.remove_groups) == ({102}, {101})


def test_firma2_ergaenzt() -> None:
    d = decide(doc(tags={1}, firma="ACME", firma2="hooli", groups={101}), make_ctx())
    assert d.add_tags == {3}
    assert d.remove_tags == set()
    assert d.view_groups == {101, 103}


def test_geratene_tags_werden_entfernt() -> None:
    d = decide(doc(tags={1, 2, 3, 12}, firma="ACME", groups={101}), make_ctx())
    assert d.remove_tags == {2, 3}
    assert d.add_tags == set()


def test_geratene_tags_ohne_firma_werden_entfernt() -> None:
    d = decide(doc(tags={2, 11, 12}), make_ctx())
    assert d.remove_tags == {2}
    assert d.add_tags == set()


def test_privat_nur_mit_firma_entfernt() -> None:
    ctx = make_ctx()
    assert decide(doc(tags={10, 1}, firma="ACME", groups={101}), ctx).remove_tags == {10}
    assert decide(doc(tags={10}), ctx).noop


def test_bv_und_sonstige_tags_bleiben() -> None:
    d = decide(doc(tags={11, 12, 2}, firma="ACME", groups={101}), make_ctx())
    assert d.remove_tags == {2}
    assert d.add_tags == {1}


def test_nicht_firmengruppen_bleiben() -> None:
    d = decide(doc(tags={1}, firma="ACME", groups={NON_COMPANY_GROUP, 102}), make_ctx())
    assert d.view_groups == {NON_COMPANY_GROUP, 101}
    assert d.remove_groups == {102}


def test_ohne_firma_gruppen_unberuehrt_standard() -> None:
    assert decide(doc(groups={101}), make_ctx()).noop


def test_ohne_firma_gruppen_strikt() -> None:
    d = decide(doc(groups={101, NON_COMPANY_GROUP}), make_ctx(strip_groups_without_firma=True))
    assert d.view_groups == {NON_COMPANY_GROUP}


def test_inaktive_firma_wird_ignoriert() -> None:
    ctx = make_ctx()
    ctx.companies["ACME"].group_id = None
    assert decide(doc(firma="ACME"), ctx).add_tags == set()


def test_regel_setzt_firma_wenn_leer() -> None:
    d = decide(doc(tags={20}, owner=None), make_ctx(origin_rules=[RULE]), apply_origin=True)
    assert d.set_fields == {F1: "oX"}
    assert d.set_owner == 7
    assert d.add_tags == {1}
    assert d.view_groups == {101}


def test_regel_ueberschreibt_firma_nicht() -> None:
    ctx = make_ctx(origin_rules=[RULE])
    d = decide(doc(tags={20, 2}, firma="UMBRELLA-CORP", groups={102}, owner=7), ctx, apply_origin=True)
    assert d.set_fields == {}
    assert d.noop


def test_regel_nur_bei_added() -> None:
    assert decide(doc(tags={20}), make_ctx(origin_rules=[RULE]), apply_origin=False).set_fields == {}


def test_owner_nicht_ueberschrieben_standard() -> None:
    assert decide(doc(tags={20}, owner=2), make_ctx(origin_rules=[RULE]), apply_origin=True).set_owner is None


def test_owner_erzwungen() -> None:
    forced = {k: v for k, v in RULE.items() if k != "set_ifempty_owner"}
    ctx = make_ctx(origin_rules=[{**forced, "set_owner": "jd@example.com"}])
    assert decide(doc(tags={20}, owner=2), ctx, apply_origin=True).set_owner == 7


def test_regel_gruppe_ohne_firma() -> None:
    ctx = make_ctx(
        origin_rules=[{"name": "team", "match_tags_any": ["Eingang: jd@example.com"], "add_groups": ["Team"]}]
    )
    ctx.group_ids = {"Team": 905}
    d = decide(doc(tags={20}, groups={101}), ctx, apply_origin=True)
    assert d.view_groups == {101, 905}
    assert (d.add_groups, d.remove_groups) == ({905}, set())


def test_regel_gruppe_mit_firma() -> None:
    ctx = make_ctx(origin_rules=[{**RULE, "add_groups": ["Team"]}])
    ctx.group_ids = {"Team": 905}
    d = decide(doc(tags={20}, groups={102}), ctx, apply_origin=True)
    assert d.view_groups == {101, 905}


def test_regelgruppe_bleibt_bei_spaeteren_aenderungen() -> None:
    assert decide(doc(tags={1}, firma="ACME", groups={101, 905}), make_ctx()).noop


def test_regel_gruppe_unbekannt() -> None:
    ctx = make_ctx(origin_rules=[{**RULE, "add_groups": ["fehlt"]}])
    d = decide(doc(tags={20}), ctx, apply_origin=True)
    assert any("group 'fehlt' unknown" in n for n in d.notes)


def test_regel_ohne_bedingung_trifft_nie() -> None:
    ctx = make_ctx(origin_rules=[{"name": "leer", "set_company": "ACME"}])
    assert decide(doc(), ctx, apply_origin=True).set_fields == {}


@pytest.mark.parametrize("filename,expected", [("UMB-001.pdf", {F1: "oK"}), ("rechnung.pdf", {})])
def test_dateiname_regex(filename: str, expected: dict[int, str]) -> None:
    ctx = make_ctx(origin_rules=[{"match_filename_regex": "^umb", "set_company": "UMBRELLA-CORP"}])
    assert decide(doc(filename=filename), ctx, apply_origin=True).set_fields == expected


def test_unbekannte_option_wird_notiert() -> None:
    ctx = make_ctx(origin_rules=[{"name": "x", "match_tags_any": ["Rechnung"], "set_company": "GIBTSNICHT"}])
    d = decide(doc(tags={12}), ctx, apply_origin=True)
    assert d.set_fields == {}
    assert any("GIBTSNICHT" in n for n in d.notes)
