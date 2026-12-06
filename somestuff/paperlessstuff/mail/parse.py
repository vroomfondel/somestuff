"""Pure MIME parsing for the mail intake (no I/O).

Attachment selection follows Paperless-ngx 3.5.1 (``paperless_mail/mail.py`` on top of
imap_tools 1.15, rule "attachments only"):

* ``Message.walk()`` visits every part, including the inside of forwarded ``message/rfc822`` parts.
* ``multipart/*`` containers are skipped.
* A part is a candidate when it has a filename, a ``Content-ID`` or type ``message/rfc822``.
* Only ``Content-Disposition: attachment`` is consumed; inline parts are skipped.
* A forwarded mail attached as ``message/rfc822`` is consumed as ``.eml`` *and* its own
  attachments are consumed as separate documents.

Paperless decides the type with libmagic; here :func:`~somestuff.paperlessstuff.filetypes.file_kind`
(magic bytes, extension, content type) is checked against the configured extension list instead.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from email import message_from_bytes
from email.header import Header, decode_header, make_header
from email.message import Message
from email.utils import getaddresses, parseaddr

from somestuff.paperlessstuff.filetypes import RFC822, file_kind

FIELD_MAX = 128
RECIPIENT_HEADERS = ("Delivered-To", "X-Original-To", "To", "Cc")


@dataclass
class Attachment:
    """One consumable attachment.

    Attributes:
        filename: Decoded, sanitized file name.
        payload: Decoded content.
        kind: Detected type (extension without dot, ``eml`` for forwarded mails).
        content_type: Declared MIME type.
    """

    filename: str
    payload: bytes
    kind: str
    content_type: str


@dataclass
class Skipped:
    """A candidate part that is not consumed.

    Attributes:
        filename: File name or content type.
        reason: Why it is skipped.
    """

    filename: str
    reason: str


@dataclass
class MailInfo:
    """Everything the intake needs from one mail.

    Attributes:
        message_id: ``Message-ID`` header or ``-``.
        subject: Decoded subject (NFC).
        sender: ``Name <address>`` or the bare address.
        sender_address: Lower-case sender address.
        recipients: Lower-case addresses of Delivered-To, X-Original-To, To and Cc, without duplicates.
        attachments: Consumable attachments.
        skipped: Candidates that are not consumed.
    """

    message_id: str
    subject: str
    sender: str
    sender_address: str
    recipients: list[str]
    attachments: list[Attachment]
    skipped: list[Skipped] = field(default_factory=list)


def _fix_8bit(value: str) -> str:
    """Re-decode raw UTF-8 header bytes that the parser kept as surrogate escapes.

    Args:
        value: Header value.

    Returns:
        The value with 8-bit bytes decoded as UTF-8.
    """
    if any("\udc80" <= c <= "\udcff" for c in value):
        return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return value


def decode_words(value: str | Header | None) -> str:
    """Decode a header value with RFC 2047 encoded words and unfold it.

    Args:
        value: Raw header value, a :class:`~email.header.Header` or ``None``.

    Returns:
        The decoded text, ``""`` for ``None``.
    """
    if value is None:
        return ""
    text = re.sub(r"\r?\n(?=[ \t])", "", _fix_8bit(str(value)))
    try:
        return str(make_header(decode_header(text)))
    except (LookupError, UnicodeDecodeError, ValueError):
        return text


def _raw_8bit_param(part: Message, header: str, param: str) -> str | None:
    """Read a parameter from a header that carries raw UTF-8 bytes (``unknown-8bit``).

    Args:
        part: MIME part.
        header: Header name.
        param: Parameter name.

    Returns:
        The value, ``None`` when absent or still undecodable.
    """
    value: object = part.get(header)
    if not isinstance(value, Header):
        return None
    for chunk, charset in decode_header(value):
        if charset != "unknown-8bit" or not isinstance(chunk, bytes):
            continue
        hit = re.search(rf'(?:^|;)\s*{param}\s*=\s*"?([^";]+)"?', chunk.decode("utf-8", "replace"), re.I)
        if hit and "\ufffd" not in hit.group(1):
            return hit.group(1).strip()
    return None


def attachment_filename(part: Message) -> str:
    """Decoded file name: RFC 2231, RFC 2047 and raw UTF-8 (imap_tools' two attempts).

    Args:
        part: MIME part.

    Returns:
        The file name, ``""`` when there is none.
    """
    name = decode_words(part.get_filename())
    if "\ufffd" in name:
        name = (
            _raw_8bit_param(part, "Content-Disposition", "filename")
            or _raw_8bit_param(part, "Content-Type", "name")
            or name
        )
    return name


def _part_payload(part: Message) -> bytes:
    """Decoded content of a leaf part; a ``message/rfc822`` part yields the forwarded mail.

    Args:
        part: MIME part.

    Returns:
        The bytes, ``b""`` when empty.
    """
    inner: object = part.get_payload()
    if isinstance(inner, list):
        return b"".join(m.as_bytes() for m in inner if isinstance(m, Message))
    data: object = part.get_payload(decode=True)
    return data if isinstance(data, bytes) else b""


def _forwarded_subject(part: Message) -> str:
    """Subject of the mail inside a ``message/rfc822`` part.

    Args:
        part: The ``message/rfc822`` part.

    Returns:
        The decoded subject, ``""`` when missing.
    """
    inner: object = part.get_payload()
    if isinstance(inner, list) and inner and isinstance(inner[0], Message):
        return decode_words(inner[0].get("Subject"))
    return ""


def safe_filename(name: str) -> str:
    """Make a file name safe for upload.

    Args:
        name: Decoded file name.

    Returns:
        NFC name without path separators and control characters, at most 200 characters.
    """
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', "_", name).strip(" .")
    return name[:200]


def select_attachments(msg: Message, extensions: list[str]) -> tuple[list[Attachment], list[Skipped]]:
    """Select the attachments Paperless would consume.

    Args:
        msg: Parsed mail.
        extensions: Allowed types (extensions, ``eml`` for forwarded mails).

    Returns:
        Consumable attachments and skipped candidates.
    """
    allowed = {e.lower().lstrip(".") for e in extensions}
    found: list[Attachment] = []
    skipped: list[Skipped] = []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        ctype = part.get_content_type()
        raw_name = part.get_filename()
        if part.get("Content-ID") is None and raw_name is None and ctype != RFC822:
            continue
        filename = attachment_filename(part)
        disposition = part.get_content_disposition()
        if disposition != "attachment":
            skipped.append(Skipped(filename or ctype, f"disposition {disposition or '-'}"))
            continue
        if ctype == RFC822 and not filename:
            filename = f"{_forwarded_subject(part) or 'forwarded'}.eml"
        payload = _part_payload(part)
        kind = file_kind(filename, ctype, payload)
        if not payload:
            skipped.append(Skipped(filename or ctype, "empty"))
        elif kind not in allowed:
            skipped.append(Skipped(filename or ctype, f"type {kind or ctype}"))
        else:
            found.append(Attachment(safe_filename(filename) or f"attachment.{kind}", payload, kind, ctype))
    return found, skipped


def recipients(msg: Message) -> list[str]:
    """Collect recipient addresses, envelope headers first.

    Args:
        msg: Parsed mail.

    Returns:
        Lower-case addresses of Delivered-To, X-Original-To, To and Cc without duplicates.
    """
    raw: list[str] = []
    for h in RECIPIENT_HEADERS:
        raw.extend(_fix_8bit(str(v)) for v in msg.get_all(h) or [])
    out: list[str] = []
    for _name, addr in getaddresses(raw):
        addr = addr.strip().lower()
        if "@" in addr and addr not in out:
            out.append(addr)
    return out


def sender(msg: Message) -> tuple[str, str]:
    """Sender for display and for the allowlist.

    Args:
        msg: Parsed mail.

    Returns:
        ``("Name <address>", "address")``; without a display name both are the address.
    """
    name, addr = parseaddr(_fix_8bit(str(msg.get("From", ""))))
    name = decode_words(name).strip()
    addr = addr.strip()
    return (f"{name} <{addr}>" if name else addr), addr.lower()


def join_limited(items: list[str], limit: int = FIELD_MAX) -> str:
    """Join with ``", "`` and drop whole entries that do not fit.

    Args:
        items: Entries.
        limit: Maximum length (Paperless text fields hold 128 characters).

    Returns:
        The joined text.
    """
    out = ""
    for it in items:
        cand = f"{out}, {it}" if out else it
        if len(cand) > limit:
            break
        out = cand
    return out


def parse_mail(raw: bytes, extensions: list[str]) -> MailInfo:
    """Parse one RFC 5322 mail.

    Args:
        raw: Mail as fetched via ``BODY.PEEK[]``.
        extensions: Allowed attachment types.

    Returns:
        The extracted information.
    """
    msg = message_from_bytes(raw)
    display, addr = sender(msg)
    atts, skipped = select_attachments(msg, extensions)
    return MailInfo(
        message_id=decode_words(msg.get("Message-ID")).strip() or "-",
        subject=unicodedata.normalize("NFC", decode_words(msg.get("Subject")).strip()),
        sender=display,
        sender_address=addr,
        recipients=recipients(msg),
        attachments=atts,
        skipped=skipped,
    )


def sender_allowed(address: str, allowlist: list[str]) -> bool:
    """Check the sender against the allowlist.

    Args:
        address: Lower-case sender address.
        allowlist: Addresses or ``@domain`` suffixes; empty allows everybody.

    Returns:
        Whether the sender is allowed.
    """
    if not allowlist:
        return True
    for entry in allowlist:
        e = entry.strip().lower()
        if address == e or (e.startswith("@") and address.endswith(e)):
            return True
    return False
