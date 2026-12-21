import csv
import datetime as dt
from pathlib import Path

import pytest
from loguru import logger as glogger
from pydantic import ValidationError
from typer.testing import CliRunner

from somestuff.paperlessstuff.jira2paperless import cli
from somestuff.paperlessstuff.jira2paperless.clients import Jira
from somestuff.paperlessstuff.jira2paperless.config import Config, load_config
from somestuff.paperlessstuff.jira2paperless.importer import effective_entity, write_plan
from somestuff.paperlessstuff.jira2paperless.models import CompanyRef, JiraAttachment, JiraIssue, Plan
from somestuff.paperlessstuff.jira2paperless.rules import (
    Rules,
    date_from_filename,
    fallback_created,
    last_day,
    period_from_summary,
)

EXAMPLE = Path(__file__).parents[1] / "somestuff/paperlessstuff/jira2paperless/jira2paperless.example.toml"

TOML = """
entity_tags_extra = ["Privat"]

[jira]
base_url = "https://jira.example.com"
token_file = "{token}"

[paperless]
base_url = "https://paperless.example.com/"
company_field_id = 4
jira_url_field_id = 1

[[company]]
name = "ACME"
label = "ACME GmbH"
tag = "ACME"
title_regex = '\\bacme\\b|acct-0001'
content_regex = '\\bacme\\b'

[[company]]
name = "Globex"
label = "Globex"
tag = "Globex"
title_regex = 'globex'
title_unless = '\\bto globex'
content_regex = '\\bglobex\\b'

[[company]]
name = "Initech"
label = "Initech"
tag = "Initech"
title_regex = 'initech'
content_regex = 'initech'

[[jira_project_company]]
project = "INI"
company = "Initech"

[[title_conflict]]
drop = "Globex"
when_with = "ACME"
unless_startswith = "globex"

[doctype]
statement_task_extra = ["examplebank"]
statement_file_extra = ["examplebank"]
statement_prefix_extra = ["examplebank"]
depot_task = ["depotbank"]

[review]
private_pattern = '\\bjane\\b'

[[review.filename_company]]
regex = '^acme_invoice_'
company = "ACME"
"""


@pytest.fixture()
def cfg(tmp_path: Path) -> Config:
    p = tmp_path / "c.toml"
    p.write_text(TOML.format(token=tmp_path / "jira.token"))
    return load_config(p)


@pytest.fixture()
def rules(cfg: Config) -> Rules:
    return Rules(cfg)


def issue(key: str, summary: str) -> JiraIssue:
    return {"key": key, "fields": {"summary": summary}}


def att(filename: str, aid: str = "7") -> JiraAttachment:
    return {
        "id": aid,
        "filename": filename,
        "size": 10,
        "content": "https://jira.example.com/a",
        "created": "2026-03-05T10:00:00",
    }


def test_example_config_loads() -> None:
    c = load_config(EXAMPLE)
    assert {f.name for f in c.companies} == {"ACME", "Globex"}
    assert c.entity_tags == {"ACME", "Globex", "Privat"}


def test_config_rejects_unknown_key_and_bad_refs(tmp_path: Path) -> None:
    base = TOML.format(token="t")
    for broken in (
        base + "\n[bogus]\nx = 1\n",
        base.replace('company = "Initech"', 'company = "Nope"'),
        base.replace("content_regex = '\\bacme\\b'", "content_regex = '(acme'"),
    ):
        p = tmp_path / "b.toml"
        p.write_text(broken)
        with pytest.raises((ValidationError, ValueError)):
            load_config(p)


def test_missing_config_exits(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        load_config(tmp_path / "missing.toml")


def test_env_overrides_and_token(cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JIRA_TOKEN", raising=False)
    monkeypatch.delenv("PAPERLESS_URL", raising=False)
    monkeypatch.delenv("J2P_STATE_DB", raising=False)
    assert cfg.paperless_url() == "https://paperless.example.com"
    monkeypatch.setenv("PAPERLESS_URL", "http://svc:8000/")
    assert cfg.paperless_url() == "http://svc:8000"
    monkeypatch.setenv("J2P_STATE_DB", str(tmp_path / "s.db"))
    assert cfg.state_db() == tmp_path / "s.db"
    (tmp_path / "jira.token").write_text("file-token\n")
    assert cfg.jira_token() == "file-token"
    monkeypatch.setenv("JIRA_TOKEN", "env-token")
    assert cfg.jira_token() == "env-token"
    with pytest.raises(SystemExit):
        cfg.paperless_token()


@pytest.mark.parametrize(
    ("summary", "project", "expected"),
    [
        ("Invoices ACME 03/26", "XYZ", "ACME"),
        ("acct-0001 statement", "XYZ", "ACME"),
        ("Invoice to Globex", "XYZ", None),
        ("Globex invoice", "XYZ", "Globex"),
        ("Invoice to Globex from ACME", "XYZ", "ACME"),
        ("Globex invoice to ACME", "XYZ", None),
        ("ACME and Initech", "XYZ", None),
        ("Misc", "INI", "Initech"),
        ("ACME stuff", "INI", None),
        ("Nothing", "XYZ", None),
    ],
)
def test_entity_from_summary(rules: Rules, summary: str, project: str, expected: str | None) -> None:
    assert rules.entity_from_summary(summary, project) == expected


@pytest.mark.parametrize(
    ("fn", "summary", "expected"),
    [
        ("A015_2026-10-15_Shop_22,07_x.pdf", "any", "Rechnung"),
        ("D010_check.pdf", "any", None),
        ("A019_rechnung.pdf", "any", "Rechnung"),
        ("belegliste.pdf", "any", None),
        ("examplebank_2026.pdf", "any", "Kontoauszug"),
        ("depot_q1.pdf", "any", "Depot- / Wertpapierauszug"),
        ("export.csv", "Kontoauszug 03/26", "Kontoauszug"),
        ("export.csv", "Kontoauszug depotbank", "Depot- / Wertpapierauszug"),
        ("export.docx", "Kontoauszug", None),
        ("credit_note.pdf", "any", "Gutschrift"),
        ("quittung.pdf", "any", "Quittung / Kaufbeleg"),
        ("invoice.pdf", "any", "Rechnung"),
        ("photo.png", "any", None),
    ],
)
def test_doctype_for(rules: Rules, fn: str, summary: str, expected: str | None) -> None:
    assert rules.doctype_for(fn, summary) == expected


def test_period_and_dates() -> None:
    assert period_from_summary("Kontoauszug 03/26") == (2026, 3)
    assert period_from_summary("x 11/2026") == (2026, 11)
    assert period_from_summary("Inhalt Oktober 2026") == (2026, 10)
    assert period_from_summary("Inhalt Foo 2026 und 02/26") == (2026, 2)
    assert period_from_summary("13/26") is None
    assert last_day(2026, 2) == dt.date(2026, 2, 28)
    assert date_from_filename("A1_2026-03-04_x.pdf") == dt.date(2026, 3, 4)
    assert date_from_filename("43302-20260331-1.pdf") == dt.date(2026, 3, 31)
    assert date_from_filename("1999-01-01.pdf") is None
    assert date_from_filename("2026-13-45.pdf") is None


def test_fallback_created() -> None:
    assert fallback_created({"id": 1, "created": "", "added": "2026-12-01"}, "2026-03-05") == "2026-03-05"
    assert (
        fallback_created({"id": 1, "created": "2026-12-01", "added": "2026-12-01T10:00"}, "2026-03-05") == "2026-03-05"
    )
    assert fallback_created({"id": 1, "created": "1980-01-01", "added": "2026-12-01"}, "2026-03-05") == "2026-03-05"
    assert fallback_created({"id": 1, "created": "2026-04-01", "added": "2026-12-01"}, "2026-03-05") is None
    assert fallback_created({"id": 1, "created": "", "added": ""}, "") is None


def test_plan_attachment(rules: Rules) -> None:
    p = rules.plan_attachment(issue("PRJ-1", "ACME Kontoauszug 03/26"), att("examplebank_march.pdf"))
    assert (p.created, p.date_src, p.period, p.entity, p.document_type, p.skip) == (
        "2026-03-31",
        "summary-period",
        "2026-03",
        "ACME",
        "Kontoauszug",
        "",
    )
    assert p.issue_url == "https://jira.example.com/browse/PRJ-1"
    assert p.att_created == "2026-03-05"
    assert rules.plan_attachment(issue("PRJ-1", "x"), att("data.xlsx")).skip == "not a PDF (.xlsx)"
    assert rules.plan_attachment(issue("PRJ-1", "x"), att("a.zip")).skip == "archive"
    assert rules.plan_attachment(issue("PRJ-1", "x"), att("Screenshot 1.png")).skip == "screenshot"
    q = rules.plan_attachment(issue("PRJ-1", "x"), att("A015_2026-10-15_Shop_22,07_x.pdf"))
    assert (q.correspondent, q.created, q.date_src) == ("Shop", "2026-10-15", "filename")


def test_content_heuristics(rules: Rules) -> None:
    assert rules.companies_in("Rechnung an ACME, Kopie Globex") == {"ACME", "Globex"}
    assert rules.companies_in("acmeish") == set()
    text = "x" * 100 + " ACME " + "y" * 100
    assert "ACME" in rules.snippet(text, {"ACME"})
    assert rules.snippet("short text", set()) == "short text"
    assert rules.filename_companies("ACME_Invoice_1.pdf") == {"ACME"}
    assert rules.filename_companies("other.pdf") == set()
    assert rules.private_hint("Dear Jane") and not rules.private_hint("Dear John")


def test_effective_entity(rules: Rules) -> None:
    p = rules.plan_attachment(issue("PRJ-1", "ACME"), att("a.pdf"))
    assert effective_entity(p, {"ACME": CompanyRef("o1", "ACME")}) == "ACME"
    assert effective_entity(p, {}) is None


def test_cli_dry_run_writes_plan_only(cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_issues(self: Jira, jql: str):  # type: ignore[no-untyped-def]
        seen.append(jql)
        yield {
            "key": "PRJ-2",
            "fields": {"summary": "Globex 01/26", "attachment": [att("b.pdf", "9"), att("a.pdf", "3")]},
        }

    monkeypatch.setattr(Jira, "issues", fake_issues)
    monkeypatch.setenv("JIRA_TOKEN", "t")
    monkeypatch.setattr(cli, "configure_logging", lambda: None)
    monkeypatch.setattr(cli, "print_banner", lambda title: None)
    messages: list[str] = []
    sink = glogger.add(lambda m: messages.append(str(m)), level="INFO")
    cfg_path = tmp_path / "c.toml"
    cfg_path.write_text(TOML.format(token="unused"))
    out = tmp_path / "plan.csv"
    try:
        res = CliRunner().invoke(cli.app, ["--config", str(cfg_path), "--plan", str(out), "--jql", "project = PRJ"])
    finally:
        glogger.remove(sink)
    assert res.exit_code == 0, res.output
    assert seen == ["project = PRJ"]
    rows = list(csv.DictReader(out.open()))
    assert [r["attachment_id"] for r in rows] == ["3", "9"]
    assert rows[0]["entity"] == "Globex"
    assert any("2 attachments, 0 skipped" in m for m in messages)


def test_write_plan_empty(tmp_path: Path) -> None:
    out = tmp_path / "p.csv"
    write_plan([], str(out))
    assert out.read_text().strip() == "-"


def test_plan_columns_are_stable() -> None:
    assert list(Plan.__dataclass_fields__)[:3] == ["attachment_id", "issue", "issue_url"]


def test_legacy_german_config_keys(tmp_path: Path) -> None:
    legacy = (
        TOML.format(token="t")
        .replace("[[company]]", "[[firma]]")
        .replace("[[jira_project_company]]", "[[jira_project_firma]]")
        .replace("[[review.filename_company]]", "[[review.filename_firma]]")
        .replace("company_field_id", "firma_field_id")
        .replace('company = "', 'firma = "')
    )
    p = tmp_path / "legacy.toml"
    p.write_text(legacy)
    c = load_config(p)
    assert [f.name for f in c.companies] == ["ACME", "Globex", "Initech"]
    assert c.paperless.company_field_id == 4
    assert c.jira_project_company[0].company == "Initech"
    assert c.review.filename_company[0].company == "ACME"


class FakePaperless:
    def __init__(self) -> None:
        self.calls: list[tuple[list[int], str]] = []

    def tag_id(self, name: str) -> int | None:
        return {"ACME": 1, "Globex": 2, "Privat": 3}.get(name)

    def get_doc(self, doc_id: int) -> dict[str, list[object]]:
        return {"custom_fields": []}

    def get_perms(self, doc_id: int) -> dict[str, dict[str, dict[str, list[int]]]]:
        return {"permissions": {"view": {"groups": []}, "change": {"groups": []}}}

    def bulk_edit(self, ids: list[int], method: str, params: object, timeout: int = 0) -> None:
        self.calls.append((ids, method))


def test_company_apply_reads_legacy_csv(cfg: Config, tmp_path: Path) -> None:
    from somestuff.paperlessstuff.jira2paperless.company_review import company_apply

    csv_path = tmp_path / "r.csv"
    csv_path.write_text("status,doc_id,entscheidung\nkonflikt,1,ACME\nunbelegt,2,privat\nreview,3,ACME\nauto,4,\n")
    fake = FakePaperless()
    company_apply(
        cfg,
        str(csv_path),
        only_status={"conflict", "unconfirmed"},
        pl=fake,
        companies={"ACME": CompanyRef("o1", "ACME")},  # type: ignore[arg-type]
    )
    assert [c for c in fake.calls if c[1] == "modify_custom_fields"] == [
        ([1], "modify_custom_fields"),
        ([2], "modify_custom_fields"),
    ]


def test_company_apply_english_csv(cfg: Config, tmp_path: Path) -> None:
    from somestuff.paperlessstuff.jira2paperless.company_review import company_apply

    csv_path = tmp_path / "r.csv"
    csv_path.write_text("status,doc_id,decision\nreview,5,private\nreview,6,ACME\n")
    fake = FakePaperless()
    company_apply(cfg, str(csv_path), pl=fake, companies={"ACME": CompanyRef("o1", "ACME")})  # type: ignore[arg-type]
    assert sorted(c[0][0] for c in fake.calls) == [5, 5, 6, 6]
