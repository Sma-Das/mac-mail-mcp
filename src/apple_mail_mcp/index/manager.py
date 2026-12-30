"""IndexManager: lifecycle (build/sync/watch) and queries of the FTS5 index.

One shared connection serves tool reads; every sync/build gets its own (see
``_writer_conn``) and the watcher thread a third.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Generator
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import config
from . import accounts, bulk_parse, disk, search
from .accounts import AccountMap, ExclusionUnresolvedError
from .schema import (
    EMAIL_INDEXES,
    FTS_TRIGGERS_SQL,
    UPSERT_EMAIL_SQL,
    get_meta,
    init_database,
    record_failure,
    set_meta,
    trim_replication_log,
    upgrade_storage,
    upsert_row,
)

if TYPE_CHECKING:
    from .search import SearchResult
    from .sync import Progress
    from .watcher import IndexWatcher

logger = logging.getLogger(__name__)

EXCLUDED_UUIDS_KEY = "excluded_account_uuids"  # index_meta


@dataclass
class IndexStats:
    email_count: int
    mailbox_count: int
    last_sync: datetime | None
    db_size_mb: float
    staleness_hours: float | None
    capped_mailboxes: int = 0
    attachment_count: int = 0
    disk_email_count: int | None = None  # None without Full Disk Access
    failed_jobs_count: int = 0
    excluded_accounts: list[str] = field(default_factory=list)


def persisted_exclusions(
    conn: sqlite3.Connection, names: set[str]
) -> set[str] | None:
    """UUIDs last resolved for exactly these excluded names, if any."""
    raw = get_meta(conn, EXCLUDED_UUIDS_KEY)
    record = json.loads(raw) if raw else {}
    if record and set(record.get("names", [])) == names:
        return set(record.get("uuids", []))
    return None


class IndexManager:
    _instance: IndexManager | None = None
    _instance_lock = threading.Lock()

    # get_stats() walks the whole store for a mere coverage gauge (#78).
    _DISK_COUNT_TTL_SEC: float = 60.0

    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or config.get_index_path()
        # Cross-process writer role (#106): False = index-passive, so
        # sync/build/watch raise and opportunistic writes no-op.
        self.index_writer = True
        # Why the last sync couldn't run (#110): "permission" | "missing" |
        # "exclusions_unresolved". A blocked sync also reports 0 changes.
        self.last_sync_blocked: str | None = None
        self._conn: sqlite3.Connection | None = None
        self._conn_lock = threading.Lock()
        self._watcher: IndexWatcher | None = None
        self._disk_count_cache: tuple[int, float] | None = None  # (n, expiry)
        # Last resolved exclusions, for JXA-free consumers (disk count).
        self._exclude_account_uuids: set[str] = set()
        self._sync_lock = threading.Lock()
        self._refresh_thread: threading.Thread | None = None
        self._last_sync_monotonic: float | None = None

    @classmethod
    def get_instance(cls) -> IndexManager:
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = IndexManager()
            return cls._instance

    # ── Connections ──────────────────────────────────────────────────

    def _get_conn(self) -> sqlite3.Connection:
        """Shared connection. Only the writer may migrate the schema."""
        with self._conn_lock:
            if self._conn is None:
                self._conn = init_database(
                    self.db_path, migrate=self.index_writer
                )
            return self._conn

    @contextlib.contextmanager
    def _writer_conn(self) -> Generator[sqlite3.Connection]:
        """Private connection for one sync/build: on the shared one, a tool's
        commit() would persist (and its reads see) a half-finished sync.
        """
        conn = init_database(self.db_path)
        try:
            upgrade_storage(conn)
            yield conn
        finally:
            conn.close()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _require_writer(self, operation: str) -> None:
        if not self.index_writer:
            raise RuntimeError(
                f"{operation} refused: this instance is index-passive "
                "(another process holds the index writer lock)"
            )

    def _scalar(self, sql: str, params: tuple = ()) -> Any:
        return self._get_conn().execute(sql, params).fetchone()[0]

    # ── Status ───────────────────────────────────────────────────────

    def has_index(self) -> bool:
        return self.db_path.exists()

    def is_empty(self) -> bool:
        """Built but holding nothing, e.g. without Full Disk Access (#110)."""
        return not self._scalar("SELECT EXISTS(SELECT 1 FROM emails)")

    def get_stats(self) -> IndexStats:
        last_sync = self._last_sync()
        cap = config.get_index_max_emails()
        try:
            failed = self._scalar("SELECT COUNT(*) FROM failed_index_jobs")
        except sqlite3.OperationalError:
            failed = 0  # pre-v5 schema on a passive instance
        return IndexStats(
            email_count=self._scalar("SELECT COUNT(*) FROM emails"),
            mailbox_count=len(search.indexed_mailboxes(self._get_conn())),
            last_sync=last_sync,
            db_size_mb=self.db_path.stat().st_size / (1024 * 1024)
            if self.has_index()
            else 0.0,
            staleness_hours=_hours_since(last_sync),
            capped_mailboxes=0
            if cap is None
            else self._scalar(
                "SELECT COUNT(*) FROM (SELECT 1 FROM emails "
                "GROUP BY account, mailbox HAVING COUNT(*) >= ?)",
                (cap,),
            ),
            attachment_count=self._scalar("SELECT COUNT(*) FROM attachments"),
            disk_email_count=self._disk_email_count(),
            failed_jobs_count=failed,
            excluded_accounts=sorted(config.get_index_exclude_accounts()),
        )

    def _disk_email_count(self) -> int | None:
        now = time.monotonic()
        if self._disk_count_cache and self._disk_count_cache[1] > now:
            return self._disk_count_cache[0]
        try:
            entries = disk.iter_disk_inventory(
                disk.find_mail_directory(), self._exclude_account_uuids
            )
            # Keys, not files: N.emlx and N.partial.emlx are one message.
            count = len({entry[:3] for entry in entries})
        except (FileNotFoundError, PermissionError):
            return None  # uncached: access may be granted meanwhile
        self._disk_count_cache = (count, now + self._DISK_COUNT_TTL_SEC)
        return count

    def invalidate_disk_count_cache(self) -> None:
        self._disk_count_cache = None

    def _last_sync(self) -> datetime | None:
        raw = self._scalar("SELECT MAX(last_sync) FROM sync_state")
        try:
            return datetime.fromisoformat(raw) if raw else None
        except ValueError:
            return None

    def get_last_sync_age_hours(self) -> float | None:
        return _hours_since(self._last_sync())

    def is_stale(self) -> bool:
        age = self.get_last_sync_age_hours()
        return age is None or age > config.get_index_staleness_hours()

    # ── Build and sync ───────────────────────────────────────────────

    def _resolve_exclusions(self) -> set[str]:
        """Configured exclusions → UUIDs. Fails closed: when Mail can't be
        asked, reuse the persisted resolution of the same names, else raise.
        """
        names = config.get_index_exclude_accounts()
        if not names:
            uuids = set()
        else:
            conn = self._get_conn()
            try:
                uuids = accounts.resolve_excluded_account_uuids(names)
            except ExclusionUnresolvedError:
                saved = persisted_exclusions(conn, names)
                if saved is None:
                    raise
                logger.warning(
                    "Mail.app unavailable; using last known UUIDs for "
                    "excluded accounts."
                )
                uuids = saved
            else:
                if self.index_writer:
                    record = {"names": sorted(names), "uuids": sorted(uuids)}
                    set_meta(conn, EXCLUDED_UUIDS_KEY, json.dumps(record))
                    conn.commit()
        self._exclude_account_uuids = uuids
        return uuids

    def build_from_disk(
        self, progress_callback: Progress | None = None, workers: int = 1
    ) -> int:
        """Wipe and re-parse everything; returns emails indexed.

        ``workers`` > 1 spawns interpreters that re-import ``__main__``:
        only for entry points under an ``if __name__ == "__main__"`` guard.
        """
        self._require_writer("build_from_disk")
        mail_dir = disk.find_mail_directory()
        hidden = self._resolve_exclusions()
        try:
            with self._writer_conn() as conn:
                return _build(
                    conn, mail_dir, hidden, progress_callback, workers
                )
        finally:
            self.invalidate_disk_count_cache()

    def sync_updates(self, progress_callback: Progress | None = None) -> int:
        """Incremental reconciliation; returns the number of changes. When
        blocked, returns 0 and sets ``last_sync_blocked``.
        """
        self._require_writer("sync_updates")
        from .sync import sync_from_disk

        try:
            mail_dir = disk.find_mail_directory()
            hidden = self._resolve_exclusions()
        except (OSError, ExclusionUnresolvedError) as e:
            self.last_sync_blocked = (
                "permission"
                if isinstance(e, PermissionError)
                else "missing"
                if isinstance(e, FileNotFoundError)
                else "exclusions_unresolved"
            )
            logger.warning("Sync skipped: %s", e)
            return 0
        self.last_sync_blocked = None
        with self._sync_lock, self._writer_conn() as conn:
            result = sync_from_disk(
                conn, mail_dir, progress_callback, exclude_account_uuids=hidden
            )
        self._last_sync_monotonic = time.monotonic()
        self.invalidate_disk_count_cache()
        return result.total_changes

    def maybe_refresh_in_background(self, max_age_minutes: float = 10) -> bool:
        """Kick off a sync if recent mail may be missing; True if started."""
        if (
            not self.index_writer
            or self.watcher_running
            or (self._refresh_thread and self._refresh_thread.is_alive())
        ):
            return False
        if self._last_sync_monotonic is not None:
            age = (time.monotonic() - self._last_sync_monotonic) / 3600
        else:
            try:
                age = self.get_last_sync_age_hours()
            except Exception:
                age = None
        if age is not None and age * 60 < max_age_minutes:
            return False

        def run() -> None:
            try:
                self.sync_updates()
            except Exception as e:
                logger.warning("Background index refresh failed: %s", e)

        self._refresh_thread = threading.Thread(
            target=run, name="IndexRefresh", daemon=True
        )
        self._refresh_thread.start()
        return True

    def rebuild(
        self,
        account: str | None = None,
        mailbox: str | None = None,
        progress_callback: Progress | None = None,
        workers: int = 1,
    ) -> int:
        """Full rebuild, or drop one account (name or UUID) / mailbox and let
        sync re-parse it. Returns emails now indexed in that scope.
        """
        self._require_writer("rebuild")
        if not account:
            return self.build_from_disk(progress_callback, workers)
        uuid = self._account_to_uuid(account)
        where, params = _match(account=uuid, mailbox=mailbox)
        with self._writer_conn() as conn:
            dropped = conn.execute(f"DELETE FROM emails WHERE {where}", params)
            conn.commit()
        if dropped.rowcount == 0:
            logger.warning(
                "rebuild: nothing indexed for account %r mailbox %r",
                account,
                mailbox,
            )
        self.sync_updates(progress_callback)
        return self._scalar(
            f"SELECT COUNT(*) FROM emails WHERE {where}", params
        )

    def _account_to_uuid(self, account: str) -> str:
        """Best effort; an already-indexed UUID skips Mail."""
        if self._scalar(
            "SELECT EXISTS(SELECT 1 FROM emails WHERE account = ?)", (account,)
        ):
            return account
        acct_map = AccountMap.get_instance()
        if acct_map.get_cached_accounts() is None:
            try:
                acct_map.load_sync()
            except Exception as e:
                logger.info("Account names unavailable (%s)", e)
                return account
        return acct_map.name_to_uuid(account) or account

    # ── Queries ──────────────────────────────────────────────────────

    def search(self, query: str, **kwargs: Any) -> list[SearchResult]:
        """See :func:`.search.search_fts`."""
        return search.search_fts(self._get_conn(), query, **kwargs)

    def search_attachments(self, query: str, **kwargs: Any) -> list[dict]:
        """See :func:`.search.search_attachments`."""
        return search.search_attachments(self._get_conn(), query, **kwargs)

    def _find(self, message_id, account, mailbox) -> sqlite3.Row | None:
        where, params = _match(message_id, account, mailbox)
        return (
            self._get_conn()
            .execute(
                "SELECT account, mailbox, emlx_path FROM emails "
                f"WHERE {where} LIMIT 1",
                params,
            )
            .fetchone()
        )

    def find_email_location(
        self,
        message_id: int,
        account: str | None = None,
        mailbox: str | None = None,
    ) -> tuple[str, str] | None:
        """(account UUID, mailbox)."""
        row = self._find(message_id, account, mailbox)
        return (row["account"], row["mailbox"]) if row else None

    def find_email_path(
        self,
        message_id: int,
        account: str | None = None,
        mailbox: str | None = None,
        *,
        indexed_only: bool = False,
        exclude_accounts: Collection[str] = (),
    ) -> Path | None:
        """Only paths inside the Mail store: whoever can write the index
        could otherwise aim this FDA-holding process at any file.

        Mail newer than the last sync (no row, or the row's file is gone) is
        located through the Envelope Index unless ``indexed_only``; in
        ``exclude_accounts`` (UUIDs) it is None, like an unknown id. Callers
        still gate the path: a stale row may belong to a hidden account.
        """
        row = self._find(message_id, account, mailbox)
        path = Path(row["emlx_path"]) if row and row["emlx_path"] else None
        if not indexed_only and (path is None or not path.exists()):
            live = self._find_unindexed(message_id, account, mailbox)
            if live is not None and live[0] not in exclude_accounts:
                return live[1]
        if path is None:
            return None
        with contextlib.suppress(FileNotFoundError, PermissionError):
            if disk.is_within(path, disk.find_mail_directory()):
                return path
        logger.warning(
            "Ignoring index path outside the Mail store for message %s: %s",
            message_id,
            path,
        )
        return None

    def _find_unindexed(
        self, message_id: int, account: str | None, mailbox: str | None
    ) -> tuple[str, Path] | None:
        """(account UUID, path) of a message Mail has and the index doesn't,
        hidden or not: same work, so same timing. Mailboxes kept out of
        the index on purpose stay not found.
        """
        from . import envelope_direct as envelope

        try:
            mail_dir = disk.find_mail_directory()
            found = envelope.fetch_location(
                envelope.envelope_index_path(mail_dir), message_id
            )
        except (OSError, sqlite3.Error) as e:
            logger.debug("Envelope lookup of %s failed: %s", message_id, e)
            return None
        if found is None or (account and account != found[0]):
            return None
        if mailbox:  # as _match: full path or trailing segments
            have, want = found[1].casefold(), mailbox.casefold()
            if have != want and not have.endswith("/" + want):
                return None
        if not disk.mailbox_indexable(
            found[1],
            config.get_index_exclude_mailboxes(),
            config.get_index_include_mailboxes(),
        ):
            return None
        path = disk.find_message_file(mail_dir, *found, message_id)
        if path is None or not disk.is_within(path, mail_dir):
            return None
        return found[0], path

    def delete_email(
        self,
        message_id: int,
        account: str | None = None,
        mailbox: str | None = None,
    ) -> int:
        """Drop a stale row found by a read path; no-op when passive."""
        if not self.index_writer:
            return 0
        where, params = _match(message_id, account, mailbox)
        conn = self._get_conn()
        cursor = conn.execute(f"DELETE FROM emails WHERE {where}", params)
        conn.commit()
        return cursor.rowcount

    # ── Watcher ──────────────────────────────────────────────────────

    def start_watcher(
        self, on_update: Callable[[int, int], None] | None = None
    ) -> bool:
        """False if already running, no Mail directory, or the exclusions are
        unresolved (it would index hidden accounts' new mail).
        """
        self._require_writer("start_watcher")
        if self.watcher_running:
            return False
        from .watcher import IndexWatcher

        try:
            hidden = self._resolve_exclusions()
        except ExclusionUnresolvedError as e:
            logger.warning("File watcher not started: %s", e)
            return False
        self._watcher = IndexWatcher(
            self.db_path, on_update, exclude_account_uuids=hidden
        )
        return self._watcher.start()

    def stop_watcher(self) -> None:
        if self._watcher is not None:
            self._watcher.stop()
            self._watcher = None

    @property
    def watcher_running(self) -> bool:
        return self._watcher is not None and self._watcher.is_running


def _hours_since(when: datetime | None) -> float | None:
    if when is None:
        return None
    return (datetime.now() - when).total_seconds() / 3600


def _match(
    message_id: int | None = None,
    account: str | None = None,
    mailbox: str | None = None,
) -> tuple[str, tuple]:
    """WHERE clause for the given parts. Mailbox: full path or leaf, case-
    insensitive (callers pass model-supplied hints like "Spam").
    """
    clauses: list[str] = []
    params: list[Any] = []
    if message_id is not None:
        clauses.append("message_id = ?")
        params.append(message_id)
    if account:
        clauses.append("account = ?")
        params.append(account)
    if mailbox:
        clauses.append(
            "(LOWER(mailbox) = LOWER(?) "
            "OR LOWER(mailbox) LIKE '%/' || LOWER(?))"
        )
        params += [mailbox, mailbox]
    return " AND ".join(clauses), tuple(params)


def _build(
    conn: sqlite3.Connection,
    mail_dir: Path,
    hidden: set[str],
    progress_callback: Progress | None,
    workers: int,
) -> int:
    from .sync import sync_from_disk, write_sync_state

    progress = progress_callback or (lambda *_: None)
    # Triggers off while bulk-writing. One transaction for the wipe: an
    # interruption leaves the old index whole.
    conn.execute("BEGIN IMMEDIATE")
    for trigger in ("emails_ai", "emails_ad", "emails_au"):
        conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    for table in ("attachments", "emails", "sync_state", "failed_index_jobs"):
        conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT INTO emails_fts(emails_fts) VALUES('delete-all')")

    if config.get_index_max_emails() is not None:
        # Sync stats files and keeps each mailbox's NEWEST N before parsing;
        # the stream below would keep whichever N the walk met first.
        conn.executescript(FTS_TRIGGERS_SQL)
        return sync_from_disk(
            conn, mail_dir, progress_callback, exclude_account_uuids=hidden
        ).added

    for name in EMAIL_INDEXES:  # cheaper to rebuild than to maintain
        conn.execute(f"DROP INDEX IF EXISTS {name}")

    total = 0
    boxes: set[tuple[str, str]] = set()
    parsed = bulk_parse.parse_store(
        mail_dir, exclude_account_uuids=hidden, workers=workers
    )
    try:
        while batch := list(islice(parsed, 500)):
            rows = [f for f in batch if f.row is not None]
            conn.executemany(
                UPSERT_EMAIL_SQL,
                [f.row for f in batch if f.row and not f.attachments],
            )
            for f in rows:
                if f.row and f.attachments:
                    upsert_row(conn, f.row, f.attachments)
            for f in batch:
                if f.failure is not None:
                    record_failure(conn, f.failure)
            conn.commit()
            boxes.update((f.account, f.mailbox) for f in rows)
            total += len(rows)
            progress(total, None, f"Indexed {total} emails...")
        write_sync_state(conn, boxes)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        # Even after a crash: rows without FTS entries or triggers would be
        # invisible. Triggers first, so a concurrent insert during the
        # rebuild is covered by one or the other.
        conn.executescript(FTS_TRIGGERS_SQL)
        if total:
            progress(total, total, "Building search index...")
            for command in ("rebuild", "optimize"):
                conn.execute(
                    "INSERT INTO emails_fts(emails_fts) VALUES(?)", (command,)
                )
        trim_replication_log(conn)
        conn.commit()
        upgrade_storage(conn)  # restores the dropped indexes
    return total
