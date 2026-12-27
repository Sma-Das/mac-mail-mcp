"""Parse the whole store for a full build, optionally across processes.

MIME parsing dominates a build and scales with cores; writes stay in the
caller. Results keep walk order, so parallel and serial builds are identical.
Workers use ``spawn`` (re-imports ``__main__``): opt-in, see build_from_disk.
"""

from __future__ import annotations

import logging
import os
from collections import deque
from collections.abc import Collection, Iterator
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from itertools import chain, islice
from pathlib import Path

from . import disk
from .disk import AttachmentInfo
from .schema import email_row_from_parsed, parse_failure_row

logger = logging.getLogger(__name__)

_CHUNK_FILES = 64
_MIN_PARALLEL_FILES = 1000  # below this, worker startup dominates
_MAX_WORKERS = 6  # beyond this, the single SQLite writer is the bottleneck

_File = tuple[str, str, str]  # (account, mailbox, path)


@dataclass
class ParsedFile:
    """One file, ready to insert: an email row or a DLQ row."""

    account: str
    mailbox: str
    row: tuple | None = None
    attachments: list[AttachmentInfo] = field(default_factory=list)
    failure: tuple | None = None


def default_workers() -> int:
    """Worker count for a CLI build: leave cores for everything else."""
    return max(1, min(_MAX_WORKERS, (os.cpu_count() or 1) // 2))


def _parse_files(files: list[_File]) -> list[ParsedFile]:
    out = []
    for account, mailbox, path in files:
        try:
            parsed = disk.parse_emlx_strict(Path(path))
            out.append(
                ParsedFile(
                    account,
                    mailbox,
                    row=email_row_from_parsed(parsed, account, mailbox),
                    attachments=parsed.attachments or [],
                )
            )
        except Exception as e:  # one bad file must not stop a build
            out.append(
                ParsedFile(
                    account,
                    mailbox,
                    failure=parse_failure_row(path, account, mailbox, e),
                )
            )
    return out


def parse_store(
    mail_dir: Path,
    *,
    exclude_account_uuids: Collection[str] | None = None,
    workers: int = 1,
) -> Iterator[ParsedFile]:
    """Yield every message in the store, parsed, in walk order."""
    files: Iterator[_File] = (
        (account, mailbox, path)
        for account, mailbox, _id, path in disk.iter_disk_inventory(
            mail_dir, exclude_account_uuids
        )
    )
    if workers > 1:
        head = list(islice(files, _MIN_PARALLEL_FILES))
        if len(head) == _MIN_PARALLEL_FILES:
            yield from _parse_parallel(chain(head, files), workers)
            return
        files = iter(head)
    while chunk := list(islice(files, _CHUNK_FILES)):
        yield from _parse_files(chunk)


def _parse_parallel(
    files: Iterator[_File], workers: int
) -> Iterator[ParsedFile]:
    from concurrent.futures import Future, ProcessPoolExecutor
    from multiprocessing import get_context

    pool = ProcessPoolExecutor(workers, mp_context=get_context("spawn"))
    # A bounded queue: parsed bodies must not pile up in memory when the
    # writer is slower than the workers.
    pending: deque[tuple[list[_File], Future | None]] = deque()
    broken = False

    def submit_next() -> bool:
        nonlocal broken
        chunk = list(islice(files, _CHUNK_FILES))
        if not chunk:
            return False
        future = None
        if not broken:
            try:
                future = pool.submit(_parse_files, chunk)
            except BrokenProcessPool:
                broken = True
        pending.append((chunk, future))
        return True

    try:
        while len(pending) < workers * 3 and submit_next():
            pass
        while pending:
            chunk, future = pending.popleft()
            result = None
            if future is not None:
                try:
                    result = future.result()
                except BrokenProcessPool:
                    if not broken:
                        logger.warning(
                            "Parser workers died; continuing in-process"
                        )
                    broken = True
            # Without a usable worker, parse here: slower, same result.
            yield from result if result is not None else _parse_files(chunk)
            submit_next()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
