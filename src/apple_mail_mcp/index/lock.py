"""Single-index-writer flock (#106).

WAL serializes writes, not reconcilers: two processes each syncing/watching
one DB revert each other forever, and Claude Desktop spawns every MCP server
twice. The holder of ``<db_path>.lock`` is the writer; the rest run
index-passive and retry. Kernel-released on exit/crash, so no stale locks.
Orthogonal to ``read_only`` (gates mail mutations).
"""

import fcntl
import os
import time
from pathlib import Path

_POLL_INTERVAL_SEC = 0.2


class IndexLock:
    """The open fd IS the lock: keep the instance referenced while held."""

    def __init__(self, db_path: Path):
        self.lock_path = db_path.parent / (db_path.name + ".lock")
        self._fd: int | None = None

    def try_acquire(self) -> bool:
        """Non-blocking; True if acquired or already held here."""
        if self._fd is not None:
            return True
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def acquire(self, timeout: float) -> bool:
        """Poll until ``timeout`` seconds (flock has no native timeout)."""
        deadline = time.monotonic() + timeout
        while not self.try_acquire():
            if time.monotonic() >= deadline:
                return False
            time.sleep(_POLL_INTERVAL_SEC)
        return True

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> "IndexLock":
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()
