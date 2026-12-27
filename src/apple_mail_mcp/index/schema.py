"""SQLite schema, connection factory, migrations and row writers.

Message IDs (.emlx names) are unique per mailbox only: the identity is
(account, mailbox, message_id).
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import re
import sqlite3
import stat
import tempfile
from datetime import UTC, datetime
from email.header import Header
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .disk import AttachmentInfo, EmlxEmail

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 6

DEFAULT_PRAGMAS = {
    "journal_mode": "WAL",
    "synchronous": "NORMAL",
    "busy_timeout": 5000,
    "foreign_keys": "ON",  # ON DELETE CASCADE
    # Default 2 MB is less than one common-term search touches. An upper
    # bound, allocated only as pages are read. (KiB when negative)
    "cache_size": -32768,
}

# Columns after ``content`` sit behind the body's overflow pages, so any
# many-row query must be answered by one of these alone.
EMAIL_INDEXES = {
    "idx_emails_message_id": "message_id",
    "idx_emails_epoch": "date_epoch DESC",
    "idx_emails_thread": "thread_key",
    "idx_emails_msgid_header": "message_id_header",
    "idx_emails_sender_address": "sender_address",
    "idx_emails_mailbox_sender": "mailbox, sender_address",  # my addresses
    "idx_emails_sync": (  # covers the disk-sync diff
        "account, mailbox, message_id, file_size, file_mtime, emlx_path"
    ),
}
_OBSOLETE_INDEXES = (
    "idx_emails_account_mailbox",  # prefix of the UNIQUE index
    "idx_emails_date",
    "idx_emails_path",
)
_EMAIL_INDEX_SQL = {
    name: f"CREATE INDEX IF NOT EXISTS {name} ON emails({cols})"
    for name, cols in EMAIL_INDEXES.items()
}

# emails_au is conditional: Mail rewrites the file on every flag change, and
# re-tokenizing an identical body is most of that update's cost.
FTS_TRIGGERS_SQL = """
CREATE TRIGGER IF NOT EXISTS emails_ai AFTER INSERT ON emails BEGIN
    INSERT INTO emails_fts(rowid, subject, sender, content)
    VALUES (new.rowid, new.subject, new.sender, new.content);
END;

CREATE TRIGGER IF NOT EXISTS emails_ad AFTER DELETE ON emails BEGIN
    INSERT INTO emails_fts(emails_fts, rowid, subject, sender, content)
    VALUES('delete', old.rowid, old.subject, old.sender, old.content);
END;

CREATE TRIGGER IF NOT EXISTS emails_au AFTER UPDATE ON emails
WHEN old.subject IS NOT new.subject
    OR old.sender IS NOT new.sender
    OR old.content IS NOT new.content
BEGIN
    INSERT INTO emails_fts(emails_fts, rowid, subject, sender, content)
    VALUES('delete', old.rowid, old.subject, old.sender, old.content);
    INSERT INTO emails_fts(rowid, subject, sender, content)
    VALUES (new.rowid, new.subject, new.sender, new.content);
END;
"""

SCHEMA_SQL = f"""
-- Schema version tracking
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY
);

-- Email content cache
-- Note: rowid is auto-generated for FTS5 content_rowid compatibility
-- message_id is the Mail.app ID (from .emlx filename), unique per mailbox only
CREATE TABLE IF NOT EXISTS emails (
    rowid INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL,     -- Mail.app ID (per-mailbox only)
    account TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    subject TEXT,
    sender TEXT,
    content TEXT,                    -- Body text
    date_received TEXT,
    emlx_path TEXT,                  -- Path to .emlx file (for disk-first sync)
    attachment_count INTEGER DEFAULT 0,
    indexed_at TEXT DEFAULT (datetime('now')),
    -- v6 triage columns
    date_epoch REAL,                 -- date_received as UTC Unix seconds
    sender_name TEXT,
    sender_address TEXT,             -- lowercased bare address
    recipients TEXT,                 -- lowercased To+Cc, comma-separated
    message_id_header TEXT,
    in_reply_to TEXT,
    thread_key TEXT,                 -- root Message-ID of the thread
    is_bulk INTEGER DEFAULT 0,       -- list / newsletter / automated
    file_size INTEGER,               -- .emlx fingerprint for re-parse
    file_mtime REAL,
    UNIQUE(account, mailbox, message_id)  -- Composite uniqueness
);

{";".join(_EMAIL_INDEX_SQL.values())};

-- FTS5 index (external content - shares storage with emails table)
-- Uses porter stemmer for English + unicode61 for international text
CREATE VIRTUAL TABLE IF NOT EXISTS emails_fts USING fts5(
    subject,
    sender,
    content,
    content='emails',
    content_rowid='rowid',
    tokenize='porter unicode61'
);

{FTS_TRIGGERS_SQL}
-- Attachment metadata (one-to-many from emails)
CREATE TABLE IF NOT EXISTS attachments (
    rowid INTEGER PRIMARY KEY AUTOINCREMENT,
    email_rowid INTEGER NOT NULL REFERENCES emails(rowid) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    mime_type TEXT,
    file_size INTEGER,
    content_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_attachments_email
    ON attachments(email_rowid);
CREATE INDEX IF NOT EXISTS idx_attachments_filename
    ON attachments(filename);

-- Sync state tracking per mailbox
CREATE TABLE IF NOT EXISTS sync_state (
    account TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    last_sync TEXT,
    message_count INTEGER DEFAULT 0,
    PRIMARY KEY(account, mailbox)
);

-- Dead letter queue for .emlx files that failed to parse.
-- Populated by the watcher and disk-sync paths so operators can audit
-- which messages are missing from the index. Cleared automatically
-- when a previously failing path parses successfully.
CREATE TABLE IF NOT EXISTS failed_index_jobs (
    emlx_path TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    error_type TEXT NOT NULL,
    error_message TEXT NOT NULL,
    first_seen TEXT DEFAULT (datetime('now')),
    last_seen TEXT DEFAULT (datetime('now')),
    attempt_count INTEGER DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_failed_jobs_mailbox
    ON failed_index_jobs(account, mailbox);

-- Change log consumed by the remote agent (v7): every insert, update
-- and delete of an email row records its key here; the agent pushes the
-- latest state per key to the backend and trims acknowledged entries.
CREATE TABLE IF NOT EXISTS replication_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    op TEXT NOT NULL              -- 'upsert' | 'delete'
);
CREATE TRIGGER IF NOT EXISTS emails_repl_ai AFTER INSERT ON emails BEGIN
    INSERT INTO replication_log (account, mailbox, message_id, op)
    VALUES (new.account, new.mailbox, new.message_id, 'upsert');
END;
CREATE TRIGGER IF NOT EXISTS emails_repl_au AFTER UPDATE ON emails BEGIN
    INSERT INTO replication_log (account, mailbox, message_id, op)
    VALUES (new.account, new.mailbox, new.message_id, 'upsert');
END;
CREATE TRIGGER IF NOT EXISTS emails_repl_ad AFTER DELETE ON emails BEGIN
    INSERT INTO replication_log (account, mailbox, message_id, op)
    VALUES (old.account, old.mailbox, old.message_id, 'delete');
END;

-- Live-state rows (from Mail's Envelope Index) last pushed by the agent,
-- with a content hash, so only changes are sent.
CREATE TABLE IF NOT EXISTS live_sent (
    rowid_ INTEGER PRIMARY KEY,
    hash TEXT NOT NULL
);

-- Small key/value store for index-wide state (v6): e.g. the last
-- successfully resolved excluded-account UUIDs, so exclusions fail
-- closed when Mail.app can't be queried.
CREATE TABLE IF NOT EXISTS index_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

# UPSERT parameter order.
EMAIL_COLUMNS = (
    "message_id",
    "account",
    "mailbox",
    "subject",
    "sender",
    "content",
    "date_received",
    "emlx_path",
    "attachment_count",
    "date_epoch",
    "sender_name",
    "sender_address",
    "recipients",
    "message_id_header",
    "in_reply_to",
    "thread_key",
    "is_bulk",
    "file_size",
    "file_mtime",
)


def _upsert_sql(columns: tuple[str, ...]) -> str:
    """ON CONFLICT DO UPDATE, never INSERT OR REPLACE: REPLACE deletes without
    firing the FTS delete trigger (orphaned rows) and changes the rowid.
    """
    updates = ", ".join(
        f"{c} = excluded.{c}"
        for c in columns
        if c not in ("message_id", "account", "mailbox")
    )
    return (
        f"INSERT INTO emails ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' * len(columns))}) "
        f"ON CONFLICT(account, mailbox, message_id) DO UPDATE SET {updates}, "
        "indexed_at = datetime('now')"
    )


UPSERT_EMAIL_SQL = _upsert_sql(EMAIL_COLUMNS)

CLEAR_PARSE_FAILURE_SQL = "DELETE FROM failed_index_jobs WHERE emlx_path = ?"


def email_row_from_parsed(
    parsed: EmlxEmail, account: str, mailbox: str
) -> tuple:
    """Parameters for UPSERT_EMAIL_SQL."""
    return (
        parsed.id,
        account,
        mailbox,
        parsed.subject,
        parsed.sender,
        parsed.content,
        parsed.date_received,
        str(parsed.emlx_path),
        len(parsed.attachments or ()),
        parsed.date_epoch,
        parsed.sender_name,
        parsed.sender_address,
        parsed.recipients,
        parsed.message_id_header,
        parsed.in_reply_to,
        parsed.thread_key,
        int(parsed.is_bulk),
        parsed.file_size,
        parsed.file_mtime,
    )


def upsert_row(
    conn: sqlite3.Connection, row: tuple, attachments: list[AttachmentInfo]
) -> int:
    """Upsert one row and replace its attachments. Returns the rowid.

    RETURNING, not lastrowid: after the UPDATE branch the latter still names
    the previous INSERT, mis-filing the attachments.
    """
    rowid = conn.execute(UPSERT_EMAIL_SQL + " RETURNING rowid", row).fetchone()[
        0
    ]
    conn.execute("DELETE FROM attachments WHERE email_rowid = ?", (rowid,))
    conn.executemany(
        "INSERT INTO attachments (email_rowid, filename, mime_type, "
        "file_size, content_id) VALUES (?, ?, ?, ?, ?)",
        [
            (
                rowid,
                sqlite_text(a.filename),
                sqlite_text(a.mime_type),
                a.file_size,
                sqlite_text(a.content_id),
            )
            for a in attachments
        ],
    )
    return rowid


def upsert_email(
    conn: sqlite3.Connection, parsed: EmlxEmail, account: str, mailbox: str
) -> int:
    """Atomic :func:`upsert_row` for a parsed email, inside any transaction:
    a half-written row would look indexed to the next sync.
    """
    row = email_row_from_parsed(parsed, account, mailbox)
    conn.execute("SAVEPOINT upsert_email")
    try:
        return upsert_row(conn, row, parsed.attachments or [])
    except BaseException:
        conn.execute("ROLLBACK TO upsert_email")
        raise
    finally:
        conn.execute("RELEASE upsert_email")


def parse_failure_row(
    emlx_path: str, account: str, mailbox: str, error: BaseException
) -> tuple[str, str, str, str, str]:
    kind = getattr(error, "kind", None) or type(error).__name__
    return (emlx_path, account, mailbox, kind, str(error)[:500])


def record_failure(conn: sqlite3.Connection, row: tuple) -> None:
    """Upsert a :func:`parse_failure_row` into the DLQ. Never raises."""
    try:
        conn.execute(
            """INSERT INTO failed_index_jobs
               (emlx_path, account, mailbox, error_type, error_message)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(emlx_path) DO UPDATE SET
                 error_type = excluded.error_type,
                 error_message = excluded.error_message,
                 last_seen = datetime('now'),
                 attempt_count = attempt_count + 1""",
            row,
        )
    except sqlite3.Error as e:
        logger.error(
            "DLQ write failed for %s — parse failure signal lost "
            "(cause: %s). Check disk space and DB integrity.",
            row[0],
            e,
        )


_SURROGATES = re.compile("[\ud800-\udfff]")


def sqlite_text(value):
    """Lone surrogates → U+FFFD (SQLite can't bind them); non-str as is."""
    if not isinstance(value, str) or value.isascii():
        return value
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return _SURROGATES.sub("\ufffd", value)
    return value


def json_safe(value):
    """:func:`sqlite_text` applied recursively; Header objects (raw 8-bit
    headers) become str; dataclasses are cleaned in place.
    """
    if isinstance(value, Header):
        value = str(value)
    if isinstance(value, str):
        return sqlite_text(value)
    if isinstance(value, (list, tuple)):
        return type(value)(json_safe(v) for v in value)
    if isinstance(value, dict):
        return {json_safe(k): json_safe(v) for k, v in value.items()}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        for f in dataclasses.fields(value):
            setattr(value, f.name, json_safe(getattr(value, f.name)))
    return value


# ── Owner-only files ─────────────────────────────────────────────────


def write_private_file(path: Path, data: bytes) -> None:
    """Atomic 0600 write: never readable by others, not even briefly."""
    # Fixed prefix: a long destination name + suffix could exceed NAME_MAX.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")  # 0600
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _tighten(path: Path, mode: int) -> None:
    """chmod to ``mode`` if group/other can access; refuse a symlink or
    another user's file.
    """
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or st.st_uid != os.getuid():
        raise PermissionError(
            f"Refusing to use {path}: it is a symlink or is not "
            "owned by the current user."
        )
    if stat.S_IMODE(st.st_mode) & 0o077:
        os.chmod(path, mode)


def secure_state_dir(directory: Path) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _tighten(directory, 0o700)


def _secure_db_files(db_path: Path) -> None:
    """DB (pre-created before SQLite opens it) and its side files: 0600."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
    with contextlib.suppress(FileExistsError):
        os.close(os.open(db_path, flags, 0o600))
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            _tighten(db_path.with_name(db_path.name + suffix), 0o600)


# ── Connections and migrations ───────────────────────────────────────


def create_connection(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    for pragma, value in DEFAULT_PRAGMAS.items():
        conn.execute(f"PRAGMA {pragma}={value}")
    return conn


class SchemaUpgradePendingError(RuntimeError):
    """Older schema, and this (index-passive) process may not migrate it."""


def init_database(db_path: Path, migrate: bool = True) -> sqlite3.Connection:
    """Open owner-only, creating or (with ``migrate``) upgrading the schema."""
    secure_state_dir(db_path.parent)
    _secure_db_files(db_path)
    conn = create_connection(db_path)
    try:
        _secure_db_files(db_path)  # WAL mode just created -wal/-shm
    except OSError as e:
        logger.warning("Could not secure %s side files: %s", db_path, e)

    try:
        row = conn.execute("SELECT version FROM schema_version").fetchone()
        version = row[0] if row else 0
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise
        logger.info("Creating database schema v%d", SCHEMA_VERSION)
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,)
        )
        conn.commit()
        return conn
    if version < SCHEMA_VERSION:
        if not migrate:
            conn.close()
            raise SchemaUpgradePendingError(
                f"Index schema v{version} needs an upgrade to "
                f"v{SCHEMA_VERSION}, which only the index-writer instance "
                "performs. Retry shortly, or stop other apple-mail-mcp "
                "instances."
            )
        _migrate(conn, version)
    return conn


# Columns added since v2, in ALTER TABLE form.
_ADDED_COLUMNS = (
    ("emlx_path", "TEXT"),
    ("attachment_count", "INTEGER DEFAULT 0"),
    ("date_epoch", "REAL"),
    ("sender_name", "TEXT"),
    ("sender_address", "TEXT"),
    ("recipients", "TEXT"),
    ("message_id_header", "TEXT"),
    ("in_reply_to", "TEXT"),
    ("thread_key", "TEXT"),
    ("is_bulk", "INTEGER DEFAULT 0"),
    ("file_size", "INTEGER"),
    ("file_mtime", "REAL"),
)


def _migrate(conn: sqlite3.Connection, version: int) -> None:
    """Any older schema → current: missing columns by ALTER, everything else
    is IF NOT EXISTS in SCHEMA_SQL. Values that need a re-parse fill in at
    the next sync (their fingerprint is NULL) or on ``rebuild``.
    """
    logger.info("Migrating index schema v%d to v%d", version, SCHEMA_VERSION)
    if version < 2:
        # v1 keyed on id alone; SQLite can't change a primary key.
        logger.warning(
            "Schema v1 can't be migrated in place; the index was reset. "
            "Run 'apple-mail-mcp rebuild' to re-index."
        )
        conn.executescript(
            "DROP TABLE IF EXISTS emails_fts; DROP TABLE IF EXISTS emails; "
            "DROP TABLE IF EXISTS sync_state;"
        )
    else:
        have = {r[1] for r in conn.execute("PRAGMA table_info(emails)")}
        for name, decl in _ADDED_COLUMNS:
            if name not in have:
                conn.execute(f"ALTER TABLE emails ADD COLUMN {name} {decl}")
        _repair_pre_v6_rows(conn)
    conn.executescript(SCHEMA_SQL)
    # Queue everything once for a remote agent.
    conn.execute(
        "INSERT INTO replication_log (account, mailbox, message_id, op) "
        "SELECT account, mailbox, message_id, 'upsert' FROM emails"
    )
    conn.execute("DELETE FROM schema_version")
    conn.execute(
        "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,)
    )
    conn.commit()


def _repair_pre_v6_rows(conn: sqlite3.Connection) -> None:
    """v5 cut nested mailboxes at the first .mbox (``[Gmail]/Spam`` stored as
    ``[Gmail]``) and kept mixed-offset dates: re-derive from emlx_path,
    normalize to UTC + epoch.
    """
    from .disk import parse_emlx_location

    rows = conn.execute(
        "SELECT rowid, account, mailbox, emlx_path, date_received FROM emails"
    ).fetchall()
    for rowid, account, mailbox, emlx_path, date_received in rows:
        location = parse_emlx_location(emlx_path) if emlx_path else None
        if location is not None and location[0] == account:
            mailbox = location[1]
        conn.execute(
            "UPDATE emails SET date_received = ?, date_epoch = ? "
            "WHERE rowid = ?",
            (*normalize_iso_date(date_received), rowid),
        )
        # IGNORE: another row already holds that identity; sync dedupes.
        conn.execute(
            "UPDATE OR IGNORE emails SET mailbox = ? "
            "WHERE rowid = ? AND mailbox != ?",
            (mailbox, rowid, mailbox),
        )


def normalize_iso_date(value: str | None) -> tuple[str, float | None]:
    """(UTC ISO, epoch). Unparseable: verbatim + NULL epoch, so it drops out
    of date filters rather than sorting at random.
    """
    try:
        dt = datetime.fromisoformat(value or "")
    except ValueError:
        return (value or "", None)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    dt = dt.astimezone(UTC)
    return (dt.isoformat(), dt.timestamp())


def upgrade_storage(conn: sqlite3.Connection) -> None:
    """Reconcile secondary indexes and the FTS UPDATE trigger (writer only).

    Speed-only, so not a schema version: passive instances work either way.
    First run on an older index costs ~1s per 100K messages.
    """
    have = {
        row[0]: row[1] or ""
        for row in conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type IN ('index', 'trigger')"
        )
    }
    statements = [f"DROP INDEX {n}" for n in _OBSOLETE_INDEXES if n in have]
    statements += [
        sql for name, sql in _EMAIL_INDEX_SQL.items() if name not in have
    ]
    # Replace the old unconditional trigger. A *missing* one stays missing:
    # a build drops the triggers while bulk-inserting.
    if "emails_au" in have and "WHEN" not in have["emails_au"]:
        start = FTS_TRIGGERS_SQL.index("CREATE TRIGGER IF NOT EXISTS emails_au")
        statements += ["DROP TRIGGER emails_au", FTS_TRIGGERS_SQL[start:]]
    if not statements:
        return
    logger.info("Updating index storage (%d changes)", len(statements))
    # One transaction: no foreign write between trigger drop and re-create.
    conn.execute("BEGIN IMMEDIATE")
    try:
        for sql in statements:
            conn.execute(sql)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def trim_replication_log(conn: sqlite3.Connection) -> None:
    """Only a remote agent trims the log, and its first ``hello`` requeues
    everything: until one has registered a backend, it's dead weight.
    """
    if get_meta(conn, "backend_db_id") is None:
        conn.execute("DELETE FROM replication_log")


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    """None if unset or the table is missing."""
    try:
        row = conn.execute(
            "SELECT value FROM index_meta WHERE key = ?", (key,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    """None deletes."""
    if value is None:
        conn.execute("DELETE FROM index_meta WHERE key = ?", (key,))
    else:
        conn.execute(
            "INSERT INTO index_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
