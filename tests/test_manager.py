"""Tests for IndexManager class.

Tests the central orchestration class for the FTS5 search index:
- Singleton pattern
- Index existence checking
- Sync operations
- Staleness detection
- Search delegation
- Statistics
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from apple_mail_mcp.index import manager as manager_module
from apple_mail_mcp.index.manager import IndexManager, IndexStats
from apple_mail_mcp.index.schema import parse_failure_row, record_failure
from tests.helpers import INSERT_EMAIL_SQL


class TestIndexManagerSingleton:
    def teardown_method(self):
        """Reset singleton after each test."""
        IndexManager._instance = None

    def test_get_instance_returns_same_object(self):
        m1 = IndexManager.get_instance()
        m2 = IndexManager.get_instance()
        assert m1 is m2

    def test_reset_clears_singleton(self):
        """Resetting _instance creates new manager."""
        m1 = IndexManager.get_instance()
        IndexManager._instance = None
        m2 = IndexManager.get_instance()
        assert m1 is not m2

    def test_custom_db_path_is_used(self, tmp_path):
        custom_path = tmp_path / "custom.db"
        manager = IndexManager(db_path=custom_path)
        assert manager.db_path == custom_path


class TestHasIndex:
    def teardown_method(self):
        IndexManager._instance = None

    @pytest.mark.parametrize(
        "file_exists, expected", [(False, False), (True, True)]
    )
    def test_has_index_reflects_db_existence(
        self, tmp_path, file_exists, expected
    ):
        """has_index returns True iff the database file exists."""
        db_path = tmp_path / "test.db"
        if file_exists:
            db_path.touch()
        manager = IndexManager(db_path=db_path)
        assert manager.has_index() is expected


class TestGetStats:
    def teardown_method(self):
        IndexManager._instance = None

    def test_get_stats_returns_index_stats(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)

        # Initialize the database by getting connection
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox, subject) "
            "VALUES (1, 'test', 'INBOX', 'Test')"
        )
        conn.commit()

        stats = manager.get_stats()

        assert isinstance(stats, IndexStats)
        assert stats.email_count == 1
        assert stats.mailbox_count == 1

    def test_get_stats_reports_zero_for_empty_index(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        manager._get_conn()  # Initialize DB

        stats = manager.get_stats()

        assert stats.email_count == 0
        assert stats.mailbox_count == 0
        assert stats.last_sync is None

    def test_get_stats_calculates_staleness(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()

        # Set a sync time 2 hours ago
        two_hours_ago = (datetime.now() - timedelta(hours=2)).isoformat()
        conn.execute(
            "INSERT INTO sync_state (account, mailbox, last_sync) "
            "VALUES ('test', 'INBOX', ?)",
            (two_hours_ago,),
        )
        conn.commit()

        stats = manager.get_stats()

        assert stats.staleness_hours is not None
        assert 1.9 < stats.staleness_hours < 2.1  # Allow small timing variance


class TestIsStale:
    def teardown_method(self):
        IndexManager._instance = None

    def test_is_stale_returns_true_when_never_synced(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        manager._get_conn()  # Initialize DB

        assert manager.is_stale() is True

    def test_is_stale_returns_true_when_old(self, temp_db_path):
        """is_stale returns True when last sync exceeds threshold."""
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()

        # Set sync time beyond default staleness threshold (24h)
        old_time = (datetime.now() - timedelta(hours=25)).isoformat()
        conn.execute(
            "INSERT INTO sync_state (account, mailbox, last_sync) "
            "VALUES ('test', 'INBOX', ?)",
            (old_time,),
        )
        conn.commit()

        assert manager.is_stale() is True

    def test_is_stale_returns_false_when_recent(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()

        # Set recent sync time
        recent_time = datetime.now().isoformat()
        conn.execute(
            "INSERT INTO sync_state (account, mailbox, last_sync) "
            "VALUES ('test', 'INBOX', ?)",
            (recent_time,),
        )
        conn.commit()

        assert manager.is_stale() is False


class TestSyncUpdates:
    def teardown_method(self):
        IndexManager._instance = None

    @patch("apple_mail_mcp.index.sync.sync_from_disk")
    @patch("apple_mail_mcp.index.disk.find_mail_directory")
    def test_sync_updates_calls_disk_sync(
        self, mock_find, mock_sync, temp_db_path
    ):
        mock_find.return_value = Path("/fake/mail")
        mock_result = MagicMock()
        mock_result.total_changes = 5
        mock_sync.return_value = mock_result

        manager = IndexManager(db_path=temp_db_path)
        result = manager.sync_updates()

        assert result == 5
        mock_sync.assert_called_once()

    @pytest.mark.parametrize("error_cls", [FileNotFoundError, PermissionError])
    @patch("apple_mail_mcp.index.disk.find_mail_directory")
    def test_sync_updates_handles_inaccessible_mail_dir(
        self, mock_find, error_cls, temp_db_path
    ):
        mock_find.side_effect = error_cls("Cannot access")

        manager = IndexManager(db_path=temp_db_path)
        assert manager.sync_updates() == 0


class TestSearch:
    def teardown_method(self):
        IndexManager._instance = None

    @patch("apple_mail_mcp.index.search.search_fts")
    def test_search_delegates_to_search_fts(self, mock_search, temp_db_path):
        mock_search.return_value = []

        manager = IndexManager(db_path=temp_db_path)
        manager._get_conn()  # Initialize connection

        manager.search("invoice", account="Work", mailbox="INBOX", limit=10)

        mock_search.assert_called_once()
        call_args = mock_search.call_args
        assert call_args[0][1] == "invoice"  # query
        assert call_args[1]["account"] == "Work"
        assert call_args[1]["mailbox"] == "INBOX"
        assert call_args[1]["limit"] == 10


class TestClose:
    def teardown_method(self):
        IndexManager._instance = None

    def test_close_is_idempotent(self, temp_db_path):
        """close() closes the connection and can be called repeatedly."""
        manager = IndexManager(db_path=temp_db_path)
        manager._get_conn()

        manager.close()
        assert manager._conn is None

        manager.close()  # Should not raise
        assert manager._conn is None


class TestFindEmailLocation:
    """Tests for find_email_location (#37)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_found(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (42, 'uuid-1', 'INBOX')"
        )
        conn.commit()

        result = manager.find_email_location(42)
        assert result == ("uuid-1", "INBOX")

    def test_not_found(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        manager._get_conn()

        assert manager.find_email_location(999) is None

    def test_with_filters(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (42, 'uuid-1', 'INBOX')"
        )
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (42, 'uuid-2', 'Sent')"
        )
        conn.commit()

        result = manager.find_email_location(
            42, account="uuid-2", mailbox="Sent"
        )
        assert result == ("uuid-2", "Sent")


class TestFindEmailPath:
    """Tests for find_email_path (#37)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_found(self, temp_db_path, tmp_path, monkeypatch):
        mail_dir = tmp_path / "Mail" / "V10"
        mail_dir.mkdir(parents=True)
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory", lambda: mail_dir
        )
        path = mail_dir / "uuid-1" / "INBOX.mbox" / "42.emlx"
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, emlx_path) "
            "VALUES (42, 'uuid-1', 'INBOX', ?)",
            (str(path),),
        )
        conn.commit()

        result = manager.find_email_path(42)
        assert result is not None
        assert result == path

    @pytest.mark.parametrize(
        "planted", ["/etc/passwd", "{mail}/../../secret.emlx", "{mail}0/x.emlx"]
    )
    def test_rejects_paths_outside_mail_store(
        self, planted, temp_db_path, tmp_path, monkeypatch
    ):
        """A tampered index row must not turn into an arbitrary file read."""
        mail_dir = tmp_path / "Mail" / "V10"
        mail_dir.mkdir(parents=True)
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory", lambda: mail_dir
        )
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox, emlx_path) "
            "VALUES (42, 'uuid-1', 'INBOX', ?)",
            (planted.format(mail=mail_dir),),
        )
        conn.commit()
        assert manager.find_email_path(42) is None

    def test_null_path(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (42, 'uuid-1', 'INBOX')"
        )
        conn.commit()

        assert manager.find_email_path(42) is None


class TestDeleteEmail:
    """Tests for delete_email (#74)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_deletes_matching_row(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject, sender, content) "
            "VALUES (42, 'uuid-1', 'INBOX', 'Hello', 'a@b.com', 'body')"
        )
        conn.commit()

        deleted = manager.delete_email(42)

        assert deleted == 1
        assert manager.find_email_path(42) is None
        # FTS5 row should be gone too via the AFTER DELETE trigger
        fts_count = conn.execute(
            "SELECT COUNT(*) AS n FROM emails_fts WHERE subject MATCH 'Hello'"
        ).fetchone()["n"]
        assert fts_count == 0

    def test_returns_zero_when_no_match(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        assert manager.delete_email(999) == 0

    def test_scopes_by_account_and_mailbox(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (42, 'uuid-A', 'INBOX')"
        )
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (42, 'uuid-B', 'INBOX')"
        )
        conn.commit()

        deleted = manager.delete_email(42, account="uuid-A", mailbox="INBOX")

        assert deleted == 1
        # The uuid-B row survives
        remaining = conn.execute(
            "SELECT account FROM emails WHERE message_id = 42"
        ).fetchall()
        assert len(remaining) == 1
        assert remaining[0]["account"] == "uuid-B"


class TestBuildFromDiskTriggers:
    """Verify FTS5 triggers are reactivated after build_from_disk.

    Regression for the watcher race: if triggers were recreated AFTER
    rebuild_fts_index (the old order), any INSERT that landed between
    rebuild and recreation would never enter emails_fts. The reorder
    in build_from_disk fixes that — this test verifies the invariant
    that any INSERT after build_from_disk fires the trigger.
    """

    def teardown_method(self):
        IndexManager._instance = None

    def test_after_insert_trigger_active_post_build(
        self, tmp_path, temp_db_path, monkeypatch
    ):
        manager = IndexManager(db_path=temp_db_path)

        # Empty mail dir — build_from_disk traverses nothing.
        empty_mail = tmp_path / "Mail" / "V10"
        empty_mail.mkdir(parents=True)
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: empty_mail,
        )
        manager.build_from_disk()

        conn = manager._get_conn()

        # Post-build INSERT should fire the AFTER INSERT trigger and
        # land in emails_fts.
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject, sender, content) "
            "VALUES (1, 'acc', 'INBOX', 'Hello world', 's@x.com', 'Body')"
        )
        conn.commit()

        match_count = conn.execute(
            "SELECT COUNT(*) AS n FROM emails_fts "
            "WHERE emails_fts MATCH 'Hello'"
        ).fetchone()["n"]
        assert match_count == 1, (
            "AFTER INSERT trigger missing — emails_fts not populated. "
            "Likely the trigger recreation order regressed."
        )

    def test_after_delete_trigger_active_post_build(
        self, tmp_path, temp_db_path, monkeypatch
    ):
        manager = IndexManager(db_path=temp_db_path)

        empty_mail = tmp_path / "Mail" / "V10"
        empty_mail.mkdir(parents=True)
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: empty_mail,
        )
        manager.build_from_disk()

        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject, sender, content) "
            "VALUES (2, 'acc', 'INBOX', 'Goodbye', 's@x.com', 'Body')"
        )
        conn.execute("DELETE FROM emails WHERE message_id = 2")
        conn.commit()

        match_count = conn.execute(
            "SELECT COUNT(*) AS n FROM emails_fts "
            "WHERE emails_fts MATCH 'Goodbye'"
        ).fetchone()["n"]
        assert match_count == 0, (
            "AFTER DELETE trigger missing — emails_fts retained a deleted row."
        )

    def test_triggers_present_when_rebuild_fts_runs(
        self, tmp_path, temp_db_path, monkeypatch
    ):
        """Order regression: triggers must be recreated BEFORE
        rebuild_fts_index runs. If the order is reversed, any
        concurrent INSERT during the rebuild window lands in `emails`
        but never reaches `emails_fts`.
        """
        manager = IndexManager(db_path=temp_db_path)

        # Fake mail dir with one valid .emlx so total_indexed > 0
        # and rebuild_fts_index actually runs.
        mail_dir = tmp_path / "Mail" / "V10"
        mbox = mail_dir / "acc1" / "INBOX.mbox" / "Data" / "Messages"
        mbox.mkdir(parents=True)
        emlx = mbox / "1001.emlx"
        mime = b"From: t@t.com\nSubject: Test\n\nBody"
        emlx.write_bytes(f"{len(mime)}\n".encode() + mime)

        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: mail_dir,
        )

        ran: list[str] = []
        real_init = manager_module.init_database

        def traced_init(*args, **kwargs):
            conn = real_init(*args, **kwargs)
            conn.set_trace_callback(ran.append)
            return conn

        monkeypatch.setattr(manager_module, "init_database", traced_init)
        manager.build_from_disk()

        rebuilt = next(i for i, q in enumerate(ran) if "'rebuild'" in q)
        for trigger in ("emails_ai", "emails_ad", "emails_au"):
            assert any(
                "CREATE TRIGGER" in q and trigger in q for q in ran[:rebuilt]
            ), f"{trigger} missing while the FTS index was rebuilt"


class TestParseFailureDLQ:
    def _fail(self, conn, error, path="/path/42.emlx"):
        record_failure(conn, parse_failure_row(path, "uuid-1", "INBOX", error))

    def test_repeats_count_up_and_keep_the_latest_error(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        self._fail(conn, ValueError("first"))
        self._fail(conn, OSError("x" * 1000))
        row = conn.execute("SELECT * FROM failed_index_jobs").fetchone()
        assert (row["account"], row["mailbox"]) == ("uuid-1", "INBOX")
        assert row["attempt_count"] == 2
        assert row["error_type"] == "OSError"
        assert row["error_message"] == "x" * 500

    def test_get_stats_includes_failed_jobs_count(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        self._fail(manager._get_conn(), ValueError("a"), "/a.emlx")
        self._fail(manager._get_conn(), ValueError("b"), "/b.emlx")
        assert manager.get_stats().failed_jobs_count == 2


class TestSearchAttachments:
    """Tests for search_attachments (#37)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_basic(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject, sender, "
            "date_received, attachment_count) "
            "VALUES (1, 'acc', 'INBOX', 'Test', 'a@b.com', "
            "'2024-01-01', 1)"
        )
        rowid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO attachments "
            "(email_rowid, filename, mime_type, file_size) "
            "VALUES (?, 'invoice.pdf', 'application/pdf', 100)",
            (rowid,),
        )
        conn.commit()

        results = manager.search_attachments("invoice")
        assert len(results) == 1
        assert results[0]["filename"] == "invoice.pdf"

    def test_with_filters(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject, sender, "
            "date_received, attachment_count) "
            "VALUES (1, 'acc1', 'INBOX', 'Test', 'a@b.com', "
            "'2024-01-01', 1)"
        )
        rowid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO attachments "
            "(email_rowid, filename) VALUES (?, 'doc.pdf')",
            (rowid,),
        )
        conn.commit()

        # Should find with matching account
        results = manager.search_attachments("doc", account="acc1")
        assert len(results) == 1

        # Should not find with wrong account
        results = manager.search_attachments("doc", account="other")
        assert len(results) == 0


class TestGetStatsWithCapped:
    """Tests for capped_mailboxes in IndexStats (#17)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_get_stats_includes_capped_mailboxes(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()

        # Insert emails to hit the cap (default 5000)
        # Use a smaller cap via env override
        for i in range(3):
            conn.execute(
                "INSERT INTO emails (message_id, account, mailbox) "
                f"VALUES ({i}, 'acc', 'INBOX')"
            )
        conn.commit()

        with patch(
            "apple_mail_mcp.config.get_index_max_emails",
            return_value=3,
        ):
            stats = manager.get_stats()

        assert stats.capped_mailboxes == 1

    def test_no_capped_mailboxes(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (1, 'acc', 'INBOX')"
        )
        conn.commit()

        stats = manager.get_stats()
        assert stats.capped_mailboxes == 0


class TestDiskCountCache:
    """Tests for the get_stats() disk inventory TTL cache (#78)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_disk_count_cached_across_calls(self, temp_db_path, monkeypatch):
        manager = IndexManager(db_path=temp_db_path)

        call_count = {"n": 0}

        def fake_inventory(mail_dir, exclude_account_uuids=None):
            call_count["n"] += 1
            return [("acc", "INBOX", i, "/p") for i in range(7)]

        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: "/fake",
        )
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.iter_disk_inventory",
            fake_inventory,
        )

        # First call walks; second call returns cached value.
        s1 = manager.get_stats()
        s2 = manager.get_stats()
        assert s1.disk_email_count == 7
        assert s2.disk_email_count == 7
        assert call_count["n"] == 1, "second get_stats should hit cache"

    def test_disk_count_cache_expires(self, temp_db_path, monkeypatch):
        manager = IndexManager(db_path=temp_db_path)
        manager._DISK_COUNT_TTL_SEC = 0.05

        call_count = {"n": 0}

        def fake_inventory(mail_dir, exclude_account_uuids=None):
            call_count["n"] += 1
            return [("acc", "INBOX", i, "/p") for i in range(3)]

        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: "/fake",
        )
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.iter_disk_inventory",
            fake_inventory,
        )

        manager.get_stats()
        assert call_count["n"] == 1
        time.sleep(0.06)
        manager.get_stats()
        assert call_count["n"] == 2, "cache should re-fetch after TTL expiry"

    def test_disk_count_failure_not_cached(self, temp_db_path, monkeypatch):
        # Permission errors must not be cached — the next call should
        # retry in case Full Disk Access has since been granted.
        manager = IndexManager(db_path=temp_db_path)

        call_count = {"n": 0}

        def boom(_, exclude_account_uuids=None):
            call_count["n"] += 1
            raise PermissionError("no FDA")

        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: "/fake",
        )
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.iter_disk_inventory",
            boom,
        )

        s1 = manager.get_stats()
        s2 = manager.get_stats()
        assert s1.disk_email_count is None
        assert s2.disk_email_count is None
        assert call_count["n"] == 2, "failures must not be cached"

    def test_invalidate_disk_count_cache(self, temp_db_path, monkeypatch):
        manager = IndexManager(db_path=temp_db_path)

        call_count = {"n": 0}

        def fake_inventory(_, exclude_account_uuids=None):
            call_count["n"] += 1
            return [("acc", "INBOX", i, "/p") for i in range(5)]

        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: "/fake",
        )
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.iter_disk_inventory",
            fake_inventory,
        )

        manager.get_stats()
        manager.invalidate_disk_count_cache()
        manager.get_stats()
        assert call_count["n"] == 2, "invalidate should force a re-walk"


class TestWatcher:
    def teardown_method(self):
        IndexManager._instance = None

    def test_watcher_not_running_initially_and_stop_is_safe(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        assert manager.watcher_running is False
        manager.stop_watcher()  # Should not raise
        assert manager.watcher_running is False


class TestIndexWriterGate:
    """index_writer=False (#106): this process lost the writer lock.

    Orchestrated writers refuse loudly; opportunistic writes (reachable
    from read paths like get_email's stale-entry cleanup) no-op so the
    winning process's sync/watcher reconciles instead.
    """

    def teardown_method(self):
        IndexManager._instance = None

    def test_defaults_to_writer(self, temp_db_path):
        assert IndexManager(db_path=temp_db_path).index_writer is True

    @pytest.mark.parametrize(
        "method,args",
        [
            ("sync_updates", ()),
            ("build_from_disk", ()),
            ("rebuild", ()),
            ("start_watcher", ()),
        ],
    )
    def test_orchestrated_writers_raise_when_passive(
        self, temp_db_path, method, args
    ):
        manager = IndexManager(db_path=temp_db_path)
        manager.index_writer = False
        with pytest.raises(RuntimeError, match="index-passive"):
            getattr(manager, method)(*args)

    def test_delete_email_noops_when_passive(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        manager.index_writer = False
        assert manager.delete_email(12345) == 0
        # The gate short-circuits before a connection is opened.
        assert not temp_db_path.exists()


class TestIsEmpty:
    def teardown_method(self):
        IndexManager._instance = None

    def test_fresh_index_is_empty(self, temp_db_path):
        """A database created but never filled holds no emails."""
        manager = IndexManager(db_path=temp_db_path)
        assert manager.is_empty() is True

    def test_index_with_rows_is_not_empty(self, temp_db_path):
        """One indexed email is enough to answer queries."""

        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            INSERT_EMAIL_SQL,
            (
                1001,
                "acct-uuid",
                "INBOX",
                "Quarterly report",
                "boss@company.com",
                "Body text",
                "2026-01-15T10:30:00",
                None,
                0,
            ),
        )
        conn.commit()

        assert manager.is_empty() is False


class TestSyncBlockedReason:
    """A blocked sync returns 0 changes — the same as a clean one.

    Without a recorded reason the caller reports "index up to date"
    while the index quietly goes stale (#110).
    """

    def teardown_method(self):
        IndexManager._instance = None

    @pytest.mark.parametrize(
        "error_cls, expected",
        [(PermissionError, "permission"), (FileNotFoundError, "missing")],
    )
    @patch("apple_mail_mcp.index.disk.find_mail_directory")
    def test_blocked_sync_records_why(
        self, mock_find, error_cls, expected, temp_db_path
    ):
        mock_find.side_effect = error_cls("Cannot access")

        manager = IndexManager(db_path=temp_db_path)
        assert manager.sync_updates() == 0
        assert manager.last_sync_blocked == expected

    @patch("apple_mail_mcp.index.sync.sync_from_disk")
    @patch("apple_mail_mcp.index.disk.find_mail_directory")
    def test_successful_sync_clears_a_previous_block(
        self, mock_find, mock_sync, temp_db_path
    ):
        """Granting access mid-session must clear the warning state."""
        mock_find.side_effect = PermissionError("Cannot access")
        manager = IndexManager(db_path=temp_db_path)
        manager.sync_updates()
        assert manager.last_sync_blocked == "permission"

        mock_find.side_effect = None
        mock_find.return_value = Path("/fake/mail")
        mock_result = MagicMock()
        mock_result.total_changes = 3
        mock_sync.return_value = mock_result

        assert manager.sync_updates() == 3
        assert manager.last_sync_blocked is None
