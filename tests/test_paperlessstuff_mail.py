from email.message import EmailMessage, Message
from email.mime.application import MIMEApplication
from email.mime.base import MIMEBase
from email.mime.message import MIMEMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pytest

from somestuff.paperlessstuff.config import CompanyConfig, MailConfig
from somestuff.paperlessstuff.mail.intake import folder_collisions, imap_quote
from somestuff.paperlessstuff.mail.parse import (
    decode_words,
    file_kind,
    join_limited,
    parse_mail,
    recipients,
    safe_filename,
    select_attachments,
    sender,
    sender_allowed,
)

EXT = MailConfig().extensions
PDF = b"%PDF-1.7\n%test\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16


def _pdf(name: str | None = "invoice.pdf", disposition: str = "attachment") -> MIMEApplication:
    part = MIMEApplication(PDF, "pdf")
    if name is None:
        part.add_header("Content-Disposition", disposition)
    else:
        part.add_header("Content-Disposition", disposition, filename=name)
    return part


def _mail(*parts: Message, **headers: str) -> MIMEMultipart:
    msg = MIMEMultipart("mixed")
    msg["From"] = headers.get("From", "Max <max@example.com>")
    msg["To"] = headers.get("To", "paperless@example.org")
    msg["Subject"] = headers.get("Subject", "Test")
    msg["Message-ID"] = "<id-1@example.com>"
    for k, v in headers.items():
        if k not in ("From", "To", "Subject"):
            msg[k.replace("_", "-")] = v
    msg.attach(MIMEText("Hello", "plain", "utf-8"))
    for p in parts:
        msg.attach(p)
    return msg


def _names(msg: Message) -> list[str]:
    return [a.filename for a in select_attachments(msg, EXT)[0]]


def test_attachment_is_consumed() -> None:
    assert _names(_mail(_pdf())) == ["invoice.pdf"]


def test_inline_is_skipped() -> None:
    atts, skipped = select_attachments(_mail(_pdf("logo.pdf", "inline")), EXT)
    assert atts == []
    assert skipped[0].reason == "disposition inline"


def test_inline_image_with_content_id_is_skipped() -> None:
    img = MIMEBase("image", "png")
    img.set_payload(PNG)
    img.add_header("Content-ID", "<logo@x>")
    assert select_attachments(_mail(img), EXT)[0] == []


def test_body_without_name_is_no_candidate() -> None:
    atts, skipped = select_attachments(_mail(), EXT)
    assert (atts, skipped) == ([], [])


def test_unsupported_type_is_skipped() -> None:
    part = MIMEApplication(b"\x00\x01binary", "octet-stream")
    part.add_header("Content-Disposition", "attachment", filename="tool.exe")
    atts, skipped = select_attachments(_mail(part), EXT)
    assert atts == []
    assert skipped[0].reason == "type exe"


def test_magic_bytes_win_over_extension() -> None:
    part = MIMEApplication(PDF, "octet-stream")
    part.add_header("Content-Disposition", "attachment", filename="scan.bin")
    atts, _ = select_attachments(_mail(part), EXT)
    assert [(a.filename, a.kind) for a in atts] == [("scan.bin", "pdf")]


def test_nested_multipart() -> None:
    inner = MIMEMultipart("related")
    inner.attach(MIMEText("<p>x</p>", "html"))
    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText("x", "plain"))
    alt.attach(inner)
    deeper = MIMEMultipart("mixed")
    deeper.attach(_pdf("deep.pdf"))
    msg = _mail(alt, deeper, _pdf("top.pdf"))
    assert _names(msg) == ["deep.pdf", "top.pdf"]


def test_forwarded_mail_consumed_as_eml_and_walked_into() -> None:
    fwd = _mail(_pdf("inner.pdf"), _pdf("inner-inline.pdf", "inline"), Subject="Original invoice")
    part = MIMEMessage(fwd)
    part.add_header("Content-Disposition", "attachment")
    atts, skipped = select_attachments(_mail(part, Subject="Fwd: Original invoice"), EXT)
    assert [(a.filename, a.kind) for a in atts] == [("Original invoice.eml", "eml"), ("inner.pdf", "pdf")]
    assert atts[0].payload.startswith(b"Content-Type: multipart/mixed")
    assert [s.filename for s in skipped] == ["inner-inline.pdf"]


def test_forwarded_inline_mail_only_inner_attachments() -> None:
    part = MIMEMessage(_mail(_pdf("inner.pdf")))
    part.add_header("Content-Disposition", "inline")
    assert _names(_mail(part)) == ["inner.pdf"]


def test_forwarded_eml_can_be_disabled() -> None:
    part = MIMEMessage(_mail(_pdf("inner.pdf")))
    part.add_header("Content-Disposition", "attachment")
    atts, _ = select_attachments(_mail(part), [e for e in EXT if e != "eml"])
    assert [a.filename for a in atts] == ["inner.pdf"]


RAW_ENCODED = (
    b"From: a@example.com\r\nTo: paperless@example.org\r\nSubject: x\r\nMIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
    b"--B\r\nContent-Type: application/pdf\r\n"
    b"Content-Disposition: attachment; filename*=UTF-8''Einverst%C3%A4ndnis%20Erkl%C3%A4rung.pdf\r\n\r\n"
    b"%PDF-1.4\r\n"
    b"--B\r\nContent-Type: application/pdf\r\n"
    b'Content-Disposition: attachment; filename="=?UTF-8?B?w5xiZXJzaWNodC5wZGY=?="\r\n\r\n'
    b"%PDF-1.4\r\n"
    b"--B\r\nContent-Type: application/pdf\r\n"
    b"Content-Disposition: attachment;\r\n filename*0*=UTF-8''Sehr%20langer%20;\r\n filename*1*=Name%20%C3%A4.pdf\r\n\r\n"
    b"%PDF-1.4\r\n"
    b"--B\r\nContent-Type: application/pdf\r\n"
    b'Content-Disposition: attachment; filename="Gr\xc3\xbc\xc3\x9fe.pdf"\r\n\r\n'
    b"%PDF-1.4\r\n"
    b"--B--\r\n"
)


def test_encoded_filenames() -> None:
    info = parse_mail(RAW_ENCODED, EXT)
    assert [a.filename for a in info.attachments] == [
        "Einverständnis Erklärung.pdf",
        "Übersicht.pdf",
        "Sehr langer Name ä.pdf",
        "Grüße.pdf",
    ]


def test_decode_subject_and_sender() -> None:
    assert decode_words("=?UTF-8?Q?Rechnung_f=C3=BCr?=\r\n =?UTF-8?Q?_M=C3=A4rz?=") == "Rechnung für März"
    msg = EmailMessage()
    msg["From"] = "=?UTF-8?Q?Joe_Miller?= <JM@example.org>"
    assert sender(msg) == ("Joe Miller <JM@example.org>", "jm@example.org")


def test_sender_without_name() -> None:
    msg = EmailMessage()
    msg["From"] = "max@example.com"
    assert sender(msg) == ("max@example.com", "max@example.com")


def test_recipients_from_all_headers_without_duplicates() -> None:
    msg = _mail(
        To='"Paperless, Inbox" <Paperless+ACME@example.org>, office@example.org',
        Cc="jd@example.org, office@example.org",
        Delivered_To="paperless+acme@example.org",
        X_Original_To="paperless+acme@example.org",
    )
    assert recipients(msg) == ["paperless+acme@example.org", "office@example.org", "jd@example.org"]


def test_parse_mail_fields() -> None:
    info = parse_mail(_mail(_pdf(), Subject="Invoice 4711").as_bytes(), EXT)
    assert (info.message_id, info.subject, info.sender) == (
        "<id-1@example.com>",
        "Invoice 4711",
        "Max <max@example.com>",
    )
    assert info.recipients == ["paperless@example.org"]


def test_join_limited_drops_whole_addresses() -> None:
    addrs = [f"user{i:03d}@example.com" for i in range(20)]
    joined = join_limited(addrs)
    assert len(joined) <= 128
    assert joined.split(", ") == addrs[: len(joined.split(", "))]


@pytest.mark.parametrize(
    "addr,allow,expected",
    [
        ("a@x.de", [], True),
        ("a@x.de", ["a@x.de"], True),
        ("b@x.de", ["@x.de"], True),
        ("b@evil-x.de", ["@x.de"], False),
        ("b@y.de", ["a@x.de", "@x.de"], False),
    ],
)
def test_sender_allowlist(addr: str, allow: list[str], expected: bool) -> None:
    assert sender_allowed(addr, allow) is expected


def test_file_kind_fallbacks() -> None:
    assert file_kind("brief.docx", "application/octet-stream", b"PK\x03\x04") == "docx"
    assert file_kind("", "text/plain", b"hello") == "txt"
    assert file_kind("x", "message/rfc822", b"From: a") == "eml"


def test_safe_filename() -> None:
    assert safe_filename("../a/b:c\x00.pdf") == "_a_b_c_.pdf"


def test_folder_collisions() -> None:
    comps = [
        CompanyConfig(label="ACME", group="ACME", tag="ACME"),
        CompanyConfig(label="UMBRELLA-CORP", group="g", tag="t"),
    ]
    assert folder_collisions(comps, ["Processed", "No Attachment", "acme", "Umbrella.Corp", "Privat"]) == [
        "acme",
        "Umbrella.Corp",
        "Privat",
    ]


def test_imap_quote() -> None:
    assert imap_quote('Ohne "Anhang"') == '"Ohne \\"Anhang\\""'
