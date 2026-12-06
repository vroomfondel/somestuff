import shutil
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest
from loguru import logger
from pydantic import BaseModel

from somestuff.paperlessstuff.api import Api, DocumentObject
from somestuff.paperlessstuff.config import OriginRule
from somestuff.paperlessstuff.hook import (
    Company,
    Ctx,
    Decision,
    DecisionEvent,
    Doc,
    Hook,
    TraceStep,
    decide,
    format_trace,
)
from somestuff.paperlessstuff.hook_api import create_app
from somestuff.paperlessstuff.plugins import PluginManager

F1, F2 = 4, 6
OPT = {"ACME": "oA", "Globex": "oG"}
EXAMPLES = Path(__file__).parent.parent / "somestuff" / "paperlessstuff" / "examples" / "plugins"


def make_ctx(*rules: OriginRule) -> Ctx:
    ctx = Ctx(firma_field_id=F1, firma2_field_id=F2, plus_mode="set_ifempty", plus_address="paperless@example.com")
    for fid in (F1, F2):
        ctx.option_id[fid] = dict(OPT)
        ctx.option_label[fid] = {v: k for k, v in OPT.items()}
    ctx.companies = {
        "ACME": Company("ACME", "ACME", "ACME", 101, 1),
        "Globex": Company("Globex", "Globex", "Globex", 102, 2),
    }
    ctx.tag_names = {1: "ACME", 2: "Globex", 50: "Invoice"}
    ctx.user_ids, ctx.user_names = {"jane": 7}, {7: "jane", 3: "api"}
    ctx.group_ids = {"Accounting": 900}
    ctx.origin_rules = list(rules)
    return ctx


def mail_doc(to: str, sender: str = "x@y.z", firma: str | None = None, owner: int | None = 3) -> Doc:
    return Doc(
        id=5,
        tags=set(),
        owner=owner,
        firma=OPT[firma] if firma else None,
        firma2=None,
        view_groups=set(),
        filename="INV-1.pdf",
        fields={"Mail Recipients": to, "Mail Sender": sender},
    )


def steps(d: Decision, rule: str) -> list[tuple[str, str, str]]:
    return [(t.step, t.what, t.result) for t in d.trace if t.rule == rule]


def test_trace_records_conditions_match_effects_and_end() -> None:
    route = OriginRule(
        name="inbox",
        match_mail_to=r"^invoices@",
        set_owner="jane",
        add_tags=["Invoice"],
        add_groups=["Accounting"],
        end_rules=False,
    )
    other = OriginRule(name="supplier", match_mail_from="@supplier", set_company="Globex")
    file_rule = OriginRule(name="file", match_filename_regex="^inv", set_company="ACME", set_company2="Missing")
    d = decide(mail_doc("invoices@example.com", firma="Globex"), make_ctx(route, other, file_rule), apply_origin=True)
    assert steps(d, "rule 'inbox'") == [
        ("condition", "match_mail_to '^invoices@' on ['invoices@example.com']", "true"),
        ("match", "", "match"),
        ("effect", "set_owner 'jane'", "overwrote 'api'"),
        ("effect", "add_tags 'Invoice'", "added"),
        ("effect", "add_groups 'Accounting'", "added"),
        ("end_rules", "false", "continue"),
    ]
    assert steps(d, "rule 'supplier'") == [
        ("condition", "match_mail_from '@supplier' on 'x@y.z'", "false"),
        ("match", "", "no match"),
    ]
    assert steps(d, "rule 'file'") == [
        ("condition", "match_filename_regex '^inv' on 'INV-1.pdf'", "true"),
        ("match", "", "match"),
        ("effect", "set_company 'ACME'", "overwrote 'Globex'"),
        ("effect", "set_company2 'Missing'", "option unknown"),
        ("end_rules", "true", "stop"),
    ]
    assert steps(d, "plus") == [("fallback", "", "skipped: chain ended")]


def test_trace_kept_unchanged_and_fallbacks() -> None:
    keep = OriginRule(name="keep", match_mail_to="paperless", set_ifempty_company="ACME", end_rules=False)
    same = OriginRule(name="same", match_mail_to="paperless", set_company="Globex", end_rules=False)
    ctx = make_ctx(keep, same)
    ctx.folder_segment_mode = "off"
    d = decide(mail_doc("paperless+acme@example.com", firma="Globex"), ctx, apply_origin=True)
    assert ("effect", "set_ifempty_company 'ACME'", "kept 'Globex' (not empty)") in steps(d, "rule 'keep'")
    assert ("effect", "set_company 'Globex'", "unchanged") in steps(d, "rule 'same'")
    assert steps(d, "plus") == [
        ("fallback", "mode set_ifempty, details ['acme']", "run"),
        ("effect", "resolve 'acme'", "['ACME']"),
        ("effect", "set_ifempty_company 'ACME'", "kept 'Globex' (not empty)"),
    ]
    assert steps(d, "folder") == [("fallback", "segment_mode off", "skipped")]


def test_rule_without_conditions_is_traced() -> None:
    d = decide(mail_doc("a@b.c"), make_ctx(OriginRule(name="empty", set_company="ACME")), apply_origin=True)
    assert steps(d, "rule 'empty'") == [("match", "", "no conditions")]


def test_no_trace_without_rules() -> None:
    assert decide(mail_doc("a@b.c"), make_ctx(), apply_origin=False).trace == []


def test_format_trace() -> None:
    lines = format_trace(
        [TraceStep("rule 'a'", "match", "", "match"), TraceStep("plus", "fallback", "mode off", "skipped")]
    )
    assert lines == ["rule 'a' | match -> match", "plus | fallback mode off -> skipped"]


class FakeApi(Api):
    def __init__(self, docs: list[DocumentObject]) -> None:
        super().__init__("http://unused", "t")
        self.docs = docs

    def get_all[M: BaseModel](
        self, path: str, model: type[M], params: Mapping[str, str | int] | None = None
    ) -> Iterator[M]:
        yield from (model.model_validate(d.model_dump()) for d in self.docs)


class FakeHook(Hook):
    def __init__(self, ctx: Ctx, docs: list[DocumentObject]) -> None:
        super().__init__(FakeApi(docs), {}, dry_run=True)
        self.fixed = ctx
        self.events: list[DecisionEvent] = []
        self.decision_listener = self.events.append

    def get_ctx(self, force: bool = False) -> Ctx:
        return self.fixed

    def fetch(self, doc_id: int) -> DocumentObject:
        return DocumentObject(id=doc_id, title="Invoice", owner=3, original_file_name="a.pdf")


def rule_ctx() -> Ctx:
    return make_ctx(OriginRule(name="file", match_filename_regex=".", set_company="ACME"))


def test_process_doc_notifies_with_source_and_trace() -> None:
    hook = FakeHook(rule_ctx(), [])
    hook.process_doc(9, "mail", origin=True)
    ev = hook.events[0]
    assert (ev.source, ev.doc_id, ev.rules_applied, ev.dry_run, ev.document.title) == ("mail", 9, True, True, "Invoice")
    assert ev.decision.trace


def test_updated_noop_is_not_notified() -> None:
    hook = FakeHook(rule_ctx(), [])
    hook.process_doc(9, "updated", origin=False)
    assert hook.events == []


def test_sweep_notifies_documents_in_the_rules_window() -> None:
    from datetime import datetime, timezone

    new = DocumentObject(id=1, added=datetime.now(timezone.utc), original_file_name="a.pdf")
    old = DocumentObject(id=2, added=datetime(2000, 1, 1, tzinfo=timezone.utc))
    hook = FakeHook(rule_ctx(), [new, old])
    hook.sweep(None)
    assert [(e.source, e.doc_id, e.rules_applied) for e in hook.events] == [("sweep", 1, True)]


def test_listener_error_does_not_break_processing() -> None:
    hook = FakeHook(rule_ctx(), [])

    def boom(event: DecisionEvent) -> None:
        raise RuntimeError("listener broken")

    hook.decision_listener = boom
    assert hook.process_doc(9, "mail", origin=True).set_fields == {F1: "oA"}


def write(path: Path, code: str) -> None:
    path.write_text(code)


def test_run_decision_only_calls_on_decision(tmp_path: Path) -> None:
    write(tmp_path / "a.py", "seen = []\ndef on_decision(event):\n    seen.append(event.source)\n")
    write(tmp_path / "b.py", "def on_added(event):\n    raise RuntimeError('not for decisions')\n")
    write(tmp_path / "c.py", "def on_decision(event):\n    raise ValueError('broken')\n")
    pm = PluginManager(tmp_path)
    hook = FakeHook(rule_ctx(), [])
    hook.decision_listener = pm.run_decision
    hook.process_doc(9, "folder", origin=True)
    ev = DecisionEvent("folder", 9, DocumentObject(id=9), Decision(9), True, False, hook.api)
    assert [(r.plugin, r.ok) for r in pm.run_decision(ev)] == [("a", True), ("c", False)]


@pytest.fixture()
def captured() -> Iterator[list[str]]:
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level="INFO")
    yield lines
    logger.remove(sink)


def test_example_rule_trace_plugin_logs_every_step(tmp_path: Path, captured: list[str]) -> None:
    shutil.copy(EXAMPLES / "rule_trace.py", tmp_path / "rule_trace.py")
    pm = PluginManager(tmp_path)
    hook = FakeHook(rule_ctx(), [])
    hook.decision_listener = pm.run_decision
    d = hook.process_doc(9, "mail", origin=True)
    trace_lines = [line for line in captured if line.endswith(": rule trace") or line.startswith("doc=9   ")]
    assert trace_lines[0] == "doc=9 source=mail (dry-run) 'Invoice': rule trace"
    assert trace_lines[1:] == [f"doc=9   {line}" for line in format_trace(d.trace)]


def test_example_rule_trace_plugin_source_filter(
    tmp_path: Path, captured: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RULE_TRACE_SOURCES", "folder, sweep")
    shutil.copy(EXAMPLES / "rule_trace.py", tmp_path / "rule_trace.py")
    pm = PluginManager(tmp_path)
    hook = FakeHook(rule_ctx(), [])
    hook.decision_listener = pm.run_decision
    hook.process_doc(9, "mail", origin=True)
    assert not [line for line in captured if line.endswith(": rule trace")]
    hook.process_doc(9, "folder", origin=True)
    assert [line for line in captured if line.endswith(": rule trace")] == [
        "doc=9 source=folder (dry-run) 'Invoice': rule trace"
    ]


def test_create_app_wires_plugins_as_decision_listener(tmp_path: Path) -> None:
    hook = FakeHook(rule_ctx(), [])
    pm = PluginManager(tmp_path)
    create_app(hook, "secret", sweep_interval=0, plugins=pm)
    assert hook.decision_listener == pm.run_decision


def test_deployment_configmap_ships_the_example_plugin() -> None:
    import yaml

    deployment = EXAMPLES.parent.parent / "somestuff_paperless_hook_deployment.yml"
    docs = [d for d in yaml.safe_load_all(deployment.read_text()) if d]
    plugins = next(d for d in docs if d["metadata"]["name"] == "paperless-hook-plugins")["data"]
    assert plugins["rule_trace.py"].rstrip("\n") == (EXAMPLES / "rule_trace.py").read_text().rstrip("\n")
