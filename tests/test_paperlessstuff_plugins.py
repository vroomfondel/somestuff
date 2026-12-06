import os
import textwrap
from pathlib import Path

from fastapi.testclient import TestClient

from somestuff.paperlessstuff.api import Api, DocumentObject
from somestuff.paperlessstuff.hook import Decision, Hook
from somestuff.paperlessstuff.hook_api import create_app
from somestuff.paperlessstuff.plugins import DocumentEvent, PluginManager

SECRET = "s3cret"

RECORDER = """
seen = []

def on_added(event):
    seen.append(("added", event.doc_id, event.document.title, event.dry_run))
    (event.api.__dict__.setdefault("log", [])).append("{name}")
"""


def plugin(directory: Path, name: str, code: str) -> Path:
    p = directory / f"{name}.py"
    p.write_text(textwrap.dedent(code))
    return p


def event(kind: str = "added") -> DocumentEvent:
    return DocumentEvent(
        kind="added" if kind == "added" else "updated",
        doc_id=5,
        document=DocumentObject(id=5, title="Invoice"),
        decision=Decision(5),
        api=Api("http://unused", "t"),
        dry_run=False,
    )


def test_plugins_run_in_name_order_and_only_matching_kind(tmp_path: Path) -> None:
    plugin(tmp_path, "b_second", RECORDER.replace("{name}", "b"))
    plugin(tmp_path, "a_first", RECORDER.replace("{name}", "a"))
    plugin(tmp_path, "_private", "def on_added(event):\n    raise RuntimeError('never')\n")
    plugin(tmp_path, "only_updated", "def on_updated(event):\n    pass\n")
    pm = PluginManager(tmp_path)
    ev = event()
    results = pm.run(ev)
    assert [r.plugin for r in results] == ["a_first", "b_second"]
    assert ev.api.__dict__["log"] == ["a", "b"]
    assert [r.plugin for r in pm.run(event("updated"))] == ["only_updated"]


def test_failing_plugin_does_not_stop_others(tmp_path: Path) -> None:
    plugin(tmp_path, "a_boom", "def on_added(event):\n    raise ValueError('broken')\n")
    plugin(tmp_path, "b_ok", "def on_added(event):\n    pass\n")
    results = PluginManager(tmp_path).run(event())
    assert [(r.plugin, r.ok) for r in results] == [("a_boom", False), ("b_ok", True)]
    assert "broken" in results[0].error


def test_broken_file_is_skipped(tmp_path: Path) -> None:
    plugin(tmp_path, "syntax", "def on_added(:\n")
    plugin(tmp_path, "ok", "def on_added(event):\n    pass\n")
    assert PluginManager(tmp_path).names == ["ok"]


def test_reload_on_change_and_removal(tmp_path: Path) -> None:
    p = plugin(tmp_path, "p", "VALUE = 1\ndef on_added(event):\n    return VALUE\n")
    pm = PluginManager(tmp_path)
    assert pm.names == ["p"]
    p.write_text("def on_added(event):\n    raise RuntimeError('new')\n")
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    assert pm.run(event())[0].error == "RuntimeError: new"
    p.unlink()
    assert pm.names == []


def test_missing_directory_means_no_plugins(tmp_path: Path) -> None:
    assert PluginManager(tmp_path / "missing").names == []


class FakeHook(Hook):
    def __init__(self) -> None:
        super().__init__(Api("http://unused", "t"), {}, dry_run=True)

    def wait_until_visible(self, doc_id: int) -> None:
        pass

    def process_doc(self, doc_id: int, source: str, origin: bool) -> Decision:
        return Decision(doc_id)

    def fetch(self, doc_id: int) -> DocumentObject:
        return DocumentObject(id=doc_id, title="Invoice")


def test_webhook_runs_plugins_after_hook(tmp_path: Path) -> None:
    plugin(tmp_path, "ok", "def on_added(event):\n    assert event.document.title == 'Invoice'\n")
    plugin(tmp_path, "boom", "def on_added(event):\n    raise RuntimeError('x')\n")
    with TestClient(create_app(FakeHook(), SECRET, sweep_interval=0, plugins=PluginManager(tmp_path))) as c:
        r = c.post("/added", json={"doc_id": 3}, headers={"X-Hook-Token": SECRET})
        assert r.status_code == 200
        assert r.json() == {
            "doc_id": 3,
            "changed": False,
            "plugins": [
                {"plugin": "boom", "ok": False, "error": "RuntimeError: x"},
                {"plugin": "ok", "ok": True},
            ],
        }
        assert c.get("/healthz").json()["plugins"] == ["boom", "ok"]
        assert c.post("/updated", json={"doc_id": 3}, headers={"X-Hook-Token": SECRET}).json()["plugins"] == []
