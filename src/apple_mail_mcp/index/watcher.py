"""Live index updates from filesystem events (watchfiles), batched on a
background thread with its own connection.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Collection
from pathlib import Path

from ..config import (
    get_index_exclude_mailboxes,
    get_index_include_mailboxes,
    get_index_max_emails,
)
from .disk import (
    EmlxEmail,
    EmlxParseError,
    find_mail_directory,
    mailbox_indexable,
    parse_emlx_location,
    parse_emlx_strict,
)
from .schema import (
    CLEAR_PARSE_FAILURE_SQL,
    create_connection,
    parse_failure_row,
    record_failure,
    upsert_email,
)
from .sync import enforce_mailbox_cap, sync_from_disk

logger = logging.getLogger(__name__)

MAX_PENDING_CHANGES = 10000  # beyond this, fall back to a full sync
FILE_RETRY_DELAY_MS = 200  # in-batch retries for files Mail is still writing
MAX_FILE_RETRIES = 3
MAX_REQUEUES = 5  # next-batch retries before the DLQ

_Key = tuple[str, str, int]  # (account, mailbox, message_id)


class IndexWatcher:
    def __init__(
        self,
        db_path: Path,
        on_update: Callable[[int, int], None] | None = None,
        debounce_ms: int = 500,
        exclude_account_uuids: Collection[str] | None = None,
    ):
        self.db_path = db_path
        self.on_update = on_update  # (added, deleted) after each batch
        self.debounce_ms = debounce_ms
        self._exclude_account_uuids = exclude_account_uuids or set()
        self._exclude_mailboxes = get_index_exclude_mailboxes()
        self._include_mailboxes = get_index_include_mailboxes()
        self._max_per_mailbox = get_index_max_emails()
        self._mail_dir: Path | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending_adds: dict[_Key, Path] = {}
        self._pending_deletes: set[_Key] = set()
        self._requeues: dict[_Key, int] = {}
        # Queue overflowed, events were dropped: reconcile instead.
        self._needs_full_sync = False
        self._conn: sqlite3.Connection | None = None

    def start(self) -> bool:
        """False without a Mail directory. PermissionError propagates."""
        try:
            self._mail_dir = find_mail_directory()
        except FileNotFoundError:
            logger.warning("Mail directory not found, watcher not started")
            return False
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._watch_loop, name="IndexWatcher", daemon=True
        )
        self._thread.start()
        logger.info("File watcher started for %s", self._mail_dir)
        return True

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None
        if self._conn:
            with contextlib.suppress(sqlite3.Error):
                self._conn.close()
            self._conn = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = create_connection(self.db_path)
        return self._conn

    def _watch_loop(self) -> None:
        from watchfiles import Change, watch

        if not self._mail_dir:
            return
        for changes in watch(
            self._mail_dir,
            stop_event=self._stop_event,
            debounce=self.debounce_ms,
            recursive=True,
        ):
            if self._stop_event.is_set():
                break
            for change, path in changes:
                if path.endswith(".emlx"):
                    self._enqueue(Path(path), change == Change.deleted)
            self._process_pending()

    def _enqueue(self, path: Path, deleted: bool) -> None:
        assert self._mail_dir is not None
        try:
            path = path.resolve()
            if not path.is_relative_to(self._mail_dir.resolve()):
                logger.warning("Ignoring path outside mail dir: %s", path)
                return
        except (OSError, ValueError) as e:
            logger.warning("Invalid path %s: %s", path, e)
            return
        key = parse_emlx_location(path)
        if key is None:
            return
        pending = len(self._pending_adds) + len(self._pending_deletes)
        if pending >= MAX_PENDING_CHANGES:
            if not self._needs_full_sync:
                logger.warning(
                    "Pending limit (%d) reached; scheduling a full disk sync",
                    MAX_PENDING_CHANGES,
                )
            self._needs_full_sync = True
            return
        # A finished download renames N.partial.emlx → N.emlx under one key:
        # a delete whose other variant exists is an update.
        target = _existing_variant(path) if deleted else path
        if target is not None:
            self._pending_adds[key] = target
            self._pending_deletes.discard(key)
        else:
            self._pending_deletes.add(key)
            self._pending_adds.pop(key, None)

    def _is_excluded(self, account: str, mailbox: str) -> bool:
        return account in self._exclude_account_uuids or not mailbox_indexable(
            mailbox, self._exclude_mailboxes, self._include_mailboxes
        )

    def _process_pending(self) -> None:
        adds, self._pending_adds = self._pending_adds, {}
        deletes, self._pending_deletes = self._pending_deletes, set()
        full_sync, self._needs_full_sync = self._needs_full_sync, False
        if not (adds or deletes or full_sync):
            return
        try:
            conn = self._get_conn()
        except sqlite3.Error as e:
            logger.error("Database error in watcher: %s", e)
            return

        if full_sync:
            self._requeues.clear()
            added, deleted = self._full_sync(conn)
        else:
            # Separate transactions; a failed one rolls back so the next
            # batch's commit can't persist its partial work.
            deleted = self._apply(conn, self._apply_deletes, deletes)
            added = self._apply(conn, self._apply_adds, adds)
        if self.on_update and (added or deleted):
            try:
                self.on_update(added, deleted)
            except Exception as e:
                logger.warning("Error in on_update callback: %s", e)

    @staticmethod
    def _apply(conn: sqlite3.Connection, step: Callable, batch) -> int:
        try:
            count = step(conn, batch)
            conn.commit()
            return count
        except sqlite3.Error as e:
            logger.error("Database error in watcher: %s", e)
            with contextlib.suppress(sqlite3.Error):
                conn.rollback()
            return 0

    def _full_sync(self, conn: sqlite3.Connection) -> tuple[int, int]:
        assert self._mail_dir is not None
        try:
            result = sync_from_disk(
                conn,
                self._mail_dir,
                exclude_account_uuids=self._exclude_account_uuids,
            )
            return result.added + result.moved, result.deleted
        except (sqlite3.Error, OSError) as e:
            logger.error("Full sync after watcher overflow failed: %s", e)
            with contextlib.suppress(sqlite3.Error):
                conn.rollback()
            return 0, 0

    def _apply_deletes(
        self, conn: sqlite3.Connection, deletes: set[_Key]
    ) -> int:
        conn.executemany(
            "DELETE FROM emails WHERE account = ? AND mailbox = ? "
            "AND message_id = ?",
            deletes,
        )
        for key in deletes:
            self._requeues.pop(key, None)
        return len(deletes)

    def _apply_adds(
        self, conn: sqlite3.Connection, adds: dict[_Key, Path]
    ) -> int:
        added = 0
        for key, path in adds.items():
            account, mailbox, _ = key
            if self._is_excluded(account, mailbox):
                continue
            email, error = self._parse_with_retry(path)
            if isinstance(error, EmlxParseError) and error.retryable:
                tries = self._requeues.get(key, 0) + 1
                if tries <= MAX_REQUEUES:
                    self._requeues[key] = tries
                    self._pending_adds.setdefault(key, path)
                    continue
            self._requeues.pop(key, None)
            if email is None:
                if error is not None:
                    record_failure(
                        conn,
                        parse_failure_row(str(path), account, mailbox, error),
                    )
                continue
            try:
                conn.execute(CLEAR_PARSE_FAILURE_SQL, (str(path),))
                upsert_email(conn, email, account, mailbox)
                added += 1
                if self._max_per_mailbox is not None:
                    enforce_mailbox_cap(
                        conn, account, mailbox, self._max_per_mailbox
                    )
            except Exception as e:  # skip the message, keep the thread alive
                logger.error("Database error for %s: %s", key, e)
        return added

    @staticmethod
    def _parse_with_retry(
        path: Path,
    ) -> tuple[EmlxEmail | None, BaseException | None]:
        """(email, None) or (None, error). (None, None): the file vanished
        between retries, nothing to index.
        """
        error: BaseException | None = None
        for attempt in range(MAX_FILE_RETRIES):
            if attempt:
                time.sleep(FILE_RETRY_DELAY_MS / 1000)
            try:
                return parse_emlx_strict(path), None
            except FileNotFoundError as e:
                return None, None if attempt else e
            except (EmlxParseError, OSError) as e:
                error = e
                if isinstance(e, EmlxParseError) and not e.retryable:
                    logger.warning("Error parsing %s: %s", path, e)
                    break
            except Exception as e:
                logger.warning("Unexpected error parsing %s: %s", path, e)
                return None, e
        return None, error


def _existing_variant(path: Path) -> Path | None:
    """N.emlx ↔ N.partial.emlx, if the other one is on disk."""
    stem = path.name.removesuffix(".emlx")
    other = path.with_name(
        stem.removesuffix(".partial") + ".emlx"
        if stem.endswith(".partial")
        else stem + ".partial.emlx"
    )
    try:
        return other if other.is_file() else None
    except OSError:
        return None
