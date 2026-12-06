"""IMAP intake loop: attachments -> ``post_document`` -> consume task -> move the mail.

One connection stays open. After a full pass over the inbox the loop waits with IMAP IDLE
(RFC 2177, ``imaplib.IMAP4.idle``) for new mail, or polls when IDLE is off or unsupported. Every outcome
moves the mail (``UID MOVE``, otherwise ``COPY`` + ``\\Deleted`` + ``EXPUNGE``):

* uploaded or duplicate -> ``folder_done``
* no consumable attachment -> ``folder_no_attachment``
* consume task failed -> ``folder_error``
* sender outside the allowlist -> ``folder_rejected``

A Paperless or IMAP error leaves the mail in the inbox; the next pass retries it. Files already in
Paperless (same SHA-256 checksum) are not uploaded again, so a retry or restart creates no duplicates.
"""

import imaplib
import re
import ssl
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from loguru import logger as glogger

from somestuff.paperlessstuff.api import PaperlessError
from somestuff.paperlessstuff.config import CompanyConfig, MailConfig
from somestuff.paperlessstuff.hook import Hook, norm_key
from somestuff.paperlessstuff.mail.parse import join_limited, parse_mail, sender_allowed
from somestuff.paperlessstuff.upload import Uploader

logger = glogger.bind(classname="mail.intake")

RETRY = "retry"


@dataclass(frozen=True)
class ImapCredentials:
    """IMAP account from the environment.

    Attributes:
        host: Server name.
        user: Login.
        password: Password (not shown in ``repr``).
    """

    host: str
    user: str
    password: str = field(repr=False)


def folder_collisions(companies: list[CompanyConfig], folders: list[str]) -> list[str]:
    """Find target folders that a plus detail could address (Dovecot ``lmtp_save_to_detail_mailbox``).

    Args:
        companies: Company mapping.
        folders: Target folder names.

    Returns:
        Folders whose normalized name equals a company key or ``private``/``privat``.
    """
    keys = {"private", "privat"}
    for c in companies:
        keys.update({norm_key(c.label), norm_key(c.tag)})
    return [f for f in folders if norm_key(f) in keys]


def imap_quote(name: str) -> str:
    """Quote a mailbox name for IMAP.

    Args:
        name: ASCII mailbox name.

    Returns:
        The quoted string.
    """
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _first_bytes(data: Sequence[object]) -> bytes:
    """Body bytes of a ``FETCH`` answer.

    Args:
        data: Answer data of ``imaplib``.

    Returns:
        The literal of the first response, ``b""`` if missing.
    """
    first = data[0] if data else None
    if isinstance(first, tuple) and len(first) > 1 and isinstance(first[1], bytes):
        return first[1]
    return b""


def _uids(data: Sequence[object]) -> list[str]:
    """UIDs of a ``UID SEARCH`` answer.

    Args:
        data: Answer data of ``imaplib``.

    Returns:
        The UIDs as strings.
    """
    first = data[0] if data else None
    return first.decode().split() if isinstance(first, bytes) else []


class MailIntake:
    """IMAP mail intake bound to a :class:`~somestuff.paperlessstuff.hook.Hook`.

    In dry-run mode the inbox is opened read-only, nothing is uploaded or moved.

    Args:
        hook: Hook for the Paperless client, the context and the origin rules.
        settings: ``[mail]`` configuration with environment overrides applied.
        credentials: IMAP account.
    """

    def __init__(self, hook: Hook, settings: MailConfig, credentials: ImapCredentials) -> None:
        self.hook = hook
        self.s = settings
        self.cred = credentials
        self.dry_run = hook.dry_run
        self.delimiter = settings.delimiter
        self.known_folders: set[str] = set()
        self.uploader = Uploader(hook, settings.task_timeout_seconds, "mail")

    def connect(self) -> imaplib.IMAP4:
        """Open, secure and log in; detect the delimiter unless configured.

        Returns:
            The logged-in connection.
        """
        ctx = ssl.create_default_context()
        m: imaplib.IMAP4
        if self.s.security == "tls":
            m = imaplib.IMAP4_SSL(self.cred.host, self.s.effective_port, ssl_context=ctx, timeout=60)
        else:
            m = imaplib.IMAP4(self.cred.host, self.s.effective_port, timeout=60)
            if self.s.security == "starttls":
                m.starttls(ssl_context=ctx)
        m.login(self.cred.user, self.cred.password)
        typ, caps = m.capability()
        if typ == "OK" and caps and isinstance(caps[0], bytes):
            # Dovecot announces MOVE/IDLE only after login; imaplib keeps the pre-login list.
            m.capabilities = tuple(caps[0].decode().upper().split())
        if not self.delimiter:
            typ, data = m.list('""', '""')
            first = data[0] if typ == "OK" and data else None
            hit = re.search(rb'\) "(.)"', first) if isinstance(first, bytes) else None
            found = hit.group(1) if hit else None
            self.delimiter = found.decode() if isinstance(found, bytes) else "."
        return m

    def server_name(self, folder: str) -> str:
        """Translate ``/`` in a configured folder name to the server delimiter.

        Args:
            folder: Configured name.

        Returns:
            Name on the server.
        """
        return folder.replace("/", self.delimiter) if self.delimiter else folder

    def ensure_folder(self, m: imaplib.IMAP4, folder: str) -> None:
        """Create a target folder when it is missing.

        Args:
            m: Connection.
            folder: Configured name.

        Raises:
            imaplib.IMAP4.error: ``CREATE`` failed.
        """
        name = self.server_name(folder)
        if name in self.known_folders:
            return
        typ, data = m.list('""', imap_quote(name))
        if typ != "OK" or not data or data[0] is None:
            typ, data = m.create(imap_quote(name))
            if typ != "OK":
                raise imaplib.IMAP4.error(f"CREATE {name}: {data}")
            logger.info(f"mail: folder '{name}' created")
        self.known_folders.add(name)

    def move(self, m: imaplib.IMAP4, uid: str, folder: str) -> None:
        """Move one mail, with ``MOVE`` or ``COPY`` + ``\\Deleted`` + ``EXPUNGE``.

        Args:
            m: Connection with the inbox selected read-write.
            uid: Message UID.
            folder: Configured target name.

        Raises:
            imaplib.IMAP4.error: The server refused.
        """
        self.ensure_folder(m, folder)
        target = imap_quote(self.server_name(folder))
        if "MOVE" in m.capabilities:
            typ, data = m.uid("MOVE", uid, target)
            if typ != "OK":
                raise imaplib.IMAP4.error(f"MOVE {uid} -> {folder}: {data}")
            return
        typ, data = m.uid("COPY", uid, target)
        if typ != "OK":
            raise imaplib.IMAP4.error(f"COPY {uid} -> {folder}: {data}")
        m.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)")
        if "UIDPLUS" in m.capabilities:
            m.uid("EXPUNGE", uid)
        else:
            m.expunge()

    def handle(self, m: imaplib.IMAP4, uid: str, raw: bytes) -> str:
        """Process one mail and move it.

        Args:
            m: Connection.
            uid: Message UID.
            raw: Full mail.

        Returns:
            The target folder.
        """
        info = parse_mail(raw, self.s.extensions)
        head = f"mail uid={uid} message-id={info.message_id} from={info.sender_address or '-'}"
        if not sender_allowed(info.sender_address, self.s.allowed_senders):
            target, detail = self.s.folder_rejected, "sender not allowed"
        elif not info.attachments:
            skipped = ", ".join(f"{s.filename} ({s.reason})" for s in info.skipped)
            target, detail = self.s.folder_no_attachment, "no attachment" + (f": {skipped}" if skipped else "")
        elif self.dry_run:
            target = self.s.folder_done
            detail = "DRY-RUN " + ", ".join(f"{a.filename} ({a.kind})" for a in info.attachments)
        else:
            fields = {
                self.s.fields.subject: info.subject,
                self.s.fields.sender: info.sender,
                self.s.fields.recipients: join_limited(info.recipients),
            }
            results = [
                self.uploader.upload(a.filename, a.payload, title=info.subject or None, tags=self.s.tags, fields=fields)
                for a in info.attachments
            ]
            target = self.s.folder_error if any(r.failed for r in results) else self.s.folder_done
            detail = ", ".join(r.describe() for r in results)
        if not self.dry_run:
            self.move(m, uid, target)
        level = "WARNING" if target in (self.s.folder_error, self.s.folder_rejected) else "INFO"
        logger.log(level, f"{head} -> {target}{' (dry-run)' if self.dry_run else ''} | {detail}")
        return target

    def process_inbox(self, m: imaplib.IMAP4) -> dict[str, int]:
        """One pass over the inbox.

        Args:
            m: Connection.

        Returns:
            Target folder (or ``retry``) -> number of mails.

        Raises:
            imaplib.IMAP4.error: ``SELECT`` failed.
        """
        typ, data = m.select(imap_quote(self.server_name(self.s.inbox)), readonly=self.dry_run)
        if typ != "OK":
            raise imaplib.IMAP4.error(f"SELECT {self.s.inbox}: {data}")
        crit = "ALL"
        if self.s.max_age_days > 0:
            since = datetime.now(timezone.utc) - timedelta(days=self.s.max_age_days)
            crit = f"SINCE {since.strftime('%d-%b-%Y')}"
        typ, data = m.uid("SEARCH", crit)
        stats: dict[str, int] = {}
        for uid in _uids(data) if typ == "OK" else []:
            typ, fetched = m.uid("FETCH", uid, "(BODY.PEEK[])")
            raw = _first_bytes(fetched) if typ == "OK" else b""
            if not raw:
                logger.error(f"mail uid={uid}: FETCH failed ({typ})")
                continue
            try:
                target = self.handle(m, uid, raw)
            except (PaperlessError, OSError) as e:
                logger.error(f"mail uid={uid}: stays in {self.s.inbox}, error: {e}")
                target = RETRY
            stats[target] = stats.get(target, 0) + 1
        return stats

    def idle_available(self, m: imaplib.IMAP4) -> bool:
        """IDLE is configured and offered by the server.

        Args:
            m: Connection.

        Returns:
            Whether to wait with IDLE.
        """
        return self.s.idle and "IDLE" in m.capabilities

    def wait_for_mail(self, m: imaplib.IMAP4, stop: threading.Event) -> None:
        """Wait for new mail: IDLE until ``EXISTS`` or timeout, else sleep one poll interval.

        Args:
            m: Connection with the inbox selected.
            stop: Stop signal.
        """
        if not self.idle_available(m):
            stop.wait(self.s.interval_seconds)
            return
        with m.idle(duration=self.s.idle_seconds) as idler:
            for typ, _data in idler:
                if typ in ("EXISTS", "RECENT") or stop.is_set():
                    break

    def loop(self, stop: threading.Event) -> None:
        """Run until ``stop`` is set; reconnects after errors.

        Args:
            stop: Stop signal.
        """
        collisions = folder_collisions(self.hook.cfg.companies, self.s.target_folders)
        if collisions:
            logger.error(f"mail: folders {collisions} collide with company plus details, mail intake disabled")
            return
        while not stop.is_set():
            m: imaplib.IMAP4 | None = None
            try:
                m = self.connect()
                mode = "idle" if self.idle_available(m) else f"poll {self.s.interval_seconds}s"
                logger.info(
                    f"mail: connected {self.cred.host}:{self.s.effective_port} ({self.s.security}, {mode}, "
                    f"delimiter '{self.delimiter}', dry_run={self.dry_run})"
                )
                while not stop.is_set():
                    stats = self.process_inbox(m)
                    if stats:
                        logger.info(f"mail: pass {stats}")
                    if stats.get(RETRY) or (stats and self.dry_run):
                        stop.wait(self.s.interval_seconds)
                    elif not stats:
                        self.wait_for_mail(m, stop)
            except Exception as e:
                logger.error(f"mail: {type(e).__name__}: {e}")
            finally:
                if m is not None:
                    try:
                        m.logout()
                    except Exception:
                        pass
            stop.wait(self.s.interval_seconds)
