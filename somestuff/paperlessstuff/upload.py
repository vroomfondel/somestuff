"""Shared upload path of the mail and folder intake.

Per file: skip it when Paperless already has the same SHA-256 checksum (retry/restart safe), else
``post_document`` with title, tags and text custom fields, wait for the consume task and apply the
origin rules to the new document right away (the ``/added`` webhook may run before the consume
transaction commits).
"""

import hashlib
import json
import time
from dataclasses import dataclass

from loguru import logger as glogger

from somestuff.paperlessstuff.api import DocumentId, PaperlessError, TaskObject
from somestuff.paperlessstuff.hook import Hook

logger = glogger.bind(classname="upload")

FIELD_MAX = 128
FINAL_TASK_STATES = ("SUCCESS", "FAILURE", "REVOKED")
NEW = "new"
KNOWN = "known"
DUPLICATE = "duplicate"
DONE_NO_DOC = "ok"
FAILED = "failed"


@dataclass
class Upload:
    """Outcome of one file.

    Attributes:
        filename: File name.
        status: ``new``, ``known``, ``duplicate``, ``ok`` or ``failed``.
        doc_id: New, existing or duplicate document id.
        detail: Task result or rule notes.
    """

    filename: str
    status: str
    doc_id: int | None = None
    detail: str = ""

    @property
    def failed(self) -> bool:
        """The consume task failed."""
        return self.status == FAILED

    def describe(self) -> str:
        """One log fragment.

        Returns:
            ``name: status doc=<id> (detail)``.
        """
        doc = f" doc={self.doc_id}" if self.doc_id else ""
        detail = f" ({self.detail})" if self.detail else ""
        return f"{self.filename}: {self.status}{doc}{detail}"


class Uploader:
    """Uploads files for an intake and waits for Paperless.

    Args:
        hook: Hook for client, context and origin rules.
        task_timeout_seconds: Maximum wait for one consume task.
        source: Trigger name for the origin rule log line (``mail``, ``folder``).
    """

    def __init__(self, hook: Hook, task_timeout_seconds: int, source: str) -> None:
        self.hook = hook
        self.timeout = task_timeout_seconds
        self.source = source

    def wait_task(self, task_id: str) -> TaskObject:
        """Poll ``tasks/?task_id=`` until the consume task is finished.

        Args:
            task_id: Task id from ``post_document``.

        Returns:
            The finished task.

        Raises:
            PaperlessError: Timeout or request failure.
        """
        deadline = time.monotonic() + self.timeout
        delay = 2.0
        while True:
            tasks = self.hook.api.get_list("tasks/", TaskObject, {"task_id": task_id})
            if tasks and tasks[0].status.upper() in FINAL_TASK_STATES:
                return tasks[0]
            if time.monotonic() > deadline:
                raise PaperlessError(f"task {task_id}: timeout after {self.timeout}s")
            time.sleep(delay)
            delay = min(delay * 1.5, 15.0)

    def upload(
        self,
        filename: str,
        payload: bytes,
        *,
        title: str | None,
        tags: list[str],
        fields: dict[str, str],
    ) -> Upload:
        """Upload one file unless Paperless already has it.

        Args:
            filename: File name sent to Paperless.
            payload: Content.
            title: Document title; ``None`` lets Paperless use the file name.
            tags: Tag names; missing tags are logged and left out.
            fields: Text custom field name -> value; truncated to 128 characters, missing fields logged.

        Returns:
            The outcome.

        Raises:
            PaperlessError: Upload or polling failed; the caller retries later.
        """
        with self.hook.lock:
            ctx = self.hook.get_ctx()
        checksum = hashlib.sha256(payload).hexdigest()
        known = self.hook.api.get_list("documents/", DocumentId, {"checksum__iexact": checksum, "fields": "id"})
        if known:
            return Upload(filename, KNOWN, known[0].id)
        form: list[tuple[str, str]] = []
        if title:
            form.append(("title", title[:FIELD_MAX]))
        tag_ids = ctx.tag_ids
        for name in tags:
            if name in tag_ids:
                form.append(("tags", str(tag_ids[name])))
            else:
                logger.warning(f"{self.source}: tag '{name}' does not exist")
        values: dict[str, str] = {}
        for name, value in fields.items():
            fid = ctx.field_ids.get(name)
            if fid is None:
                logger.warning(f"{self.source}: field '{name}' does not exist, not set")
            elif value:
                values[str(fid)] = value[:FIELD_MAX]
        if values:
            form.append(("custom_fields", json.dumps(values, ensure_ascii=False)))
        task = self.wait_task(self.hook.api.post_document(filename, payload, form))
        status = task.status.upper()
        result = task.result or ""
        if status == "FAILURE" and (task.duplicate_documents or "duplicate" in result.lower()):
            return Upload(filename, DUPLICATE, task.related_document, result)
        if status != "SUCCESS":
            return Upload(filename, FAILED, None, result or status)
        if task.related_document is None:
            return Upload(filename, DONE_NO_DOC, None, result)
        try:
            d = self.hook.process_doc(task.related_document, self.source, origin=True)
            note = "; ".join(d.notes)
        except Exception as e:
            note = f"hook error {e} (the sweep catches up)"
        return Upload(filename, NEW, task.related_document, note)
