"""Tests for apple_mail_mcp.index.watcher."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from apple_mail_mcp.index.disk import parse_emlx_location
from apple_mail_mcp.index.schema import SCHEMA_SQL, create_connection
from apple_mail_mcp.index.watcher import IndexWatcher


@pytest.fixture
def watcher_db(tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
    """Create a temporary database for watcher tests."""
    db_path = tmp_path / "watcher_test.db"
    conn = create_connection(str(db_path))
    conn.executescript(SCHEMA_SQL)
    conn.execute("INSERT INTO schema_version (version) VALUES (?)", (4,))
    conn.commit()
    return db_path, conn


class TestProcessPendingResilience:
    @pytest.mark.parametrize(
        "error", [RuntimeError("bad plist"), AttributeError(), KeyError("x")]
    )
    def test_bad_files_are_skipped_and_deletes_still_run(
        self, error, watcher_db
    ):
        db_path, conn = watcher_db
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (1, 'acct', 'INBOX')"
        )
        conn.commit()

        watcher = IndexWatcher(db_path)
        watcher._pending_deletes = {("acct", "INBOX", 1)}
        watcher._pending_adds = {
            ("acct", "INBOX", 2): Path("/fake/2.emlx"),
            ("acct", "INBOX", 3): Path("/fake/3.emlx"),
        }
        with patch(
            "apple_mail_mcp.index.watcher.parse_emlx_strict", side_effect=error
        ) as parse:
            watcher._process_pending()
        watcher.stop()

        assert parse.call_count == 2
        assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 0
        failed = "SELECT COUNT(*) FROM failed_index_jobs"
        assert conn.execute(failed).fetchone()[0] == 2


MAIL = "/Users/x/Library/Mail"


@pytest.mark.parametrize(
    "path, expected",
    [
        ("V10/acc/INBOX.mbox/Data/1/Messages/123.emlx", ("acc", "INBOX", 123)),
        (
            "V10/acc/INBOX.mbox/Data/9/4/Messages/456.partial.emlx",
            ("acc", "INBOX", 456),
        ),
        (
            "V11/acc/[Gmail].mbox/All Mail.mbox/Data/1/Messages/1.emlx",
            ("acc", "[Gmail]/All Mail", 1),
        ),
        (
            "V10/acc/Work/Projects.mbox/Data/1/Messages/2.emlx",
            ("acc", "Work/Projects", 2),
        ),
        ("V10/acc/A/B/C.mbox/Data/0/Messages/9.emlx", ("acc", "A/B/C", 9)),
        ("V10/acc/INBOX.mbox/Data/1/Messages/123.emlx.part", None),
        ("V10/acc/INBOX.mbox/Data/1/Messages/123.txt", None),
        ("V10/acc/INBOX.mbox/Info.plist", None),
        ("V10/acc/stray/1.emlx", None),
        ("acc/INBOX.mbox/Data/1/Messages/123.emlx", None),
    ],
)
def test_parse_emlx_location(path, expected):
    assert parse_emlx_location(f"{MAIL}/{path}") == expected


@pytest.mark.parametrize("deleted", [False, True])
def test_queue_overflow_forces_full_sync(tmp_path, monkeypatch, deleted):
    monkeypatch.setattr("apple_mail_mcp.index.watcher.MAX_PENDING_CHANGES", 2)
    mail_dir = tmp_path / "V10"
    messages = mail_dir / "acc" / "INBOX.mbox" / "Data" / "Messages"
    messages.mkdir(parents=True)
    watcher = IndexWatcher(tmp_path / "i.db")
    watcher._mail_dir = mail_dir
    for i in range(5):
        watcher._enqueue(messages / f"{i}.emlx", deleted)
    pending = len(watcher._pending_adds) + len(watcher._pending_deletes)
    assert pending <= 2
    assert watcher._needs_full_sync
