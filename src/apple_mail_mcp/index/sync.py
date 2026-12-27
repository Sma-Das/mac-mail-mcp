"""Disk ↔ index state reconciliation."""

from __future__ import annotations

import heapq
import logging
import sqlite3
from collections import Counter
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from pathlib import Path

from ..config import get_index_max_emails
from .disk import ScanErrors, iter_disk_fingerprints, parse_emlx_strict
from .schema import (
    CLEAR_PARSE_FAILURE_SQL,
    parse_failure_row,
    record_failure,
    trim_replication_log,
    upsert_email,
)

logger = logging.getLogger(__name__)

Progress = Callable[[int, int | None, str], None]  # (current, total, message)


@dataclass
class SyncResult:
    added: int
    deleted: int
    moved: int  # includes in-place updates
    errors: int

    @property
    def total_changes(self) -> int:
        return self.added + self.deleted + self.moved


_KEYED = """e.account = t.account AND e.mailbox = t.mailbox
            AND e.message_id = t.message_id"""
_NEW_SQL = f"""
    SELECT t.account, t.mailbox, t.message_id, t.emlx_path, t.file_mtime
    FROM temp.disk_inventory t LEFT JOIN emails e ON {_KEYED}
    WHERE e.rowid IS NULL ORDER BY COALESCE(t.file_mtime, 0) DESC
"""
_CHANGED_SQL = f"""
    SELECT t.account, t.mailbox, t.message_id, t.emlx_path
    FROM temp.disk_inventory t JOIN emails e ON {_KEYED}
    WHERE t.file_size IS NOT NULL AND (
        e.file_size IS NOT t.file_size OR e.file_mtime IS NOT t.file_mtime)
"""
_MOVED_SQL = f"""
    SELECT t.account, t.mailbox, t.message_id, t.emlx_path
    FROM temp.disk_inventory t JOIN emails e ON {_KEYED}
    WHERE e.emlx_path != t.emlx_path
      AND e.file_size IS t.file_size AND e.file_mtime IS t.file_mtime
"""
_DELETED_SQL = f"""
    SELECT e.account, e.mailbox, e.message_id, e.emlx_path
    FROM emails e LEFT JOIN temp.disk_inventory t ON {_KEYED}
    WHERE t.message_id IS NULL
"""


def _load_inventory(
    conn: sqlite3.Connection,
    mail_dir: Path,
    exclude_account_uuids: Collection[str] | None,
    errors: ScanErrors,
    progress: Progress,
) -> None:
    """Stream the walk into a TEMP table (never a dict of the whole store)."""
    conn.executescript("""
        DROP TABLE IF EXISTS temp.disk_inventory;
        CREATE TEMP TABLE disk_inventory (
            account TEXT, mailbox TEXT, message_id INTEGER, emlx_path TEXT,
            file_size INTEGER, file_mtime REAL,
            PRIMARY KEY(account, mailbox, message_id)
        ) WITHOUT ROWID;
    """)
    entries = iter_disk_fingerprints(mail_dir, exclude_account_uuids, errors)
    scanned = 0
    while batch := list(islice(entries, 5000)):
        conn.executemany(
            "INSERT OR REPLACE INTO temp.disk_inventory "
            "VALUES (?, ?, ?, ?, ?, ?)",
            batch,
        )
        scanned += len(batch)
        progress(scanned, None, f"Scanned {scanned} files...")


def sync_from_disk(
    conn: sqlite3.Connection,
    mail_dir: Path,
    progress_callback: Progress | None = None,
    exclude_account_uuids: Collection[str] | None = None,
) -> SyncResult:
    """Reconcile the index with the store, in one transaction.

    - new: parse + insert
    - changed (size/mtime differs or was never recorded): re-parse in place;
      catches rewrites and finished .partial.emlx downloads
    - moved (same fingerprint, new path): update the path
    - deleted: drop, except under dirs the walk couldn't read

    The per-mailbox cap is a rolling window: a newer message evicts the
    oldest. Per-message failures go to the DLQ, never abort.
    """
    progress = progress_callback or (lambda *_: None)
    progress(0, None, "Scanning disk inventory...")
    scan_errors = ScanErrors()
    _load_inventory(
        conn, mail_dir, exclude_account_uuids, scan_errors, progress
    )

    progress(0, None, "Computing diff...")
    new_rows, changed_rows, gone, moved_rows = (
        conn.execute(sql).fetchall()
        for sql in (_NEW_SQL, _CHANGED_SQL, _DELETED_SQL, _MOVED_SQL)
    )
    deleted_rows = [
        r
        for r in gone
        if not (r["emlx_path"] and scan_errors.covers(r["emlx_path"]))
    ]
    if len(deleted_rows) < len(gone):
        logger.warning(
            "Disk walk could not read %d director(ies); keeping %d "
            "indexed email(s) under them instead of deleting.",
            len(scan_errors),
            len(gone) - len(deleted_rows),
        )
    diff = (
        f"{len(new_rows)} new, {len(changed_rows)} changed, "
        f"{len(deleted_rows)} deleted, {len(moved_rows)} moved"
    )
    total = sum(map(len, (new_rows, changed_rows, deleted_rows, moved_rows)))
    progress(0, total, f"Syncing: {diff}")
    logger.info("Sync diff: %s", diff)

    errors = len(scan_errors)

    def ingest(row: sqlite3.Row) -> int | None:
        """Parse + upsert; rowid, or None after recording the failure."""
        nonlocal errors
        account, mailbox, path = (
            row["account"],
            row["mailbox"],
            row["emlx_path"],
        )
        try:
            rowid = upsert_email(
                conn, parse_emlx_strict(Path(path)), account, mailbox
            )
            conn.execute(CLEAR_PARSE_FAILURE_SQL, (path,))
            return rowid
        except Exception as e:
            logger.debug("Failed to index %s: %s", path, e)
            errors += 1
            record_failure(conn, parse_failure_row(path, account, mailbox, e))
            return None

    cap = get_index_max_emails()
    counts = Counter(
        {
            (r[0], r[1]): r[2]
            for r in conn.execute(
                "SELECT account, mailbox, COUNT(*) FROM emails "
                "GROUP BY account, mailbox"
            )
        }
    )
    skipped: Counter[tuple[str, str]] = Counter()
    # Full mailboxes only: heap of (mtime, epoch, rowid), oldest on top.
    oldest: dict[tuple[str, str], list[tuple]] = {}
    added = 0
    for done, row in enumerate(new_rows, 1):  # newest first
        box = (row["account"], row["mailbox"])
        mtime = row["file_mtime"] or 0
        heap = None
        if cap is not None and counts[box] >= cap:
            heap = oldest.get(box)
            if heap is None:
                heap = oldest[box] = [
                    tuple(r)
                    for r in conn.execute(
                        "SELECT COALESCE(file_mtime, 0), "
                        "COALESCE(date_epoch, 0), rowid FROM emails "
                        "WHERE account = ? AND mailbox = ?",
                        box,
                    )
                ]
                heapq.heapify(heap)
            if not heap or mtime <= heap[0][0]:
                skipped[box] += 1
                continue
        rowid = ingest(row)
        if rowid is not None:
            added += 1
            if heap is None:
                counts[box] += 1
            else:
                evicted = heapq.heapreplace(heap, (mtime, 0, rowid))
                conn.execute("DELETE FROM emails WHERE rowid = ?", evicted[2:])
        if done % 100 == 0:
            progress(done, total, f"Added {added} emails...")
    if skipped:
        logger.warning(
            "%d mailbox(es) hit cap (%d), %d older emails not indexed. "
            "Increase APPLE_MAIL_INDEX_MAX_EMAILS to index more.",
            len(skipped),
            cap,
            skipped.total(),
        )

    updated = 0
    for done, row in enumerate(changed_rows, len(new_rows) + 1):
        updated += ingest(row) is not None
        if done % 100 == 0:
            progress(done, total, f"Updated {updated} emails...")

    key = "account = ? AND mailbox = ? AND message_id = ?"
    conn.executemany(
        f"DELETE FROM emails WHERE {key}", [tuple(r)[:3] for r in deleted_rows]
    )
    conn.executemany(
        f"UPDATE emails SET emlx_path = ? WHERE {key}",
        [(r["emlx_path"], *tuple(r)[:3]) for r in moved_rows],
    )

    write_sync_state(
        conn,
        {
            (r[0], r[1])
            for rows in (new_rows, changed_rows, deleted_rows, moved_rows)
            for r in rows
        },
    )
    trim_replication_log(conn)
    conn.execute("DELETE FROM temp.disk_inventory")
    conn.commit()

    result = SyncResult(
        added=added,
        deleted=len(deleted_rows),
        moved=len(moved_rows) + updated,
        errors=errors,
    )
    progress(
        total,
        total,
        f"Sync complete: +{added} -{result.deleted} ~{result.moved}",
    )
    logger.info("Sync complete: %s", result)
    return result


def write_sync_state(
    conn: sqlite3.Connection, boxes: Collection[tuple[str, str]]
) -> None:
    """Stamp ``boxes`` with their counts, plus a global row that freshness
    checks read even when nothing changed.
    """
    now = datetime.now().isoformat()
    sql = """INSERT OR REPLACE INTO sync_state
             (account, mailbox, last_sync, message_count) VALUES (?, ?, ?, """
    conn.executemany(
        sql
        + "(SELECT COUNT(*) FROM emails WHERE account = ? AND mailbox = ?))",
        [(a, m, now, a, m) for a, m in boxes],
    )
    conn.execute(sql + "0)", ("_global", "_sync", now))


def enforce_mailbox_cap(
    conn: sqlite3.Connection, account: str, mailbox: str, cap: int
) -> None:
    """Evict a mailbox's oldest rows beyond ``cap``."""
    conn.execute(
        "DELETE FROM emails WHERE rowid IN ("
        "SELECT rowid FROM emails WHERE account = ?1 AND mailbox = ?2 "
        "ORDER BY COALESCE(file_mtime, 0), COALESCE(date_epoch, 0) "
        "LIMIT max(0, (SELECT COUNT(*) FROM emails "
        "WHERE account = ?1 AND mailbox = ?2) - ?3))",
        (account, mailbox, cap),
    )
