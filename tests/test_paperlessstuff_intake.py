import imaplib
import json
from collections.abc import Mapping
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pytest
from pydantic import BaseModel

from somestuff.paperlessstuff.api import Api, DocumentId, PaperlessError, TaskObject
from somestuff.paperlessstuff.config import HookConfig
from somestuff.paperlessstuff.hook import Ctx, Decision, Hook
from somestuff.paperlessstuff.mail.intake import ImapCredentials, MailIntake

PDF = b"%PDF-1.7\n%intake\n"


def mail(sender: str = "Max <max@example.com>", with_pdf: bool = True) -> bytes:
    msg = MIMEMultipart("mixed")
    msg["From"] = sender
    msg["To"] = "paperless+acme@example.org"
    msg["Subject"] = "=?UTF-8?Q?Invoice_March?="
    msg["Message-ID"] = "<m1@example.com>"
    msg.attach(MIMEText("Hello", "plain", "utf-8"))
    if with_pdf:
        part = MIMEApplication(PDF, "pdf")
        part.add_header("Content-Disposition", "attachment", filename="r.pdf")
        msg.attach(part)
    return msg.as_bytes()


class FakeImap:
    def __init__(self, mails: dict[str, bytes], caps: tuple[str, ...] = ("MOVE", "UIDPLUS")) -> None:
        self.mails = mails
        self.capabilities = caps
        self.folders = {"INBOX", "Processed"}
        self.moved: dict[str, str] = {}
        self.readonly: bool | None = None
        self.log: list[str] = []

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.readonly = readonly
        return "OK", [str(len(self.mails)).encode()]

    def list(self, directory: str, pattern: str) -> tuple[str, list[bytes | None]]:
        name = pattern.strip('"')
        return "OK", [b'(\\HasNoChildren) "." ' + name.encode()] if name in self.folders else [None]

    def create(self, mailbox: str) -> tuple[str, list[bytes]]:
        self.folders.add(mailbox.strip('"'))
        return "OK", [b"done"]

    def uid(self, command: str, *args: str) -> tuple[str, list[object]]:
        self.log.append(command)
        if command == "SEARCH":
            return "OK", [" ".join(self.mails).encode()]
        if command == "FETCH":
            return "OK", [(b"1 (BODY[] {n}", self.mails[args[0]]), b")"]
        if command in ("MOVE", "COPY"):
            self.moved[args[0]] = args[1].strip('"')
            if command == "MOVE":
                self.mails.pop(args[0])
            return "OK", [b"done"]
        return "OK", [b"done"]

    def expunge(self) -> tuple[str, list[bytes]]:
        return "OK", []


class FakeApi(Api):
    def __init__(self, task: TaskObject | None = None, known: bool = False, fail_upload: bool = False) -> None:
        super().__init__("http://unused", "t")
        self.task = task or TaskObject(task_id="t1", status="SUCCESS", related_document=42)
        self.known = known
        self.fail_upload = fail_upload
        self.uploads: list[tuple[str, list[tuple[str, str]]]] = []

    def get_list[M: BaseModel](
        self, path: str, model: type[M], params: Mapping[str, str | int] | None = None
    ) -> list[M]:
        if path == "documents/":
            return [model.model_validate({"id": 7})] if self.known else []
        return [model.model_validate(self.task.model_dump())]

    def post_document(self, filename: str, payload: bytes, form: list[tuple[str, str]]) -> str:
        if self.fail_upload:
            raise PaperlessError("paperless gone")
        self.uploads.append((filename, form))
        return "t1"


class FakeHook(Hook):
    def __init__(self, api: FakeApi, dry_run: bool = False) -> None:
        super().__init__(api, HookConfig(), dry_run=dry_run)
        self.ctx = Ctx(
            firma_field_id=4,
            firma2_field_id=6,
            tag_names={16: "Source: Mail", 4: "paperless-gpt-auto", 3: "paperless-gpt-ocr"},
            field_ids={"Mail Subject": 5, "Mail Sender": 7, "Mail Recipients": 8},
        )
        self.processed: list[int] = []

    def get_ctx(self, force: bool = False) -> Ctx:
        assert self.ctx is not None
        return self.ctx

    def process_doc(self, doc_id: int, source: str, origin: bool) -> Decision:
        self.processed.append(doc_id)
        d = Decision(doc_id)
        d.notes.append("Plus 'acme': ACME")
        return d


def run(api: FakeApi, mails: dict[str, bytes], dry_run: bool = False, **mail_cfg: object) -> tuple[FakeImap, FakeHook]:
    hook = FakeHook(api, dry_run=dry_run)
    hook.cfg = HookConfig.model_validate({"mail": mail_cfg})
    intake = MailIntake(hook, hook.cfg.mail, ImapCredentials("h", "u", "p"))
    intake.delimiter = "."
    imap = FakeImap(mails)
    intake.process_inbox(imap)  # type: ignore[arg-type]
    return imap, hook


def test_success_uploads_with_tags_and_fields_and_moves() -> None:
    api = FakeApi()
    imap, hook = run(api, {"1": mail()})
    assert imap.moved == {"1": "Processed"}
    assert hook.processed == [42]
    filename, form = api.uploads[0]
    assert filename == "r.pdf"
    assert ("title", "Invoice March") in form
    assert sorted(v for k, v in form if k == "tags") == ["16", "3", "4"]
    cf = json.loads(next(v for k, v in form if k == "custom_fields"))
    assert cf == {"5": "Invoice March", "7": "Max <max@example.com>", "8": "paperless+acme@example.org"}


def test_duplicate_goes_to_done() -> None:
    task = TaskObject(
        task_id="t1", status="FAILURE", result="Not consuming: It is a duplicate of document #9", related_document=9
    )
    imap, hook = run(FakeApi(task=task), {"1": mail()})
    assert imap.moved == {"1": "Processed"}
    assert hook.processed == []


def test_consume_failure_goes_to_error_folder_created() -> None:
    imap, _ = run(FakeApi(task=TaskObject(task_id="t1", status="FAILURE", result="broken")), {"1": mail()})
    assert imap.moved == {"1": "Error"}
    assert "Error" in imap.folders


def test_without_attachment() -> None:
    imap, _ = run(FakeApi(), {"1": mail(with_pdf=False)})
    assert imap.moved == {"1": "No Attachment"}


def test_rejected_sender() -> None:
    api = FakeApi()
    imap, _ = run(api, {"1": mail(sender="evil@spam.de")}, allowed_senders=["@example.com"])
    assert imap.moved == {"1": "Rejected"}
    assert api.uploads == []


def test_known_checksum_is_not_uploaded_again() -> None:
    api = FakeApi(known=True)
    imap, hook = run(api, {"1": mail()})
    assert api.uploads == []
    assert imap.moved == {"1": "Processed"}


def test_paperless_error_keeps_mail_in_inbox() -> None:
    imap, _ = run(FakeApi(fail_upload=True), {"1": mail()})
    assert imap.moved == {}


def test_dry_run_reads_only() -> None:
    api = FakeApi()
    imap, _ = run(api, {"1": mail()}, dry_run=True)
    assert imap.readonly is True
    assert (imap.moved, api.uploads) == ({}, [])


def test_copy_fallback_without_move() -> None:
    hook = FakeHook(FakeApi())
    intake = MailIntake(hook, hook.cfg.mail, ImapCredentials("h", "u", "p"))
    intake.delimiter = "."
    imap = FakeImap({"1": mail()}, caps=())
    intake.process_inbox(imap)  # type: ignore[arg-type]
    assert imap.log[-3:] == ["COPY", "STORE", "EXPUNGE"] or imap.log[-2:] == ["COPY", "STORE"]


def test_folder_hierarchy_uses_delimiter() -> None:
    hook = FakeHook(FakeApi())
    hook.cfg = HookConfig.model_validate({"mail": {"folder_done": "Paperless/Erledigt"}})
    intake = MailIntake(hook, hook.cfg.mail, ImapCredentials("h", "u", "p"))
    intake.delimiter = "."
    imap = FakeImap({"1": mail()})
    intake.process_inbox(imap)  # type: ignore[arg-type]
    assert imap.moved == {"1": "Paperless.Erledigt"}


def test_credentials_hide_password() -> None:
    assert "geheim" not in repr(ImapCredentials("h", "u", "geheim"))


def test_imap_error_type_is_reexported() -> None:
    assert issubclass(imaplib.IMAP4.error, Exception)


@pytest.mark.parametrize("security,port", [("tls", 993), ("starttls", 143), ("none", 143)])
def test_default_ports(security: str, port: int) -> None:
    assert HookConfig.model_validate({"mail": {"security": security}}).mail.effective_port == port
