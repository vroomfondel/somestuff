"""Folder intake of paperless-hook.

* :mod:`somestuff.paperlessstuff.folder.scan` — pure helpers: scan, readiness across two scans,
  ignore patterns, target paths, retention.
* :mod:`somestuff.paperlessstuff.folder.intake` — polling loop, upload via ``post_document``, move.
"""

from somestuff.paperlessstuff.folder.intake import FolderIntake
from somestuff.paperlessstuff.folder.scan import FileState, ready_files, scan_tree

__all__ = ["FileState", "FolderIntake", "ready_files", "scan_tree"]
