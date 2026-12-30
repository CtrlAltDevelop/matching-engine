"""An exclusive lock on a directory, held through an open file.

The operating system drops it when the process ends, however it ends, so there
is never a stale lock to clean up.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import BinaryIO

log = logging.getLogger(__name__)

if sys.platform == "win32":
    import msvcrt

    def _acquire(f: BinaryIO) -> None:
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)

    _TAKEN: tuple[type[OSError], ...] = (PermissionError,)
else:
    import fcntl

    def _acquire(f: BinaryIO) -> None:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    _TAKEN = (BlockingIOError,)


class DirectoryLockedError(RuntimeError):
    """Another process is using this directory."""


def lock_directory(root: Path) -> BinaryIO:
    """Lock ``root``, creating it if needed. Close the returned file to unlock."""
    root.mkdir(parents=True, exist_ok=True)
    f = (root / "lock").open("ab")
    try:
        _acquire(f)
    except _TAKEN as exc:
        f.close()
        raise DirectoryLockedError(f"{root} is in use by another process") from exc
    except OSError as exc:  # some network filesystems have no locks: run as before
        log.warning("%s cannot be locked: %s", root, exc)
    return f
