"""File type detection without libmagic: magic bytes, then extension, then content type."""

import mimetypes
from pathlib import PurePath

RFC822 = "message/rfc822"
MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"%PDF", "pdf"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"GIF8", "gif"),
    (b"II*\x00", "tif"),
    (b"MM\x00*", "tif"),
    (b"BM", "bmp"),
    (b"{\\rtf", "rtf"),
)
HEIF_BRANDS = (b"heic", b"heix", b"mif1", b"msf1", b"heim", b"heis")


def sniff(payload: bytes) -> str | None:
    """Detect a file type from magic bytes.

    Args:
        payload: File content (the first 16 bytes suffice).

    Returns:
        The extension or ``None``.
    """
    for sig, kind in MAGIC:
        if payload.startswith(sig):
            return kind
    if payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return "webp"
    if payload[4:8] == b"ftyp" and payload[8:12] in HEIF_BRANDS:
        return "heic"
    return None


def file_kind(filename: str, content_type: str, payload: bytes) -> str:
    """Determine the file type: forwarded mail, magic bytes, extension, content type.

    Args:
        filename: File name.
        content_type: Declared MIME type, ``""`` when unknown.
        payload: File content.

    Returns:
        Extension without dot, ``""`` when unknown.
    """
    if content_type == RFC822:
        return "eml"
    sniffed = sniff(payload)
    if sniffed:
        return sniffed
    ext = PurePath(filename).suffix.lower().lstrip(".")
    if ext:
        return ext
    return (mimetypes.guess_extension(content_type) or "").lstrip(".") if content_type else ""
