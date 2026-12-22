"""Small filesystem helpers shared by the stages: a rename that waits out a virus scanner,
and a single-instance lock that the OS releases if hkmap crashes."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

_sleep = time.sleep  # tests replace it


def replace_retry(src: Path, dst: Path, tries: int = 5, wait: float = 1.0) -> None:
    """os.replace, retried on PermissionError.

    On Windows, Defender often holds a freshly written 2 GB zip (or a new folder) open for a
    few seconds, and the rename fails with "access denied" although nothing is wrong.
    """
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            _sleep(wait)


class Busy(RuntimeError):
    pass


class InstanceLock:
    """Exclusive lock on <path> for the life of the process; a second hkmap fails fast.

    Uses fcntl.flock / msvcrt.locking, so a crashed run leaves no stale lock behind. The file
    is created once and never rewritten, so a no-op re-run writes nothing.
    """

    def __init__(self, path: Path):
        self.path = path
        self.fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            self.fh = None
            raise Busy(f"another hkmap is running (lock {self.path}); wait for it to finish")
        return self

    def __exit__(self, *exc):
        if self.fh is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        self.fh.close()
        self.fh = None
