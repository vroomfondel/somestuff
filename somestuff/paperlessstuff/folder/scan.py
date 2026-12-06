"""Pure helpers of the folder intake (file system reads only, no writes).

NFS offers no inotify, so the root is polled. A file is ready once size and mtime are equal in two
consecutive scans. Directories whose name starts with ``.`` (the intake's own target folders among
them) and files matching an ignore pattern are never read.
"""

import os
import re
from dataclasses import dataclass
from datetime import date, timedelta
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

DAY_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class FileState:
    """Size and modification time of a file in one scan.

    Attributes:
        size: Size in bytes.
        mtime_ns: Modification time in nanoseconds.
    """

    size: int
    mtime_ns: int


def is_ignored(name: str, patterns: list[str]) -> bool:
    """Check a file name against glob patterns (case-sensitive).

    Args:
        name: File name without directory.
        patterns: Patterns such as ``.*``, ``*.tmp``, ``*.part``, ``~*``.

    Returns:
        Whether the file is ignored.
    """
    return any(fnmatchcase(name, p) for p in patterns)


def scan_tree(root: Path, patterns: list[str]) -> dict[PurePosixPath, FileState]:
    """List all candidate files below the root.

    Args:
        root: Intake root.
        patterns: Ignore patterns for file names.

    Returns:
        Relative path -> state; hidden directories are pruned.
    """
    found: dict[PurePosixPath, FileState] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            if is_ignored(name, patterns):
                continue
            path = Path(dirpath) / name
            try:
                st = path.stat()
            except OSError:
                continue
            if not path.is_file():
                continue
            found[PurePosixPath(path.relative_to(root).as_posix())] = FileState(st.st_size, st.st_mtime_ns)
    return found


def ready_files(
    current: dict[PurePosixPath, FileState], previous: dict[PurePosixPath, FileState]
) -> list[PurePosixPath]:
    """Files whose size and mtime did not change since the previous scan.

    Args:
        current: This scan.
        previous: The scan before.

    Returns:
        Ready files in path order.
    """
    return sorted(p for p, st in current.items() if previous.get(p) == st)


def subfolder(rel: PurePosixPath) -> str:
    """Relative subfolder of a file.

    Args:
        rel: Path relative to the root.

    Returns:
        ``acme/invoices`` for ``acme/invoices/a.pdf``, ``""`` in the root.
    """
    parent = rel.parent.as_posix()
    return "" if parent == "." else parent


def target_path(root: Path, base: str, rel: PurePosixPath, day: date | None = None) -> Path:
    """Target of a moved file; the subfolder structure is kept.

    Args:
        root: Intake root.
        base: Hidden target directory (``.processed``, ``.error``, ``.rejected``).
        rel: Path relative to the root.
        day: Date folder level, for ``.processed``.

    Returns:
        ``root/base[/YYYY-MM-DD]/<subfolder>/<name>``.
    """
    target = root / base
    if day is not None:
        target = target / day.isoformat()
    return target / rel


def unique_path(path: Path) -> Path:
    """Path that does not exist yet: ``name (1).pdf``, ``name (2).pdf``, ...

    Args:
        path: Desired path.

    Returns:
        The path itself or the first free variant.
    """
    if not path.exists():
        return path
    n = 1
    while True:
        cand = path.with_name(f"{path.stem} ({n}){path.suffix}")
        if not cand.exists():
            return cand
        n += 1


def expired_day_dirs(done_root: Path, today: date, retention_days: int) -> list[Path]:
    """Date folders below ``.processed`` older than the retention.

    Args:
        done_root: The ``.processed`` directory.
        today: Current date.
        retention_days: Days to keep; ``0`` keeps everything.

    Returns:
        Directories to delete.
    """
    if retention_days <= 0 or not done_root.is_dir():
        return []
    limit = today - timedelta(days=retention_days)
    out: list[Path] = []
    for d in sorted(done_root.iterdir()):
        if d.is_dir() and DAY_DIR.match(d.name) and date.fromisoformat(d.name) < limit:
            out.append(d)
    return out
