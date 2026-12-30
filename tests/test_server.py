"""Tests for MCP server tools.

Tests the 6 MCP tools exposed by server.py:
- list_accounts
- list_mailboxes
- get_emails
- get_email
- search

Uses mocking to avoid actual JXA execution (which requires macOS + Mail.app).
"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import stat as stat_mod
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import Client

import apple_mail_mcp.server as server_module
import apple_mail_mcp.triage as triage_module
from apple_mail_mcp.config import set_read_only_mode
from apple_mail_mcp.index.accounts import AccountMap
from apple_mail_mcp.index.disk import EmlxEmail, LinkInfo
from apple_mail_mcp.index.envelope_direct import (
    envelope_index_path as _real_envelope_index_path,
)
from apple_mail_mcp.index.manager import IndexStats
from apple_mail_mcp.index.search import SearchResult
from apple_mail_mcp.server import (
    MAX_RESULT_LIMIT,
    _clamped_env_int,
    _cleanup_old_attachments,
    _ensure_writable,
    _validate_date,
    _validate_pagination,
    get_attachment,
    get_email,
    get_email_attachment,
    get_email_links,
    get_emails,
    index_status,
    list_accounts,
    list_mailboxes,
    mcp,
    search,
)


@pytest.fixture(autouse=True)
def _isolate_server_singletons(monkeypatch):
    """Clear AccountMap state and force Strategy 0 unavailable.

    Without the cache reset, an AccountMap populated by one test
    leaks into the next and tests that mock `execute_with_core_async`
    never actually invoke the mock.

    Without the envelope-index disable, existing tests that mock
    `execute_query_async` (the JXA fallback for get_emails) would
    be bypassed because the envelope-index SQLite would be read
    directly on a real macOS test host. Tests that want to
    exercise Strategy 0 explicitly override these patches via
    `monkeypatch.setattr(...)` of their own.
    """

    AccountMap._instance = None
    monkeypatch.setattr(
        "apple_mail_mcp.index.envelope_direct.envelope_index_path",
        lambda mail_dir: Path("/nonexistent/Envelope Index"),
    )
    yield
    AccountMap._instance = None


class TestListAccounts:
    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_returns_account_list(self, mock_exec):
        mock_exec.return_value = [
            {"name": "Work", "id": "abc123"},
            {"name": "Personal", "id": "def456"},
        ]

        result = await list_accounts()

        assert len(result) == 2
        assert result[0]["name"] == "Work"
        assert result[1]["name"] == "Personal"
        mock_exec.assert_called_once()

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_returns_empty_list_when_no_accounts(self, mock_exec):
        mock_exec.return_value = []

        result = await list_accounts()

        assert result == []


class TestListMailboxes:
    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_returns_mailbox_list(self, mock_exec):
        mock_exec.return_value = [
            {"name": "INBOX", "unreadCount": 5},
            {"name": "Sent", "unreadCount": 0},
        ]

        result = await list_mailboxes("Work")

        assert len(result) == 2
        assert result[0]["name"] == "INBOX"
        assert result[0]["unreadCount"] == 5

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_uses_default_account_when_none(self, mock_exec):
        mock_exec.return_value = []

        await list_mailboxes(None)

        # Should still call execute - the script handles None account
        mock_exec.assert_called_once()


class TestGetEmails:
    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_falls_back_to_jxa_without_full_disk_access(
        self, mock_exec, monkeypatch
    ):
        """No Full Disk Access -> find_mail_directory raises
        PermissionError -> get_emails must fall back to JXA, not error."""

        def _no_fda():
            raise PermissionError("Cannot access ~/Library/Mail/V10")

        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory", _no_fda
        )
        mock_exec.return_value = [
            {
                "id": 7,
                "subject": "Fallback",
                "sender": "a@b.c",
                "date_received": "2024-01-15T10:00:00",
                "read": False,
                "flagged": False,
            }
        ]

        result = await get_emails(filter="unread")

        assert len(result) == 1
        assert result[0]["subject"] == "Fallback"
        mock_exec.assert_called_once()

    @patch("apple_mail_mcp.server.execute_with_core_async")
    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_strategy0_reads_envelope_index_under_mail_dir(
        self, mock_query, mock_core, monkeypatch, tmp_path
    ):
        """Full Disk Access -> served from <mail_dir>/MailData/Envelope Index.

        Only ``find_mail_directory`` is faked: the path derivation,
        default-account scoping, mailbox resolution and SQL all run for
        real, and neither JXA entry point may be called. Every other
        test stubs this path out, so without this one a broken fast
        path would only show up as a silent (slow) JXA fallback.
        """

        mail_dir = tmp_path / "V10"
        (mail_dir / "MailData").mkdir(parents=True)
        conn = sqlite3.connect(mail_dir / "MailData" / "Envelope Index")
        conn.executescript(
            """
            CREATE TABLE subjects (ROWID INTEGER PRIMARY KEY, subject TEXT);
            CREATE TABLE addresses (
                ROWID INTEGER PRIMARY KEY, address TEXT, comment TEXT
            );
            CREATE TABLE mailboxes (ROWID INTEGER PRIMARY KEY, url TEXT);
            CREATE TABLE messages (
                ROWID INTEGER PRIMARY KEY, message_id INTEGER,
                sender INTEGER, subject INTEGER, date_received INTEGER,
                mailbox INTEGER, read INTEGER DEFAULT 0,
                flagged INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0
            );
            INSERT INTO subjects VALUES (1, 'Hello'), (2, 'Urgent');
            INSERT INTO addresses VALUES
              (1, 'alice@example.com', ''), (2, 'bob@example.com', '');
            INSERT INTO mailboxes VALUES
              (1, 'imap://ACCOUNT-A/INBOX'),
              (2, 'imap://ACCOUNT-A/Archive'),
              (3, 'imap://ACCOUNT-B/INBOX');
            INSERT INTO messages VALUES
              (1, 100, 1, 1, 800000000, 1, 0, 0, 0),  -- match
              (2, 200, 2, 2, 800001000, 1, 0, 1, 0),  -- match, newest
              (3, 300, 1, 1, 800002000, 1, 1, 0, 0),  -- read
              (4, 400, 1, 1, 800003000, 2, 0, 0, 0),  -- other mailbox
              (5, 500, 1, 1, 800004000, 3, 0, 0, 0),  -- other account
              (6, 600, 1, 1, 800005000, 1, 0, 0, 1);  -- deleted
            """
        )
        conn.commit()
        conn.close()

        # Opt out of this module's autouse envelope_index_path stub.
        monkeypatch.setattr(
            "apple_mail_mcp.index.envelope_direct.envelope_index_path",
            _real_envelope_index_path,
        )
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory", lambda: mail_dir
        )
        # Warm cache: no default account configured, so Strategy 0
        # scopes to the first cached account (Work = ACCOUNT-A).
        AccountMap.get_instance().load_from_jxa(
            [
                {"name": "Work", "id": "ACCOUNT-A"},
                {"name": "Home", "id": "ACCOUNT-B"},
            ]
        )

        result = await get_emails(filter="unread")

        assert [e["id"] for e in result] == [2, 1]
        assert result[0]["subject"] == "Urgent"
        assert result[0]["sender"] == "bob@example.com"
        assert result[0]["read"] is False
        assert result[0]["flagged"] is True
        mock_query.assert_not_called()
        mock_core.assert_not_called()

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_filter_all_returns_emails(self, mock_exec):
        mock_exec.return_value = [
            {
                "id": 1,
                "subject": "Test",
                "sender": "test@example.com",
                "date_received": "2024-01-15T10:00:00",
                "read": True,
                "flagged": False,
            }
        ]

        result = await get_emails(filter="all")

        assert len(result) == 1
        assert result[0]["subject"] == "Test"

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_filter_unread_adds_read_status_condition(self, mock_exec):
        mock_exec.return_value = []

        await get_emails(filter="unread")

        # Verify the query was built with the unread filter
        script = mock_exec.call_args[0][0]
        assert "readStatus[i] === false" in script

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_filter_flagged_adds_flagged_condition(self, mock_exec):
        mock_exec.return_value = []

        await get_emails(filter="flagged")

        script = mock_exec.call_args[0][0]
        assert "flaggedStatus[i] === true" in script

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_filter_today_uses_mailcore_today(self, mock_exec):
        mock_exec.return_value = []

        await get_emails(filter="today")

        script = mock_exec.call_args[0][0]
        assert "MailCore.today()" in script

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_filter_last_7_days_uses_days_ago(self, mock_exec):
        """get_emails with filter='last_7_days' uses MailCore.daysAgo(7)."""
        mock_exec.return_value = []

        await get_emails(filter="last_7_days")

        script = mock_exec.call_args[0][0]
        assert "MailCore.daysAgo(7)" in script

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_filter_this_week_alias(self, mock_exec):
        """get_emails with filter='this_week' works as alias for last_7_days."""
        mock_exec.return_value = []

        await get_emails(filter="this_week")

        script = mock_exec.call_args[0][0]
        assert "MailCore.daysAgo(7)" in script

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_respects_limit_parameter(self, mock_exec):
        mock_exec.return_value = []

        await get_emails(limit=10)

        script = mock_exec.call_args[0][0]
        # The limit appears in the loop condition
        assert "results.slice(0, 10)" in script

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_uses_specified_account_and_mailbox(self, mock_exec):
        mock_exec.return_value = []

        await get_emails(account="Work", mailbox="INBOX")

        script = mock_exec.call_args[0][0]
        assert '"Work"' in script
        assert '"INBOX"' in script


class TestGetEmail:
    @patch("apple_mail_mcp.server._get_index_manager")
    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_returns_full_email(self, mock_exec, mock_mgr):
        mock_mgr.return_value.has_index.return_value = False
        mock_exec.return_value = {
            "id": 12345,
            "subject": "Meeting notes",
            "sender": "boss@company.com",
            "content": "Here are the notes from today's meeting...",
            "date_received": "2024-01-15T10:00:00",
            "date_sent": "2024-01-15T09:58:00",
            "read": True,
            "flagged": False,
            "reply_to": "boss@company.com",
            "message_id": "<abc123@mail.example.com>",
        }

        result = await get_email(12345)

        assert result["id"] == 12345
        assert result["subject"] == "Meeting notes"
        assert "notes from today" in result["content"]

    @patch("apple_mail_mcp.server._get_index_manager")
    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_includes_message_id_in_script(self, mock_exec, mock_mgr):
        mock_mgr.return_value.has_index.return_value = False
        mock_exec.return_value = {"id": 99999}

        await get_email(99999, account="Work", mailbox="INBOX")

        call_args = mock_exec.call_args[0][0]  # First positional arg
        assert "99999" in call_args
        assert "targetId" in call_args

    @patch("apple_mail_mcp.server._get_account_map")
    @patch("apple_mail_mcp.server._get_index_manager")
    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_strategy0_reads_from_disk(
        self, mock_exec, mock_mgr, mock_acct_map
    ):
        """Strategy 0 reads directly from .emlx without JXA."""

        parsed = EmlxEmail(
            id=42,
            subject="Disk email",
            sender="alice@example.com",
            content="Read from disk",
            date_received="2025-01-01T00:00:00",
            emlx_path=Path("/tmp/fake.emlx"),
            read=True,
            flagged=False,
            date_sent="2025-01-01T00:00:00",
            reply_to="",
            message_id_header="<abc@example.com>",
            to=[{"name": "Bob", "address": "bob@example.com"}],
        )

        mock_mgr.return_value.has_index.return_value = True
        mock_mgr.return_value.find_email_path.return_value = Path(
            "/tmp/fake.emlx"
        )

        acct_map = mock_acct_map.return_value
        acct_map.ensure_loaded = AsyncMock()
        acct_map.name_to_uuid.return_value = None

        with (
            patch(
                "apple_mail_mcp.index.disk.parse_emlx",
                return_value=parsed,
            ),
            patch("pathlib.Path.exists", return_value=True),
        ):
            result = await get_email(42)

        assert result["id"] == 42
        assert result["subject"] == "Disk email"
        assert result["read"] is True
        assert result["message_id"] == "<abc@example.com>"
        assert result["to"] == [{"name": "Bob", "address": "bob@example.com"}]
        assert result["cc"] == []
        # JXA should NOT have been called
        mock_exec.assert_not_called()

    @patch("apple_mail_mcp.server._get_account_map")
    @patch("apple_mail_mcp.server._get_index_manager")
    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_strategy0_falls_through_on_failure(
        self, mock_exec, mock_mgr, mock_acct_map
    ):
        """Strategy 0 failure falls through to JXA strategies."""

        # Strategy 0: index exists but find_email_path returns None
        mock_mgr.return_value.has_index.return_value = True
        mock_mgr.return_value.find_email_path.return_value = None

        acct_map = mock_acct_map.return_value
        acct_map.ensure_loaded = AsyncMock()
        acct_map.name_to_uuid.return_value = None

        # Strategy 1 (JXA) should be called as fallback
        mock_exec.return_value = {
            "id": 42,
            "subject": "From JXA",
            "sender": "a@b.com",
            "content": "Body",
            "date_received": "2024-01-01",
            "date_sent": "2024-01-01",
            "read": True,
            "flagged": False,
            "reply_to": "",
            "message_id": "<x>",
            "attachments": [],
        }

        result = await get_email(42, account="Work", mailbox="INBOX")

        assert result["subject"] == "From JXA"
        mock_exec.assert_called()

    @staticmethod
    def _disk_hit(mock_mgr):
        """Wire the index mocks so Strategy 0 finds the message on disk."""

        parsed = EmlxEmail(
            id=42,
            subject="Disk email",
            sender="alice@example.com",
            content="Read from disk",
            date_received="2025-01-01T00:00:00",
            emlx_path=Path("/tmp/fake.emlx"),
        )
        mock_mgr.return_value.has_index.return_value = True
        mock_mgr.return_value.find_email_path.return_value = Path(
            "/tmp/fake.emlx"
        )
        return parsed

    @patch("apple_mail_mcp.server._get_account_map")
    @patch("apple_mail_mcp.server._get_index_manager")
    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_strategy0_skips_jxa_account_map_when_unneeded(
        self, mock_exec, mock_mgr, mock_acct_map, monkeypatch
    ):
        """No account hint + no exclusions: the disk read is JXA-free.

        `AccountMap.ensure_loaded()` is an osascript round-trip
        (~250ms cold). Strategy 0 only needs the map to translate a
        caller-supplied account name or configured exclusions to
        UUIDs, so with neither it must not be loaded at all.
        """

        monkeypatch.delenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", raising=False)
        parsed = self._disk_hit(mock_mgr)
        acct_map = mock_acct_map.return_value
        acct_map.ensure_loaded = AsyncMock()
        acct_map.names_to_uuids.return_value = set()

        with (
            patch(
                "apple_mail_mcp.index.disk.parse_emlx",
                return_value=parsed,
            ),
            patch("pathlib.Path.exists", return_value=True),
        ):
            result = await get_email(42)

        assert result["subject"] == "Disk email"
        acct_map.ensure_loaded.assert_not_awaited()
        acct_map.name_to_uuid.assert_not_called()
        mock_mgr.return_value.find_email_path.assert_called_once_with(
            42, account=None, mailbox=None, exclude_accounts=set()
        )
        mock_exec.assert_not_called()

    @patch("apple_mail_mcp.server._get_account_map")
    @patch("apple_mail_mcp.server._get_index_manager")
    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_strategy0_loads_account_map_for_account_hint(
        self, mock_exec, mock_mgr, mock_acct_map, monkeypatch
    ):
        """An explicit account hint still resolves name -> UUID via the map."""

        monkeypatch.delenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", raising=False)
        parsed = self._disk_hit(mock_mgr)
        acct_map = mock_acct_map.return_value
        acct_map.ensure_loaded = AsyncMock()
        acct_map.get_cached_accounts.return_value = None
        acct_map.name_to_uuid.return_value = "UUID-WORK"
        acct_map.names_to_uuids.return_value = set()

        with (
            patch(
                "apple_mail_mcp.index.disk.parse_emlx",
                return_value=parsed,
            ),
            patch("pathlib.Path.exists", return_value=True),
        ):
            await get_email(42, account="Work")

        acct_map.ensure_loaded.assert_awaited()
        mock_mgr.return_value.find_email_path.assert_called_once_with(
            42, account="UUID-WORK", mailbox=None, exclude_accounts=set()
        )

    @patch("apple_mail_mcp.server._get_account_map")
    @patch("apple_mail_mcp.server._get_index_manager")
    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_strategy0_loads_account_map_when_exclusions_set(
        self, mock_exec, mock_mgr, mock_acct_map, monkeypatch
    ):
        """Configured exclusions keep the UUID gate: the map must load."""

        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "Hidden")
        parsed = self._disk_hit(mock_mgr)
        acct_map = mock_acct_map.return_value
        acct_map.ensure_loaded = AsyncMock()
        acct_map.names_to_uuids.return_value = {"UUID-HIDDEN"}
        # No default account is configured (conftest strips host
        # config), so _resolve_visible_account() must find a visible
        # account in the cache or get_email() refuses to run at all.
        acct_map.get_cached_accounts.return_value = [
            {"name": "Hidden"},
            {"name": "Visible"},
        ]

        with (
            patch(
                "apple_mail_mcp.index.disk.parse_emlx",
                return_value=parsed,
            ),
            patch("pathlib.Path.exists", return_value=True),
        ):
            result = await get_email(42)

        assert result["id"] == 42
        acct_map.ensure_loaded.assert_awaited()
        acct_map.names_to_uuids.assert_called_with({"Hidden"})

    @patch("apple_mail_mcp.server._get_account_map")
    @patch("apple_mail_mcp.server._get_index_manager")
    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_strategy0_cleans_stale_index_entry(
        self, mock_exec, mock_mgr, mock_acct_map
    ):
        """Stale FTS5 entry is auto-cleaned and a clear error is raised
        without falling through to JXA cascade. (#74)
        """

        # Strategy 0: index has a path, but the file is gone on disk
        mock_mgr.return_value.has_index.return_value = True
        mock_mgr.return_value.find_email_path.return_value = Path(
            "/nonexistent/42.emlx"
        )
        mock_mgr.return_value.delete_email.return_value = 1

        acct_map = mock_acct_map.return_value
        acct_map.ensure_loaded = AsyncMock()
        acct_map.name_to_uuid.return_value = "uuid-1"

        with patch("pathlib.Path.exists", return_value=False):
            with pytest.raises(ValueError, match="deleted or moved"):
                await get_email(42, account="Work", mailbox="INBOX")

        # The stale entry was cleaned up with the resolved account UUID
        mock_mgr.return_value.delete_email.assert_called_once_with(
            42, account="uuid-1", mailbox="INBOX"
        )
        # JXA cascade was skipped — no point trying strategies that will
        # all fail on a deleted message
        mock_exec.assert_not_called()

    async def test_get_email_uses_index_for_fallback(self):
        """B1: Strategy 2 uses index lookup when strategy 1 fails."""
        call_count = 0

        async def mock_exec_side_effect(script, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("Not found in specified mailbox")
            if call_count == 2:
                # Strategy 2 succeeds
                return {
                    "id": 42,
                    "subject": "Found via index",
                    "sender": "a@b.com",
                    "content": "Body",
                    "date_received": "2024-01-01",
                    "date_sent": "2024-01-01",
                    "read": True,
                    "flagged": False,
                    "reply_to": "",
                    "message_id": "<x>",
                    "attachments": [],
                }
            return {}

        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.find_email_location.return_value = (
            "uuid-123",
            "Archive",
        )

        mock_acct_map = MagicMock()
        mock_acct_map.ensure_loaded = AsyncMock()
        mock_acct_map.uuid_to_name.return_value = "Work"

        with (
            patch(
                "apple_mail_mcp.server.execute_with_core_async",
                side_effect=mock_exec_side_effect,
            ),
            patch("apple_mail_mcp.server._get_index_manager") as mock_get_mgr,
            patch("apple_mail_mcp.server._get_account_map") as mock_get_map,
        ):
            mock_get_mgr.return_value = mock_manager
            mock_get_map.return_value = mock_acct_map

            result = await get_email(42)

            assert result["subject"] == "Found via index"
            assert call_count == 2  # Strategy 1 failed, 2 succeeded


class TestSearch:
    async def test_uses_fts_when_index_available(self, populated_db):
        """search uses FTS5 path when index exists."""
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True

        mock_result = MagicMock()
        mock_result.id = 1001
        mock_result.subject = "Invoice #12345"
        mock_result.sender = "billing@vendor.com"
        mock_result.date_received = "2024-01-14T09:00:00"
        mock_result.score = 2.5
        mock_result.content_snippet = "Your invoice..."
        mock_result.account = "test-account"
        mock_result.mailbox = "INBOX"
        mock_manager.search.return_value = [mock_result]

        mock_acct_map = MagicMock()
        mock_acct_map.ensure_loaded = AsyncMock()
        mock_acct_map.name_to_uuid.return_value = None
        mock_acct_map.uuid_to_name.side_effect = lambda x: x

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_get_map,
        ):
            mock_get.return_value = mock_manager
            mock_get_map.return_value = mock_acct_map

            result = await search("invoice")

            assert len(result) == 1
            assert result[0]["subject"] == "Invoice #12345"
            # S1: matched_in is now detected dynamically
            assert "body" in result[0]["matched_in"]
            mock_manager.search.assert_called_once()

    async def test_fts_translates_account_name_to_uuid(self):
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.search.return_value = []

        mock_acct_map = MagicMock()
        mock_acct_map.ensure_loaded = AsyncMock()
        mock_acct_map.name_to_all_uuids.return_value = ["UUID-WORK-123"]

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_get_map,
        ):
            mock_get.return_value = mock_manager
            mock_get_map.return_value = mock_acct_map

            await search("invoice", account="Work")

            # Verify manager.search received the UUID, not "Work"
            call_kwargs = mock_manager.search.call_args[1]
            assert call_kwargs["account"] == ["UUID-WORK-123"]

    async def test_fts_results_show_friendly_account_name(self):
        """FTS5 results translate UUID back to friendly name."""
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True

        mock_result = MagicMock()
        mock_result.id = 1
        mock_result.subject = "Test"
        mock_result.sender = "a@b.com"
        mock_result.date_received = "2024-01-01"
        mock_result.score = 1.0
        mock_result.content_snippet = "..."
        mock_result.account = "UUID-WORK-123"
        mock_result.mailbox = "INBOX"
        mock_manager.search.return_value = [mock_result]

        mock_acct_map = MagicMock()
        mock_acct_map.ensure_loaded = AsyncMock()
        mock_acct_map.name_to_uuid.return_value = None
        mock_acct_map.uuid_to_name.return_value = "Work"

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_get_map,
        ):
            mock_get.return_value = mock_manager
            mock_get_map.return_value = mock_acct_map

            result = await search("test")

            # Result should show "Work", not "UUID-WORK-123"
            assert result[0]["account"] == "Work"

    async def test_fts_account_filter_falls_back_to_raw_value(
        self,
    ):
        """If name isn't in AccountMap, pass it through as-is."""
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.search.return_value = []

        mock_acct_map = MagicMock()
        mock_acct_map.ensure_loaded = AsyncMock()
        mock_acct_map.name_to_all_uuids.return_value = []

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_get_map,
        ):
            mock_get.return_value = mock_manager
            mock_get_map.return_value = mock_acct_map

            await search("test", account="RAW-UUID-ABC")

            # Should pass through the raw value as fallback
            call_kwargs = mock_manager.search.call_args[1]
            assert call_kwargs["account"] == ["RAW-UUID-ABC"]

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_falls_back_to_jxa_when_no_index(self, mock_exec):
        mock_exec.return_value = [
            {
                "id": 1,
                "subject": "Test Invoice",
                "sender": "test@example.com",
                "date_received": "2024-01-15T10:00:00",
                "read": True,
                "flagged": False,
            }
        ]

        mock_manager = MagicMock()
        mock_manager.has_index.return_value = False

        with patch("apple_mail_mcp.server._get_index_manager") as mock_get:
            mock_get.return_value = mock_manager

            result = await search("invoice")

            # Should use JXA path
            mock_exec.assert_called_once()
            assert len(result) == 1

    @pytest.mark.parametrize(
        "value, expected",
        [
            pytest.param(
                "urgent", "subject", id="scope_subject_uses_fts_column"
            ),
            pytest.param(
                "john@example.com", "sender", id="scope_sender_uses_fts_column"
            ),
        ],
    )
    async def test_scope_uses_fts_column(self, value, expected):
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.search.return_value = []
        mock_acct_map = MagicMock()
        mock_acct_map.ensure_loaded = AsyncMock()
        mock_acct_map.name_to_uuid.return_value = None
        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_get_map,
        ):
            mock_get.return_value = mock_manager
            mock_get_map.return_value = mock_acct_map
            await search(value, scope=expected)
            mock_manager.search.assert_called_once()
            call_kwargs = mock_manager.search.call_args
            assert call_kwargs.kwargs.get("column") == expected

    async def test_scope_body_uses_fts(self):
        """search with scope='body' uses FTS5 path when available."""
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.search.return_value = []

        mock_acct_map = MagicMock()
        mock_acct_map.ensure_loaded = AsyncMock()
        mock_acct_map.name_to_uuid.return_value = None

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_get_map,
        ):
            mock_get.return_value = mock_manager
            mock_get_map.return_value = mock_acct_map

            await search("meeting notes", scope="body")

            mock_manager.search.assert_called_once()

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_respects_limit(self, mock_exec):
        mock_exec.return_value = []

        mock_manager = MagicMock()
        mock_manager.has_index.return_value = False

        with patch("apple_mail_mcp.server._get_index_manager") as mock_get:
            mock_get.return_value = mock_manager

            await search("test", limit=5)

            script = mock_exec.call_args[0][0]
            assert "results.slice(0, 5)" in script


class TestSearchFtsAccountFiltering:
    async def test_search_fts_none_account_means_all(self):
        """When account=None, FTS5 path should NOT resolve a default."""
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.is_stale.return_value = False
        mock_manager.search.return_value = []

        mock_acct_map = MagicMock()
        mock_acct_map.ensure_loaded = AsyncMock()
        mock_acct_map.name_to_uuid.return_value = None

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_get_map,
        ):
            mock_get.return_value = mock_manager
            mock_get_map.return_value = mock_acct_map

            await search("test", account=None)

            # account should be None → search all
            call_kwargs = mock_manager.search.call_args[1]
            assert call_kwargs["account"] is None


class TestSearchNoAutoSync:
    """Tests for #51: search no longer auto-syncs."""

    async def test_search_does_not_auto_sync(self):
        """Search does NOT trigger sync (handled by background thread)."""
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.search.return_value = []

        mock_acct_map = MagicMock()
        mock_acct_map.ensure_loaded = AsyncMock()
        mock_acct_map.name_to_uuid.return_value = None

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_get_map,
        ):
            mock_get.return_value = mock_manager
            mock_get_map.return_value = mock_acct_map

            await search("test")

            # sync_updates should NOT be called
            mock_manager.sync_updates.assert_not_called()


class TestSearchExcludeMailboxes:
    async def test_search_excludes_drafts_by_default(self):
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.is_stale.return_value = False
        mock_manager.search.return_value = []

        mock_acct_map = MagicMock()
        mock_acct_map.ensure_loaded = AsyncMock()
        mock_acct_map.name_to_uuid.return_value = None

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_get_map,
        ):
            mock_get.return_value = mock_manager
            mock_get_map.return_value = mock_acct_map

            await search("test")

            call_kwargs = mock_manager.search.call_args[1]
            assert call_kwargs["exclude_mailboxes"] == ["Drafts"]


class TestGetAttachment:
    async def test_get_attachment_returns_file_path(self, tmp_path):
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.find_email_path.return_value = Path("/fake/path/42.emlx")

        fake_bytes = b"fake pdf content"
        fake_result = (fake_bytes, "application/pdf")

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch(
                "apple_mail_mcp.server.asyncio.to_thread",
                new_callable=AsyncMock,
            ) as mock_thread,
            patch(
                "apple_mail_mcp.server.ATTACHMENT_CACHE_DIR",
                tmp_path / "attachments",
            ),
        ):
            mock_get.return_value = mock_manager
            mock_thread.return_value = fake_result

            result = await get_attachment(42, "invoice.pdf")

            assert result["filename"] == "invoice.pdf"
            assert result["mime_type"] == "application/pdf"
            assert result["size"] == len(fake_bytes)
            assert "file_path" in result
            assert "content_base64" not in result

    async def test_get_attachment_raises_for_missing(self):
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.find_email_path.return_value = Path("/fake/path/42.emlx")

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch(
                "apple_mail_mcp.server.asyncio.to_thread",
                new_callable=AsyncMock,
            ) as mock_thread,
        ):
            mock_get.return_value = mock_manager
            mock_thread.return_value = None

            with pytest.raises(ValueError, match="not found"):
                await get_attachment(42, "missing.pdf")

    async def test_cached_attachment_file_is_owner_only(self, tmp_path):
        """Cached attachment file is chmod'd to 0o600.

        Defense-in-depth: the cache directory is already 0o700, but the
        file itself should also be owner-only so it stays protected if a
        later refactor changes the parent dir's mode or if the file is
        copied/moved out of the cache.
        """

        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.find_email_path.return_value = Path("/fake/42.emlx")

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch(
                "apple_mail_mcp.server.asyncio.to_thread",
                new_callable=AsyncMock,
            ) as mock_thread,
            patch(
                "apple_mail_mcp.server.ATTACHMENT_CACHE_DIR",
                tmp_path / "attachments",
            ),
        ):
            mock_get.return_value = mock_manager
            mock_thread.return_value = (b"secret bytes", "application/pdf")

            result = await get_attachment(42, "private.pdf")
            file_path = Path(result["file_path"])
            mode = stat_mod.S_IMODE(file_path.stat().st_mode)
            assert mode == 0o600, f"Expected 0o600 permissions, got {oct(mode)}"


class TestSearchAttachments:
    async def test_search_scope_attachments(self):
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.search_attachments.return_value = [
            {
                "message_id": 1,
                "account": "UUID-123",
                "mailbox": "INBOX",
                "subject": "Invoice attached",
                "sender": "billing@co.com",
                "date_received": "2024-01-15",
                "filename": "invoice.pdf",
            }
        ]

        mock_acct_map = MagicMock()
        mock_acct_map.ensure_loaded = AsyncMock()
        mock_acct_map.uuid_to_name.return_value = "Work"

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_get_map,
        ):
            mock_get.return_value = mock_manager
            mock_get_map.return_value = mock_acct_map

            results = await search("invoice", scope="attachments")

            assert len(results) == 1
            assert results[0]["matched_in"] == "attachment: invoice.pdf"
            assert results[0]["account"] == "Work"


class TestGetEmailEnrichesAttachments:
    """Tests for #36: attachment enrichment from index."""

    async def test_enriches_attachments_from_index(self):
        """get_email replaces JXA attachments with richer index data."""
        jxa_result = {
            "id": 42,
            "subject": "Test",
            "sender": "a@b.com",
            "content": "Body",
            "date_received": "2024-01-01",
            "date_sent": "2024-01-01",
            "read": True,
            "flagged": False,
            "reply_to": "",
            "message_id": "<x>",
            "attachments": [
                {
                    "filename": "doc.pdf",
                    "mime_type": "application/pdf",
                    "size": 100,
                }
            ],
        }

        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True

        with (
            patch(
                "apple_mail_mcp.server.execute_with_core_async",
                new_callable=AsyncMock,
                return_value=jxa_result,
            ),
            patch("apple_mail_mcp.server._get_index_manager") as mock_get_mgr,
            patch("apple_mail_mcp.server._get_account_map") as mock_map,
        ):
            mock_get_mgr.return_value = mock_manager
            mock_manager.find_email_path.return_value = None
            mock_map.return_value.ensure_loaded = AsyncMock()
            mock_map.return_value.name_to_uuid.return_value = "UUID-WORK"

            result = await get_email(42, account="Work")

            # JXA reads are not enriched: nothing ties a Mail.app
            # result to an index row (per-mailbox IDs, mailbox
            # aliases), so the index's list could be another message's.
            # Enrichment applies only to the exact-path disk read.
            assert result["attachments"] == jxa_result["attachments"]


class TestStrategy3Timeout:
    """Tests for #40: Strategy 3 timeout guard."""

    async def test_get_email_strategy3_has_timeout(self):
        """Strategy 3 passes timeout=15 to execute_with_core_async."""
        call_count = 0

        async def mock_exec(script, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # Strategy 1 fails
                raise Exception("Not found in mailbox")
            # Strategy 3 (Strategy 2 skipped: has_index=False)
            assert kwargs.get("timeout") == 15
            return {
                "id": 42,
                "subject": "Found",
                "sender": "a@b.com",
                "content": "Body",
                "date_received": "2024-01-01",
                "date_sent": "2024-01-01",
                "read": True,
                "flagged": False,
                "reply_to": "",
                "message_id": "<x>",
                "attachments": [],
            }

        mock_manager = MagicMock()
        mock_manager.has_index.return_value = False

        with (
            patch(
                "apple_mail_mcp.server.execute_with_core_async",
                side_effect=mock_exec,
            ),
            patch("apple_mail_mcp.server._get_index_manager") as mock_get_mgr,
        ):
            mock_get_mgr.return_value = mock_manager

            result = await get_email(42)
            assert result["subject"] == "Found"
            assert call_count == 2  # Strategy 1 + Strategy 3


class TestIndexStatusResource:
    """Tests for the index://status MCP resource (#12)."""

    @patch("apple_mail_mcp.server._get_index_manager")
    async def test_no_index(self, mock_mgr):
        """Returns has_index=False when the index hasn't been built."""

        mock_mgr.return_value.has_index.return_value = False

        result = await index_status()
        data = json.loads(result)

        assert data["has_index"] is False
        assert "apple-mail-mcp index" in data["message"]

    @patch("apple_mail_mcp.server._get_index_manager")
    async def test_with_index(self, mock_mgr):
        """Returns the stats payload with all expected fields."""

        mock_mgr.return_value.has_index.return_value = True
        mock_mgr.return_value.get_stats.return_value = IndexStats(
            email_count=12345,
            mailbox_count=8,
            last_sync=datetime(2026, 5, 1, 12, 0, 0),
            db_size_mb=42.5678,
            staleness_hours=2.4567,
            capped_mailboxes=1,
            attachment_count=42,
            disk_email_count=12400,
        )

        result = await index_status()
        data = json.loads(result)

        assert data["has_index"] is True
        assert data["email_count"] == 12345
        assert data["mailbox_count"] == 8
        assert data["attachment_count"] == 42
        assert data["disk_email_count"] == 12400
        assert data["db_size_mb"] == 42.57  # rounded
        assert data["capped_mailboxes"] == 1
        assert data["last_sync"] == "2026-05-01T12:00:00"
        assert data["staleness_hours"] == 2.46  # rounded

    @patch("apple_mail_mcp.server._get_index_manager")
    async def test_handles_none_optional_fields(self, mock_mgr):
        """last_sync and staleness_hours can be None on a fresh DB."""

        mock_mgr.return_value.has_index.return_value = True
        mock_mgr.return_value.get_stats.return_value = IndexStats(
            email_count=0,
            mailbox_count=0,
            last_sync=None,
            db_size_mb=0.0,
            staleness_hours=None,
            disk_email_count=None,
        )

        result = await index_status()
        data = json.loads(result)

        assert data["last_sync"] is None
        assert data["staleness_hours"] is None
        assert data["disk_email_count"] is None


class TestEnsureWritable:
    """Direct tests for the read-only guard helper (#80)."""

    def setup_method(self):
        set_read_only_mode(False)

    def teardown_method(self):
        set_read_only_mode(False)

    def test_no_raise_when_writable(self):
        _ensure_writable()  # should not raise

    def test_raises_when_programmatic_read_only(self):
        set_read_only_mode(True)
        with pytest.raises(PermissionError, match="read-only"):
            _ensure_writable()

    def test_raises_when_env_read_only(self, monkeypatch):
        monkeypatch.setenv("APPLE_MAIL_READ_ONLY", "true")
        with pytest.raises(PermissionError, match="read-only"):
            _ensure_writable()


class TestWriteImplyingToolsHaveGuard:
    """Regression: every write-implying @mcp.tool must call _ensure_writable.

    Fires when a future write tool (e.g. `mark_as_read`, `move_email`,
    `send_email`) is added to server.py without the guard. Scope is the
    issue #80 foot-gun: forgetting the call, not implementing it
    incorrectly.
    """

    WRITE_PREFIXES = (
        "mark_",
        "move_",
        "send_",
        "reply_",
        "forward_",
        "delete_",
        "create_",
        "update_",
        "set_",
        "archive_",
        "trash_",
        "flag_",
        "unflag_",
    )

    def test_all_write_implying_tools_call_ensure_writable(self):
        server_path = Path(server_module.__file__)
        tree = ast.parse(server_path.read_text())

        violations = []
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not self._has_mcp_tool_decorator(node):
                continue
            if not node.name.startswith(self.WRITE_PREFIXES):
                continue
            if not self._calls_ensure_writable(node):
                violations.append(node.name)

        assert not violations, (
            f"@mcp.tool functions with write-implying names must call "
            f"_ensure_writable() at entry. Missing guard in: {violations}."
        )

    @staticmethod
    def _has_mcp_tool_decorator(node) -> bool:
        for dec in node.decorator_list:
            # @mcp.tool
            if isinstance(dec, ast.Attribute) and dec.attr == "tool":
                if isinstance(dec.value, ast.Name) and dec.value.id == "mcp":
                    return True
            # @mcp.tool(...)
            if isinstance(dec, ast.Call):
                func = dec.func
                if isinstance(func, ast.Attribute) and func.attr == "tool":
                    if (
                        isinstance(func.value, ast.Name)
                        and func.value.id == "mcp"
                    ):
                        return True
        return False

    @staticmethod
    def _calls_ensure_writable(node) -> bool:
        for child in ast.walk(node):
            if isinstance(child, ast.Call):
                func = child.func
                if isinstance(func, ast.Name) and func.id == "_ensure_writable":
                    return True
        return False


class TestToolAnnotations:
    """Every tool declares MCP annotations so clients and gateways can
    classify it without guessing from its name.

    readOnlyHint must agree with the #80 guard: a tool is read-only
    exactly when it does not call _ensure_writable().
    """

    HINTS = (
        "readOnlyHint",
        "destructiveHint",
        "idempotentHint",
        "openWorldHint",
    )

    @staticmethod
    def _tool_writes() -> dict[str, bool]:
        """Map each @mcp.tool function to whether it is a write tool."""

        guard = TestWriteImplyingToolsHaveGuard
        return {
            node.name: guard._calls_ensure_writable(node)
            for module in (server_module, triage_module)
            for node in ast.walk(ast.parse(Path(module.__file__).read_text()))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and guard._has_mcp_tool_decorator(node)
        }

    @staticmethod
    def _server():
        """The FastMCP instance to hand to Client().

        Client() picks its transport with isinstance(..., FastMCP), so
        #117's lazy wrapper needs its .server; before #117, mcp is it.
        """

        return getattr(mcp, "server", mcp)

    async def test_every_tool_declares_annotations(self):
        writes = self._tool_writes()
        async with Client(self._server()) as client:
            tools = await client.list_tools()

        assert {t.name for t in tools} == set(writes)
        for tool in tools:
            hints = tool.annotations
            assert hints is not None, f"{tool.name} has no annotations"
            for hint in self.HINTS:
                assert getattr(hints, hint) is not None, (tool.name, hint)
            assert hints.readOnlyHint is not writes[tool.name], tool.name

    async def test_read_only_tools_are_safe_to_retry(self):
        writes = self._tool_writes()
        async with Client(self._server()) as client:
            tools = await client.list_tools()

        read_only = [t for t in tools if not writes[t.name]]
        assert read_only
        for tool in read_only:
            hints = tool.annotations
            assert hints is not None, tool.name
            assert (
                hints.readOnlyHint,
                hints.destructiveHint,
                hints.idempotentHint,
            ) == (True, False, True), tool.name


class TestInputValidation:
    """MCP boundary validation: pagination clamps + date checks (#96)."""

    def test_pagination_clamps_negative_limit(self):
        assert _validate_pagination(-1) == (1, 0)

    def test_pagination_clamps_oversized_limit(self):
        limit, _ = _validate_pagination(10_000)
        assert limit == MAX_RESULT_LIMIT

    def test_pagination_clamps_negative_offset(self):
        assert _validate_pagination(20, -5) == (20, 0)

    def test_pagination_passes_sane_values(self):
        assert _validate_pagination(20, 40) == (20, 40)

    def test_date_accepts_valid(self):
        assert _validate_date("2026-01-31", "before") == "2026-01-31"

    def test_date_accepts_none(self):
        assert _validate_date(None, "after") is None

    @pytest.mark.parametrize(
        "bad", ["2026-6-1", "2026-13-01", "yesterday", "01/31/2026", ""]
    )
    def test_date_rejects_malformed(self, bad):
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            _validate_date(bad, "before")

    def test_date_error_names_the_param(self):
        with pytest.raises(ValueError, match="after"):
            _validate_date("nope", "after")

    async def test_search_rejects_malformed_date(self):
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            await search("budget", before="2026-99-99")

    def test_clamped_env_int_bounds(self, monkeypatch):
        monkeypatch.setenv("X_TEST_CLAMP", "999999")
        assert _clamped_env_int("X_TEST_CLAMP", 15, 1, 300) == 300
        monkeypatch.setenv("X_TEST_CLAMP", "-3")
        assert _clamped_env_int("X_TEST_CLAMP", 15, 1, 300) == 1
        monkeypatch.delenv("X_TEST_CLAMP")
        assert _clamped_env_int("X_TEST_CLAMP", 15, 1, 300) == 15


class TestAttachmentSaveToFile:
    async def test_get_attachment_saves_to_file(self, tmp_path: Path):
        """Attachment bytes are written to disk, path returned."""
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.find_email_path.return_value = Path("/fake/path/42.emlx")

        fake_bytes = b"fake pdf content here"
        fake_result = (fake_bytes, "application/pdf")

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch(
                "apple_mail_mcp.server.asyncio.to_thread",
                new_callable=AsyncMock,
            ) as mock_thread,
            patch(
                "apple_mail_mcp.server.ATTACHMENT_CACHE_DIR",
                tmp_path / "attachments",
            ),
        ):
            mock_get.return_value = mock_manager
            mock_thread.return_value = fake_result

            result = await get_attachment(42, "invoice.pdf")

            assert result["filename"] == "invoice.pdf"
            assert result["mime_type"] == "application/pdf"
            assert result["size"] == len(fake_bytes)
            assert "file_path" in result
            assert "content_base64" not in result

            # Verify file was actually written
            saved = Path(result["file_path"])
            assert saved.exists()
            assert saved.read_bytes() == fake_bytes

    async def test_get_attachment_safe_filename(self, tmp_path: Path):
        """Path traversal in filename is stripped."""
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.find_email_path.return_value = Path("/fake/path/42.emlx")

        fake_result = (b"data", "text/plain")

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch(
                "apple_mail_mcp.server.asyncio.to_thread",
                new_callable=AsyncMock,
            ) as mock_thread,
            patch(
                "apple_mail_mcp.server.ATTACHMENT_CACHE_DIR",
                tmp_path / "attachments",
            ),
        ):
            mock_get.return_value = mock_manager
            mock_thread.return_value = fake_result

            result = await get_attachment(42, "../../evil.txt")

            # Should strip to just "evil.txt"
            assert result["filename"] == "evil.txt"
            assert Path(result["file_path"]).name == "evil.txt"


class TestCleanupOldAttachments:
    def test_cleanup_removes_old_dirs(self, tmp_path: Path):
        cache_dir = tmp_path / "attachments"
        cache_dir.mkdir()

        # Create an old subdirectory
        old_dir = cache_dir / "old_extraction"
        old_dir.mkdir()
        (old_dir / "file.pdf").write_bytes(b"old data")
        # Set mtime to 48 hours ago
        old_time = time.time() - (48 * 3600)
        os.utime(old_dir, (old_time, old_time))

        with patch("apple_mail_mcp.server.ATTACHMENT_CACHE_DIR", cache_dir):
            _cleanup_old_attachments(max_age_hours=24)

        assert not old_dir.exists()

    def test_cleanup_preserves_recent_dirs(self, tmp_path: Path):
        cache_dir = tmp_path / "attachments"
        cache_dir.mkdir()

        # Create a recent subdirectory
        recent_dir = cache_dir / "recent_extraction"
        recent_dir.mkdir()
        (recent_dir / "file.pdf").write_bytes(b"recent data")

        with patch("apple_mail_mcp.server.ATTACHMENT_CACHE_DIR", cache_dir):
            _cleanup_old_attachments(max_age_hours=24)

        assert recent_dir.exists()

    def test_cleanup_handles_missing_dir(self):
        """No error when cache dir doesn't exist."""
        with patch(
            "apple_mail_mcp.server.ATTACHMENT_CACHE_DIR",
            Path("/nonexistent/path"),
        ):
            _cleanup_old_attachments()  # Should not raise


class TestSearchEmptyResultHint:
    async def test_fts_empty_returns_hint(self):
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.search.return_value = []

        mock_acct_map = MagicMock()
        mock_acct_map.ensure_loaded = AsyncMock()

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_get_acct,
        ):
            mock_get.return_value = mock_manager
            mock_get_acct.return_value = mock_acct_map

            result = await search("xyznonexistent123")

            assert isinstance(result, dict)
            assert result["result"] == []
            assert "hint" in result
            assert "fewer keywords" in result["hint"]

    async def test_fts_with_results_returns_list(self):
        """FTS5 path returns plain list when results found."""

        mock_result = SearchResult(
            id=1,
            account="acc-uuid",
            mailbox="INBOX",
            subject="Test",
            sender="a@b.com",
            content_snippet="snippet",
            date_received="2024-01-01",
            score=1.0,
        )
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.search.return_value = [mock_result]

        mock_acct_map = MagicMock()
        mock_acct_map.ensure_loaded = AsyncMock()
        mock_acct_map.uuid_to_name.return_value = "Work"

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_get_acct,
        ):
            mock_get.return_value = mock_manager
            mock_get_acct.return_value = mock_acct_map

            result = await search("test")

            assert isinstance(result, list)
            assert len(result) == 1
            assert result[0]["id"] == 1


class TestGetAttachmentLinksMode:
    async def test_returns_links_when_no_filename(self, tmp_path: Path):
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.find_email_path.return_value = Path("/fake/42.emlx")

        fake_links = [
            LinkInfo(url="https://example.com", text="Example"),
            LinkInfo(url="https://other.com", text="Other"),
        ]

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch(
                "apple_mail_mcp.server.asyncio.to_thread",
                new_callable=AsyncMock,
            ) as mock_thread,
        ):
            mock_get.return_value = mock_manager
            mock_thread.return_value = fake_links

            result = await get_attachment(42)

            assert "links" in result
            assert len(result["links"]) == 2
            assert result["links"][0]["url"] == "https://example.com"
            assert result["links"][0]["text"] == "Example"
            assert "file_path" not in result


class TestGetEmailLinksOutputSchema:
    """get_email_links advertises only what it returns.

    Annotating it with the attachment TypedDict made fastmcp publish
    filename/mime_type/size/file_path in its output schema.
    """

    async def test_schema_is_links_only(self):
        tool = await mcp.get_tool("get_email_links")
        schema = tool.output_schema

        assert schema is not None
        assert set(schema["properties"]) == {"links", "truncated"}
        assert sorted(schema["required"]) == ["links", "truncated"]

    async def test_deprecated_get_attachment_schema_unchanged(self):
        """The deprecated tool still covers both of its result shapes."""

        tool = await mcp.get_tool("get_attachment")
        schema = tool.output_schema

        assert schema is not None
        assert set(schema["properties"]) == {
            "filename",
            "mime_type",
            "size",
            "file_path",
            "links",
        }


class TestSearchIndexHonesty:
    """An index that cannot answer must say so (#110).

    A genuine zero-match and an index that was never built both
    returned ``{"result": [], "hint": "try other keywords"}``, so a
    calling model rephrased its query instead of diagnosing, and the
    user read "no results" as "no such email".
    """

    @staticmethod
    def _manager(*, has_index: bool, is_empty: bool = False) -> MagicMock:
        manager = MagicMock()
        manager.has_index.return_value = has_index
        manager.is_empty.return_value = is_empty
        manager.db_path = Path("/fake/home/.apple-mail-mcp/index.db")
        return manager

    @staticmethod
    def _account_map() -> MagicMock:
        acct_map = MagicMock()
        acct_map.ensure_loaded = AsyncMock()
        acct_map.name_to_uuid.return_value = None
        acct_map.names_to_uuids.return_value = set()
        return acct_map

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_empty_jxa_fallback_names_the_missing_index(self, mock_exec):
        """No index + no match says bodies were never searched."""
        mock_exec.return_value = []

        with patch("apple_mail_mcp.server._get_index_manager") as mock_get:
            mock_get.return_value = self._manager(has_index=False)

            result = await search("renewal")

        assert result["result"] == []
        hint = result["hint"]
        assert "index.db" in hint
        assert "apple-mail-mcp index" in hint
        assert "Full Disk Access" in hint
        # The keyword hint would send the caller round a loop that
        # cannot reach message bodies.
        assert "fewer keywords" not in hint

    @patch("apple_mail_mcp.server.execute_with_core_async")
    async def test_jxa_fallback_with_results_still_returns_a_list(
        self, mock_exec
    ):
        """The documented no-index fallback keeps working."""
        mock_exec.return_value = [
            {
                "id": 7,
                "subject": "Contract renewal",
                "sender": "a@b.com",
                "date_received": "2026-01-05T09:00:00",
            }
        ]

        with patch("apple_mail_mcp.server._get_index_manager") as mock_get:
            mock_get.return_value = self._manager(has_index=False)

            result = await search("renewal")

        assert isinstance(result, list)
        assert result[0]["id"] == 7

    async def test_body_scope_without_index_raises(self):
        """Body search has no live fallback — it must not pretend."""
        with patch("apple_mail_mcp.server._get_index_manager") as mock_get:
            mock_get.return_value = self._manager(has_index=False)

            with pytest.raises(ValueError, match="Body search") as excinfo:
                await search("quarterly", scope="body")

        message = str(excinfo.value)
        assert "index.db" in message
        assert "apple-mail-mcp index" in message
        assert "Full Disk Access" in message

    async def test_attachments_scope_without_index_raises(self):
        with patch("apple_mail_mcp.server._get_index_manager") as mock_get:
            mock_get.return_value = self._manager(has_index=False)

            with pytest.raises(ValueError, match="Attachment") as excinfo:
                await search("invoice.pdf", scope="attachments")

        assert "apple-mail-mcp index" in str(excinfo.value)

    async def test_empty_index_is_not_reported_as_no_match(self):
        """An index holding 0 emails is a build failure, not a miss."""
        manager = self._manager(has_index=True, is_empty=True)
        manager.search.return_value = []

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_map,
        ):
            mock_get.return_value = manager
            mock_map.return_value = self._account_map()

            result = await search("renewal")

        assert result["result"] == []
        assert "0 emails" in result["hint"]
        assert "apple-mail-mcp index" in result["hint"]
        assert "fewer keywords" not in result["hint"]

    async def test_genuine_zero_match_keeps_the_keyword_hint(self):
        """#99's hint is untouched on the path it was written for."""
        manager = self._manager(has_index=True, is_empty=False)
        manager.search.return_value = []

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_map,
        ):
            mock_get.return_value = manager
            mock_map.return_value = self._account_map()

            result = await search("xyznonexistent123")

        assert result["result"] == []
        assert "fewer keywords" in result["hint"]
        assert "apple-mail-mcp index" not in result["hint"]

    async def test_unreadable_index_reports_the_access_problem(self):
        """sqlite reports a denied open as a generic error."""

        manager = self._manager(has_index=True)
        manager.search.side_effect = sqlite3.OperationalError(
            "unable to open database file"
        )

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_map,
        ):
            mock_get.return_value = manager
            mock_map.return_value = self._account_map()

            with pytest.raises(RuntimeError) as excinfo:
                await search("renewal")

        message = str(excinfo.value)
        assert "index.db" in message
        assert "readable" in message

    async def test_other_index_errors_keep_the_rebuild_advice(self):
        """Unrelated failures are not recast as permission problems."""

        manager = self._manager(has_index=True)
        manager.search.side_effect = sqlite3.DatabaseError(
            "database disk image is malformed"
        )

        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch("apple_mail_mcp.server._get_account_map") as mock_map,
        ):
            mock_get.return_value = manager
            mock_map.return_value = self._account_map()

            with pytest.raises(RuntimeError, match="rebuild") as excinfo:
                await search("renewal")

        assert "malformed" in str(excinfo.value)


class TestDiskPermissionErrors:
    """A denied .emlx read must name the FDA cause, not lie (#109).

    Without the PermissionError wrap, get_email_attachment reported
    an existing attachment as "not found" and get_email_links
    reported "no links" — while the metadata paths (which need no
    Full Disk Access) list both correctly.
    """

    def _manager(self):
        mock_manager = MagicMock()
        mock_manager.has_index.return_value = True
        mock_manager.find_email_path.return_value = Path("/fake/42.emlx")
        return mock_manager

    async def test_attachment_permission_error_names_fda(self):
        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch(
                "apple_mail_mcp.server.asyncio.to_thread",
                new_callable=AsyncMock,
            ) as mock_thread,
        ):
            mock_get.return_value = self._manager()
            # First to_thread call is the best-effort cache cleanup
            # (its error is swallowed); second is the actual read.
            mock_thread.side_effect = PermissionError(
                "[Errno 1] Operation not permitted: '/fake/42.emlx'"
            )

            with pytest.raises(RuntimeError, match="Full Disk Access"):
                await get_email_attachment(42, "invoice.pdf")

    async def test_attachment_permission_error_is_not_not_found(self):
        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch(
                "apple_mail_mcp.server.asyncio.to_thread",
                new_callable=AsyncMock,
            ) as mock_thread,
        ):
            mock_get.return_value = self._manager()
            mock_thread.side_effect = PermissionError("denied")

            with pytest.raises(RuntimeError) as excinfo:
                await get_email_attachment(42, "invoice.pdf")
            assert "not found" not in str(excinfo.value)

    async def test_links_permission_error_names_fda(self):
        with (
            patch("apple_mail_mcp.server._get_index_manager") as mock_get,
            patch(
                "apple_mail_mcp.server.asyncio.to_thread",
                new_callable=AsyncMock,
            ) as mock_thread,
        ):
            mock_get.return_value = self._manager()
            mock_thread.side_effect = PermissionError("denied")

            with pytest.raises(RuntimeError, match="Full Disk Access"):
                await get_email_links(42)
