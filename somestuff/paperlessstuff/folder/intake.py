"""Folder intake loop: ready files -> ``post_document`` -> consume task -> move the file.

Outcomes (the subfolder structure is kept):

* uploaded or duplicate -> ``<done_dir>/<YYYY-MM-DD>/<subfolder>/``
* consume task failed -> ``<error_dir>/<subfolder>/``
* unsupported file type -> ``<rejected_dir>/<subfolder>/``

A Paperless error leaves the file in place; it is ready again in the next scan and retried. The
relative subfolder goes into the text field ``Intake Folder``, so origin rules (``match_folder``)
and the segment rule can use it like the mail fields.
"""

import shutil
import threading
from datetime import date
from pathlib import Path, PurePosixPath

from loguru import logger as glogger

from somestuff.paperlessstuff.api import PaperlessError
from somestuff.paperlessstuff.config import FolderConfig
from somestuff.paperlessstuff.filetypes import file_kind
from somestuff.paperlessstuff.folder.scan import (
    FileState,
    expired_day_dirs,
    ready_files,
    scan_tree,
    subfolder,
    target_path,
    unique_path,
)
from somestuff.paperlessstuff.hook import Hook
from somestuff.paperlessstuff.upload import Uploader

logger = glogger.bind(classname="folder.intake")

RETRY = "retry"


class FolderIntake:
    """Polling folder intake bound to a :class:`~somestuff.paperlessstuff.hook.Hook`.

    In dry-run mode files are only logged (once each), nothing is uploaded or moved.

    Args:
        hook: Hook for the Paperless client, the context and the origin rules.
        settings: ``[folder]`` configuration.
        root: Intake root directory.
    """

    def __init__(self, hook: Hook, settings: FolderConfig, root: Path) -> None:
        self.hook = hook
        self.s = settings
        self.root = root
        self.dry_run = hook.dry_run
        self.previous: dict[PurePosixPath, FileState] = {}
        self.dry_logged: set[tuple[PurePosixPath, FileState]] = set()
        self.uploader = Uploader(hook, settings.task_timeout_seconds, "folder")
        self.allowed = {e.lower().lstrip(".") for e in settings.extensions}

    def move(self, rel: PurePosixPath, base: str, day: date | None = None) -> Path:
        """Move a file below a hidden target directory.

        Args:
            rel: Path relative to the root.
            base: Target directory name.
            day: Date level for the done directory.

        Returns:
            The new path.
        """
        target = unique_path(target_path(self.root, base, rel, day))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(self.root / rel, target)
        return target

    def handle(self, rel: PurePosixPath, state: FileState) -> str:
        """Process one ready file.

        Args:
            rel: Path relative to the root.
            state: Its state in this scan.

        Returns:
            The target directory name, or ``dry-run``.

        Raises:
            PaperlessError: Upload failed; the file stays for a retry.
            OSError: Reading or moving failed.
        """
        payload = (self.root / rel).read_bytes()
        folder = subfolder(rel)
        kind = file_kind(rel.name, "", payload)
        head = f"file={rel.as_posix()} folder={folder or '-'}"
        if kind not in self.allowed:
            target, detail = self.s.rejected_dir, f"type {kind or 'unknown'} not supported"
        elif self.dry_run:
            target, detail = "dry-run", f"DRY-RUN upload ({kind})"
        else:
            result = self.uploader.upload(
                rel.name, payload, title=None, tags=self.s.tags, fields={self.s.field: folder}
            )
            target = self.s.error_dir if result.failed else self.s.done_dir
            detail = result.describe()
        if self.dry_run:
            if (rel, state) not in self.dry_logged:
                self.dry_logged.add((rel, state))
                logger.info(f"{head} -> {target} (dry-run) | {detail}")
            return "dry-run"
        day = date.today() if target == self.s.done_dir else None
        moved = self.move(rel, target, day)
        level = "WARNING" if target != self.s.done_dir else "INFO"
        logger.log(level, f"{head} -> {moved.relative_to(self.root).as_posix()} | {detail}")
        return target

    def cleanup(self) -> None:
        """Delete date folders in the done directory that are past the retention."""
        if self.dry_run:
            return
        for d in expired_day_dirs(self.root / self.s.done_dir, date.today(), self.s.retention_days):
            shutil.rmtree(d, ignore_errors=True)
            logger.info(f"folder: {d.relative_to(self.root).as_posix()} deleted (retention {self.s.retention_days} d)")

    def run_once(self) -> dict[str, int]:
        """One scan: process the files that are ready.

        Returns:
            Target directory (``retry``, ``dry-run``) -> number of files.
        """
        current = scan_tree(self.root, self.s.ignore)
        stats: dict[str, int] = {}
        for rel in ready_files(current, self.previous):
            try:
                target = self.handle(rel, current[rel])
            except (PaperlessError, OSError) as e:
                logger.error(f"file={rel.as_posix()}: left in place, error: {e}")
                target = RETRY
            stats[target] = stats.get(target, 0) + 1
        self.previous = current
        self.cleanup()
        return stats

    def loop(self, stop: threading.Event) -> None:
        """Scan every ``interval_seconds`` until ``stop`` is set.

        Args:
            stop: Stop signal.
        """
        logger.info(f"folder: {self.root}, every {self.s.interval_seconds}s, dry_run={self.dry_run}")
        while not stop.is_set():
            try:
                if not self.root.is_dir():
                    logger.error(f"folder: {self.root} does not exist")
                else:
                    stats = {k: v for k, v in self.run_once().items() if k != "dry-run"}
                    if stats:
                        logger.info(f"folder: pass {stats}")
            except Exception as e:
                logger.error(f"folder: {type(e).__name__}: {e}")
            stop.wait(self.s.interval_seconds)
