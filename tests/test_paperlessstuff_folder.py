import os
from collections.abc import Mapping
from datetime import date
from pathlib import Path, PurePosixPath

import pytest
from pydantic import BaseModel, ValidationError

from somestuff.paperlessstuff.api import Api, PaperlessError, TaskObject
from somestuff.paperlessstuff.config import FolderConfig, HookConfig, OriginRule, SetMode
from somestuff.paperlessstuff.folder.intake import FolderIntake
from somestuff.paperlessstuff.folder.scan import (
    FileState,
    expired_day_dirs,
    is_ignored,
    ready_files,
    scan_tree,
    subfolder,
    unique_path,
)
from somestuff.paperlessstuff.hook import Company, Ctx, Decision, Doc, Hook, decide, folder_segment

PDF = b"%PDF-1.7\n%folder\n"
IGNORE = FolderConfig().ignore


def write(root: Path, rel: str, data: bytes = PDF) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


@pytest.mark.parametrize(
    "name,ignored",
    [(".DS_Store", True), ("scan.tmp", True), ("scan.pdf.part", True), ("~$brief.docx", True), ("a.pdf", False)],
)
def test_ignore_patterns(name: str, ignored: bool) -> None:
    assert is_ignored(name, IGNORE) is ignored


def test_scan_prunes_hidden_dirs_and_ignored_files(tmp_path: Path) -> None:
    write(tmp_path, "a.pdf")
    write(tmp_path, "acme/invoices/b.pdf")
    write(tmp_path, "acme/c.tmp")
    write(tmp_path, ".processed/2026-12-01/d.pdf")
    write(tmp_path, ".error/e.pdf")
    assert sorted(map(str, scan_tree(tmp_path, IGNORE))) == ["a.pdf", "acme/invoices/b.pdf"]


def test_ready_only_when_unchanged_across_two_scans(tmp_path: Path) -> None:
    p = write(tmp_path, "a.pdf")
    first = scan_tree(tmp_path, IGNORE)
    assert ready_files(first, {}) == []
    second = scan_tree(tmp_path, IGNORE)
    assert ready_files(second, first) == [PurePosixPath("a.pdf")]
    p.write_bytes(PDF + b"more")
    third = scan_tree(tmp_path, IGNORE)
    assert ready_files(third, second) == []


def test_ready_detects_mtime_change() -> None:
    rel = PurePosixPath("a.pdf")
    assert ready_files({rel: FileState(10, 2)}, {rel: FileState(10, 1)}) == []


@pytest.mark.parametrize("rel,expected", [("a.pdf", ""), ("acme/a.pdf", "acme"), ("acme/r/a.pdf", "acme/r")])
def test_subfolder(rel: str, expected: str) -> None:
    assert subfolder(PurePosixPath(rel)) == expected


def test_unique_path(tmp_path: Path) -> None:
    write(tmp_path, "a.pdf")
    write(tmp_path, "a (1).pdf")
    assert unique_path(tmp_path / "a.pdf").name == "a (2).pdf"
    assert unique_path(tmp_path / "b.pdf").name == "b.pdf"


def test_expired_day_dirs(tmp_path: Path) -> None:
    for d in ("2026-10-01", "2026-11-20", "2026-12-05", "notadate"):
        (tmp_path / d).mkdir()
    old = expired_day_dirs(tmp_path, date(2026, 12, 6), 30)
    assert [p.name for p in old] == ["2026-10-01"]
    assert expired_day_dirs(tmp_path, date(2026, 12, 6), 0) == []


def test_target_dirs_must_be_hidden() -> None:
    with pytest.raises(ValidationError):
        FolderConfig(done_dir="verarbeitet")
    with pytest.raises(ValidationError):
        FolderConfig(error_dir=".a/b")


class FakeApi(Api):
    def __init__(self, status: str = "SUCCESS", result: str = "", fail: bool = False) -> None:
        super().__init__("http://unused", "t")
        self.task = TaskObject(task_id="t", status=status, result=result, related_document=11)
        self.fail = fail
        self.uploads: list[tuple[str, list[tuple[str, str]]]] = []

    def get_list[M: BaseModel](
        self, path: str, model: type[M], params: Mapping[str, str | int] | None = None
    ) -> list[M]:
        if path == "documents/":
            return []
        return [model.model_validate(self.task.model_dump())]

    def post_document(self, filename: str, payload: bytes, form: list[tuple[str, str]]) -> str:
        if self.fail:
            raise PaperlessError("gone")
        self.uploads.append((filename, form))
        return "t"


class FakeHook(Hook):
    def __init__(self, api: FakeApi, dry_run: bool = False) -> None:
        super().__init__(api, HookConfig(), dry_run=dry_run)
        self.ctx = Ctx(
            firma_field_id=4,
            firma2_field_id=6,
            tag_names={20: "Source: Folder", 4: "paperless-gpt-auto", 3: "paperless-gpt-ocr"},
            field_ids={"Intake Folder": 9},
        )

    def get_ctx(self, force: bool = False) -> Ctx:
        assert self.ctx is not None
        return self.ctx

    def process_doc(self, doc_id: int, source: str, origin: bool) -> Decision:
        return Decision(doc_id)


def two_scans(intake: FolderIntake) -> dict[str, int]:
    intake.run_once()
    return intake.run_once()


def test_upload_moves_to_done_with_subfolder(tmp_path: Path) -> None:
    api = FakeApi()
    write(tmp_path, "acme/invoices/r.pdf")
    intake = FolderIntake(FakeHook(api), FolderConfig(), tmp_path)
    assert two_scans(intake) == {".processed": 1}
    today = date.today().isoformat()
    assert (tmp_path / ".processed" / today / "acme" / "invoices" / "r.pdf").read_bytes() == PDF
    assert not (tmp_path / "acme" / "invoices" / "r.pdf").exists()
    filename, form = api.uploads[0]
    assert filename == "r.pdf"
    assert sorted(v for k, v in form if k == "tags") == ["20", "3", "4"]
    assert ("custom_fields", '{"9": "acme/invoices"}') in form
    assert not any(k == "title" for k, _ in form)


def test_root_file_has_empty_folder_field(tmp_path: Path) -> None:
    api = FakeApi()
    write(tmp_path, "r.pdf")
    two_scans(FolderIntake(FakeHook(api), FolderConfig(), tmp_path))
    assert not any(k == "custom_fields" for k, _ in api.uploads[0][1])


def test_failure_goes_to_error_dir(tmp_path: Path) -> None:
    write(tmp_path, "acme/r.pdf")
    assert two_scans(FolderIntake(FakeHook(FakeApi(status="FAILURE", result="broken")), FolderConfig(), tmp_path)) == {
        ".error": 1
    }
    assert (tmp_path / ".error" / "acme" / "r.pdf").exists()


def test_duplicate_goes_to_done(tmp_path: Path) -> None:
    write(tmp_path, "r.pdf")
    api = FakeApi(status="FAILURE", result="Not consuming: It is a duplicate of document #3")
    assert two_scans(FolderIntake(FakeHook(api), FolderConfig(), tmp_path)) == {".processed": 1}


def test_unsupported_type_rejected(tmp_path: Path) -> None:
    api = FakeApi()
    write(tmp_path, "privat/tool.exe", b"MZ\x90\x00")
    assert two_scans(FolderIntake(FakeHook(api), FolderConfig(), tmp_path)) == {".rejected": 1}
    assert (tmp_path / ".rejected" / "privat" / "tool.exe").exists()
    assert api.uploads == []


def test_paperless_error_leaves_file_and_retries(tmp_path: Path) -> None:
    api = FakeApi(fail=True)
    write(tmp_path, "r.pdf")
    intake = FolderIntake(FakeHook(api), FolderConfig(), tmp_path)
    assert two_scans(intake) == {"retry": 1}
    assert (tmp_path / "r.pdf").exists()
    api.fail = False
    assert intake.run_once() == {".processed": 1}


def test_dry_run_touches_nothing(tmp_path: Path) -> None:
    api = FakeApi()
    write(tmp_path, "r.pdf")
    two_scans(FolderIntake(FakeHook(api, dry_run=True), FolderConfig(), tmp_path))
    assert (tmp_path / "r.pdf").exists()
    assert api.uploads == []


def test_retention_cleanup(tmp_path: Path) -> None:
    old = tmp_path / ".processed" / "2000-01-01"
    write(old.parent, "2000-01-01/x/a.pdf")
    FolderIntake(FakeHook(FakeApi()), FolderConfig(), tmp_path).run_once()
    assert not old.exists()


def test_symlink_dir_not_followed_into_hidden(tmp_path: Path) -> None:
    write(tmp_path, ".error/a.pdf")
    os.symlink(tmp_path / ".error", tmp_path / "link")
    assert scan_tree(tmp_path, IGNORE) == {}


F1, F2 = 4, 6
COMPANIES = {"ACME": "ACME", "Globex": "Globex"}
OPT = {"ACME": "oX", "Globex": "oS"}


def make_ctx(rules: list[OriginRule] | None = None, segment: SetMode = "set_ifempty") -> Ctx:
    ctx = Ctx(firma_field_id=F1, firma2_field_id=F2, folder_segment_mode=segment)
    for fid in (F1, F2):
        ctx.option_id[fid] = dict(OPT)
        ctx.option_label[fid] = {v: k for k, v in OPT.items()}
    for i, label in enumerate(COMPANIES, start=1):
        ctx.companies[label] = Company(label, label, label, 100 + i, i)
    ctx.origin_rules = rules or []
    return ctx


def folder_doc(folder: str | None, firma: str | None = None) -> Doc:
    fields = {"Intake Folder": folder} if folder is not None else {}
    return Doc(
        id=1,
        tags=set(),
        owner=None,
        firma=OPT[firma] if firma else None,
        firma2=None,
        view_groups=set(),
        fields=fields,
    )


@pytest.mark.parametrize(
    "folder,expected", [("acme", "acme"), ("acme.globex/invoices", "acme.globex"), ("", None), (None, None)]
)
def test_folder_segment(folder: str | None, expected: str | None) -> None:
    assert folder_segment(folder) == expected


@pytest.mark.parametrize(
    "folder,expected",
    [
        ("acme", {F1: "oX"}),
        ("acme.globex/invoices", {F1: "oX", F2: "oS"}),
        ("Globex-ACME", {F1: "oS", F2: "oX"}),
        ("privat/tax", {}),
        ("", {}),
    ],
)
def test_segment_rule(folder: str, expected: dict[int, str]) -> None:
    assert decide(folder_doc(folder), make_ctx(), apply_origin=True).set_fields == expected


def test_segment_rule_privat_is_logged() -> None:
    d = decide(folder_doc("privat"), make_ctx(), apply_origin=True)
    assert any("folder 'privat'" in n for n in d.notes)


def test_segment_rule_off_and_firma_set() -> None:
    assert decide(folder_doc("acme"), make_ctx(segment="off"), apply_origin=True).set_fields == {}
    assert decide(folder_doc("globex", firma="ACME"), make_ctx(), apply_origin=True).set_fields == {}


def test_segment_mode_set_overwrites() -> None:
    d = decide(folder_doc("globex", firma="ACME"), make_ctx(segment="set"), apply_origin=True)
    assert d.set_fields == {F1: "oS"}


def test_match_folder_rule_wins() -> None:
    ctx = make_ctx([OriginRule(name="re", match_folder=r"(^|/)invoices$", set_company="Globex")])
    assert decide(folder_doc("acme/invoices"), ctx, apply_origin=True).set_fields == {F1: "oS"}
    assert decide(folder_doc("acme"), ctx, apply_origin=True).set_fields == {F1: "oX"}
    assert decide(folder_doc(None), ctx, apply_origin=True).set_fields == {}
