"""Tests for disk-based sync functionality (v0.4.0)."""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from apple_mail_mcp.index.schema import SCHEMA_SQL, SCHEMA_VERSION
from apple_mail_mcp.index.sync import (
    SyncResult,
    sync_from_disk,
)
from tests.helpers import db_inventory, disk_inventory


class TestSyncResult:
    def test_total_changes(self):
        result = SyncResult(added=5, deleted=3, moved=2, errors=1)
        assert result.total_changes == 10  # 5 + 3 + 2

    def test_zero_changes(self):
        result = SyncResult(added=0, deleted=0, moved=0, errors=0)
        assert result.total_changes == 0


class TestGetDbInventory:
    def test_empty_database(self, temp_db: sqlite3.Connection):
        inventory = db_inventory(temp_db)
        assert inventory == {}

    def test_returns_email_paths(self, temp_db: sqlite3.Connection):
        # Insert emails with paths
        temp_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject, emlx_path)
               VALUES (1, 'acc1', 'INBOX', 'Test', '/path/to/1.emlx')"""
        )
        temp_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject, emlx_path)
               VALUES (2, 'acc1', 'INBOX', 'Test2', '/path/to/2.emlx')"""
        )
        temp_db.commit()

        inventory = db_inventory(temp_db)
        assert len(inventory) == 2
        assert inventory[("acc1", "INBOX", 1)] == "/path/to/1.emlx"
        assert inventory[("acc1", "INBOX", 2)] == "/path/to/2.emlx"

    def test_handles_null_paths(self, temp_db: sqlite3.Connection):
        # Insert email without path (legacy data)
        temp_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject)
               VALUES (1, 'acc1', 'INBOX', 'Test')"""
        )
        temp_db.commit()

        inventory = db_inventory(temp_db)
        assert inventory[("acc1", "INBOX", 1)] == ""


class TestGetDiskInventory:
    def test_empty_directory(self, tmp_path: Path):
        mail_dir = tmp_path / "V10"
        mail_dir.mkdir()
        inventory = disk_inventory(mail_dir)
        assert inventory == {}

    def test_finds_emlx_files(self, tmp_path: Path):
        # Create mail directory structure
        mail_dir = tmp_path / "V10"
        mbox = mail_dir / "account-uuid" / "INBOX.mbox" / "Data" / "Messages"
        mbox.mkdir(parents=True)

        # Create emlx files
        (mbox / "12345.emlx").write_bytes(b"test")
        (mbox / "67890.emlx").write_bytes(b"test")

        inventory = disk_inventory(mail_dir)
        assert len(inventory) == 2
        assert ("account-uuid", "INBOX", 12345) in inventory
        assert ("account-uuid", "INBOX", 67890) in inventory

    def test_includes_partial_files(self, tmp_path: Path):
        """Partial .emlx files are now indexed (#39)."""
        mail_dir = tmp_path / "V10"
        mbox = mail_dir / "acc" / "INBOX.mbox" / "Data" / "Messages"
        mbox.mkdir(parents=True)

        # Create normal and partial files (same message ID)
        (mbox / "12345.emlx").write_bytes(b"test")
        (mbox / "12345.partial.emlx").write_bytes(b"partial")

        inventory = disk_inventory(mail_dir)
        # Both map to the same (acc, INBOX, 12345) key — last one wins
        assert ("acc", "INBOX", 12345) in inventory

    def test_handles_nested_mbox_structure(self, tmp_path: Path):
        mail_dir = tmp_path / "V10"
        # Deep nesting: acc/Folder.mbox/Subfolder.mbox/Data/Messages/
        mbox = (
            mail_dir
            / "acc"
            / "Folder.mbox"
            / "Subfolder.mbox"
            / "Data"
            / "Messages"
        )
        mbox.mkdir(parents=True)
        (mbox / "1.emlx").write_bytes(b"test")

        inventory = disk_inventory(mail_dir)
        assert len(inventory) == 1


class TestSyncFromDisk:
    @pytest.fixture
    def sync_db(self, tmp_path: Path):
        """Create a database for sync testing."""
        db_path = tmp_path / "sync_test.db"
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            "INSERT INTO schema_version (version) VALUES (?)",
            (SCHEMA_VERSION,),
        )
        conn.commit()
        yield conn
        conn.close()

    @pytest.fixture
    def mail_dir(self, tmp_path: Path) -> Path:
        """Create a mock mail directory."""
        mail_dir = tmp_path / "Mail" / "V10"
        mail_dir.mkdir(parents=True)
        return mail_dir

    def _create_emlx(
        self, mail_dir: Path, account: str, mailbox: str, msg_id: int
    ) -> Path:
        """Helper to create a valid emlx file."""
        mbox = mail_dir / account / f"{mailbox}.mbox" / "Data" / "Messages"
        mbox.mkdir(parents=True, exist_ok=True)

        # Create minimal valid emlx
        emlx_path = mbox / f"{msg_id}.emlx"
        mime = b"From: test@test.com\nSubject: Test\n\nBody text"
        content = f"{len(mime)}\n".encode() + mime
        emlx_path.write_bytes(content)
        return emlx_path

    def test_sync_empty_both(self, sync_db: sqlite3.Connection, mail_dir: Path):
        result = sync_from_disk(sync_db, mail_dir)
        assert result.added == 0
        assert result.deleted == 0
        assert result.moved == 0

    def test_sync_detects_new_emails(
        self, sync_db: sqlite3.Connection, mail_dir: Path
    ):
        """New files on disk should be added to DB."""
        self._create_emlx(mail_dir, "acc1", "INBOX", 1001)
        self._create_emlx(mail_dir, "acc1", "INBOX", 1002)

        result = sync_from_disk(sync_db, mail_dir)
        assert result.added == 2
        assert result.deleted == 0

        # Verify in DB
        cursor = sync_db.execute("SELECT COUNT(*) FROM emails")
        assert cursor.fetchone()[0] == 2

    def test_sync_detects_deleted_emails(
        self, sync_db: sqlite3.Connection, mail_dir: Path
    ):
        # Pre-populate DB with an email that doesn't exist on disk
        sync_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject, emlx_path)
               VALUES (999, 'ghost', 'INBOX', 'Deleted', '/gone.emlx')"""
        )
        sync_db.commit()

        result = sync_from_disk(sync_db, mail_dir)
        assert result.deleted == 1

        # Verify removed from DB
        cursor = sync_db.execute("SELECT COUNT(*) FROM emails")
        assert cursor.fetchone()[0] == 0

    def test_sync_detects_moved_emails(
        self, sync_db: sqlite3.Connection, mail_dir: Path
    ):
        # Create file at new location
        new_path = self._create_emlx(mail_dir, "acc1", "Archive", 1001)

        # Pre-populate DB with old path
        sync_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject, emlx_path)
               VALUES (1001, 'acc1', 'Archive', 'Moved', '/old/path.emlx')"""
        )
        sync_db.commit()

        result = sync_from_disk(sync_db, mail_dir)
        assert result.moved == 1

        # Verify path updated
        cursor = sync_db.execute(
            "SELECT emlx_path FROM emails WHERE message_id = 1001"
        )
        assert str(new_path) in cursor.fetchone()[0]

    def test_sync_sorts_new_by_mtime(
        self, sync_db: sqlite3.Connection, mail_dir: Path
    ):
        """With cap=1, the newer file should be indexed."""

        # Create older file first
        older = self._create_emlx(mail_dir, "acc1", "INBOX", 1001)
        time.sleep(0.05)
        # Create newer file
        self._create_emlx(mail_dir, "acc1", "INBOX", 1002)

        # Make sure mtime differs
        os.utime(older, (time.time() - 100, time.time() - 100))

        with patch(
            "apple_mail_mcp.index.sync.get_index_max_emails",
            return_value=1,
        ):
            result = sync_from_disk(sync_db, mail_dir)

        # Only 1 should be indexed (the newer one, msg 1002)
        assert result.added == 1
        cursor = sync_db.execute("SELECT message_id FROM emails")
        msg_id = cursor.fetchone()["message_id"]
        assert msg_id == 1002

    def test_sync_logs_cap_warning(
        self, sync_db: sqlite3.Connection, mail_dir: Path, caplog
    ):
        """Sync logs an aggregate cap warning when mailboxes hit limit."""

        # Create more files than the cap
        for i in range(3):
            self._create_emlx(mail_dir, "acc1", "INBOX", 2000 + i)

        with (
            patch(
                "apple_mail_mcp.index.sync.get_index_max_emails",
                return_value=1,
            ),
            caplog.at_level(logging.WARNING),
        ):
            sync_from_disk(sync_db, mail_dir)

        assert "hit cap" in caplog.text
