"""Tests for account-level exclusion (APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS).

Covers the global-boundary behavior: configured accounts are skipped at
index time, filtered from search, and invisible to the live tools
(list_accounts / list_mailboxes / get_emails / get_email / search).

Server-tool gates short-circuit before any JXA, so they are tested by
asserting the JXA executors are never called for a hidden account.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import apple_mail_mcp.index.accounts as accounts_mod
from apple_mail_mcp import config, server
from apple_mail_mcp.config import (
    CONFIG_SCHEMA_VERSION,
    _invalidate_config_cache,
    get_index_exclude_accounts,
)
from apple_mail_mcp.index import IndexManager
from apple_mail_mcp.index.accounts import (
    AccountMap,
    ExclusionUnresolvedError,
    resolve_excluded_account_uuids,
)
from apple_mail_mcp.index.schema import SCHEMA_SQL, create_connection
from apple_mail_mcp.index.search import search_fts
from apple_mail_mcp.server import (
    get_attachment,
    get_email,
    get_email_attachment,
    get_email_links,
    get_emails,
    list_accounts,
    list_mailboxes,
)
from tests.helpers import disk_inventory, scan_paths


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """Isolate each test from the AccountMap singleton, the config
    cache, AND the developer machine's real env/config.toml (a real
    `defaults.account` would defeat the all-hidden guard tests)."""
    AccountMap._instance = None
    monkeypatch.setattr(config, "CONFIG_FILE_PATH", tmp_path / "no.toml")
    monkeypatch.delenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", raising=False)
    monkeypatch.delenv("APPLE_MAIL_DEFAULT_ACCOUNT", raising=False)
    _invalidate_config_cache()
    yield
    AccountMap._instance = None
    _invalidate_config_cache()


# ─── config resolution ───────────────────────────────────────


class TestConfigResolution:
    def test_default_is_empty(self):
        assert get_index_exclude_accounts() == set()

    def test_env_csv(self, monkeypatch):
        monkeypatch.setenv(
            "APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "Work PHI, Spouse ,"
        )
        assert get_index_exclude_accounts() == {"Work PHI", "Spouse"}

    def test_env_empty_string_is_explicit_none(self, monkeypatch):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "")
        assert get_index_exclude_accounts() == set()

    def test_toml_list(self, tmp_path, monkeypatch):
        path = tmp_path / "config.toml"
        path.write_text(
            f"config_version = {CONFIG_SCHEMA_VERSION}\n"
            '[index]\nexclude_accounts = ["Clinic"]\n'
        )
        monkeypatch.setattr(config, "CONFIG_FILE_PATH", path)
        _invalidate_config_cache()
        assert get_index_exclude_accounts() == {"Clinic"}


# ─── name → UUID resolution ──────────────────────────────────


class TestNameResolution:
    def test_names_to_uuids_resolves_known(self):
        m = AccountMap.get_instance()
        m.load_from_jxa(
            [{"name": "Work", "id": "UUID-W"}, {"name": "PHI", "id": "UUID-P"}]
        )
        assert m.names_to_uuids({"PHI"}) == {"UUID-P"}

    def test_names_to_uuids_warns_on_unknown(self, caplog):
        m = AccountMap.get_instance()
        m.load_from_jxa([{"name": "Work", "id": "UUID-W"}])
        with caplog.at_level("WARNING"):
            assert m.names_to_uuids({"Typo"}) == set()
        assert "Typo" in caplog.text
        assert "case-sensitive" in caplog.text

    def test_names_to_uuids_is_case_sensitive(self):
        m = AccountMap.get_instance()
        m.load_from_jxa([{"name": "Work", "id": "UUID-W"}])
        assert m.names_to_uuids({"work"}) == set()  # wrong case → no match

    def test_resolver_empty_skips_jxa(self):
        # No names → no JXA call, returns empty.
        with patch("apple_mail_mcp.executor.execute_with_core") as mock_jxa:
            assert resolve_excluded_account_uuids(set()) == set()
            mock_jxa.assert_not_called()

    def test_resolver_fetches_and_resolves(self):
        with patch(
            "apple_mail_mcp.executor.execute_with_core",
            return_value=[{"name": "PHI", "id": "UUID-P"}],
        ):
            assert resolve_excluded_account_uuids({"PHI"}) == {"UUID-P"}

    def test_resolver_fails_closed_on_jxa_failure(self):
        """No verified map + JXA down: refuse, don't index hidden mail."""

        with (
            patch(
                "apple_mail_mcp.executor.execute_with_core",
                side_effect=RuntimeError("osascript blew up"),
            ),
            pytest.raises(ExclusionUnresolvedError),
        ):
            resolve_excluded_account_uuids({"PHI"})

    def test_resolver_reuses_verified_map_when_refresh_fails(
        self, caplog, monkeypatch
    ):
        """A stale but verified map still hides the account."""

        m = AccountMap.get_instance()
        m.load_from_jxa([{"name": "PHI", "id": "UUID-P"}])
        monkeypatch.setattr(accounts_mod, "_CACHE_TTL", -1)  # force stale
        with (
            patch(
                "apple_mail_mcp.executor.execute_with_core",
                side_effect=RuntimeError("osascript blew up"),
            ),
            caplog.at_level("WARNING"),
        ):
            assert resolve_excluded_account_uuids({"PHI"}) == {"UUID-P"}
        assert "verified earlier" in caplog.text

    def test_duplicate_display_names_are_all_excluded(self):
        m = AccountMap.get_instance()
        m.load_from_jxa(
            [
                {"name": "Hidden", "id": "H1"},
                {"name": "Hidden", "id": "H2"},
                {"name": "Visible", "id": "V1"},
            ]
        )
        assert m.names_to_uuids({"Hidden"}) == {"H1", "H2"}
        assert len(m.get_cached_accounts()) == 3

    def test_resolver_uses_fresh_cache_without_jxa(self):
        # A warm AccountMap (5-min TTL) must satisfy the resolver
        # without a second osascript fetch — e.g. sync_updates then
        # start_watcher back-to-back at serve startup.
        m = AccountMap.get_instance()
        m.load_from_jxa([{"name": "PHI", "id": "UUID-P"}])
        with patch("apple_mail_mcp.executor.execute_with_core") as mock_jxa:
            assert resolve_excluded_account_uuids({"PHI"}) == {"UUID-P"}
            mock_jxa.assert_not_called()

    def test_resolver_reads_config_when_no_names_given(self, monkeypatch):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")
        m = AccountMap.get_instance()
        m.load_from_jxa([{"name": "PHI", "id": "UUID-P"}])
        assert resolve_excluded_account_uuids() == {"UUID-P"}


# ─── index-time disk walk ────────────────────────────────────


class TestDiskWalkExclusion:
    def _make_tree(self, root: Path) -> None:
        for uuid, mbox in [("UUID-A", "INBOX"), ("UUID-B", "INBOX")]:
            d = root / uuid / f"{mbox}.mbox" / "Data" / "Messages"
            d.mkdir(parents=True)
            (d / "1.emlx").write_text("x")

    def test_excludes_account_by_uuid(self, tmp_path):
        self._make_tree(tmp_path)
        files = list(
            scan_paths(
                tmp_path,
                exclude_mailboxes=set(),
                exclude_account_uuids={"UUID-A"},
            )
        )
        assert files  # UUID-B remains
        assert all("UUID-A" not in str(p) for p in files)
        assert all("UUID-B" in str(p) for p in files)

    def test_disk_inventory_excludes_account(self, tmp_path):
        # get_disk_inventory feeds the disk_email_count stat; excluded
        # accounts must not inflate it into a fake index-coverage gap.

        self._make_tree(tmp_path)
        inventory = disk_inventory(tmp_path, exclude_account_uuids={"UUID-A"})
        assert inventory
        assert all(acct != "UUID-A" for acct, _, _ in inventory)


# ─── search SQL filter ───────────────────────────────────────


class TestSearchFilter:
    def test_search_fts_excludes_account(self, tmp_path):
        conn = create_connection(":memory:")
        conn.executescript(SCHEMA_SQL)
        rows = [
            (1, "UUID-A", "INBOX", "budget meeting", "a@x.com", "the budget"),
            (2, "UUID-P", "INBOX", "budget secret", "b@x.com", "phi budget"),
        ]
        conn.executemany(
            "INSERT INTO emails (message_id, account, mailbox, subject, "
            "sender, content, date_received, emlx_path) "
            "VALUES (?, ?, ?, ?, ?, ?, '2026-01-01', '/x')",
            rows,
        )
        conn.commit()

        all_hits = {r.id for r in search_fts(conn, "budget", limit=10)}
        assert all_hits == {1, 2}
        filtered = {
            r.id
            for r in search_fts(
                conn, "budget", limit=10, exclude_accounts=["UUID-P"]
            )
        }
        assert filtered == {1}  # the hidden account is gone
        conn.close()


# ─── server live-path gates ──────────────────────────────────


class TestServerGates:
    @patch(
        "apple_mail_mcp.server.execute_with_core_async", new_callable=AsyncMock
    )
    async def test_list_mailboxes_hidden_returns_empty_no_jxa(
        self, mock_jxa, monkeypatch
    ):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")

        assert await list_mailboxes("PHI") == []
        mock_jxa.assert_not_called()  # never reached JXA

    @patch(
        "apple_mail_mcp.server.execute_with_core_async", new_callable=AsyncMock
    )
    async def test_list_accounts_hides_excluded(self, mock_jxa, monkeypatch):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")
        mock_jxa.return_value = [
            {"name": "Work", "id": "UUID-W"},
            {"name": "PHI", "id": "UUID-P"},
        ]

        names = {a["name"] for a in await list_accounts()}
        assert names == {"Work"}

    @patch(
        "apple_mail_mcp.server.execute_with_core_async", new_callable=AsyncMock
    )
    async def test_get_emails_hidden_returns_empty_no_jxa(
        self, mock_jxa, monkeypatch
    ):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")

        assert await get_emails(account="PHI") == []
        mock_jxa.assert_not_called()

    async def test_get_email_hidden_raises_not_found(self, monkeypatch):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")

        with pytest.raises(ValueError, match="not found"):
            await get_email(message_id=123, account="PHI")

    @patch(
        "apple_mail_mcp.server.execute_with_core_async", new_callable=AsyncMock
    )
    async def test_search_hidden_shape_matches_nonexistent(
        self, mock_jxa, monkeypatch
    ):
        """An excluded account's response is byte-identical to a
        nonexistent one's. Any distinct shape — the old bare `[]`
        against everyone else's hint dict — is an oracle revealing
        which account names are excluded (#90)."""
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")
        AccountMap.get_instance().load_from_jxa(
            [
                {"name": "PHI", "id": "UUID-P"},
                {"name": "Personal", "id": "UUID-V"},
            ]
        )

        class _NoIndex:
            db_path = Path("/nonexistent/index.db")

            def has_index(self):
                return False

        monkeypatch.setattr(server, "_get_index_manager", lambda: _NoIndex())
        mock_jxa.return_value = []

        ghost = await server.search("anything", account="NoSuchAccount")
        ghost_jxa_calls = mock_jxa.call_count
        hidden = await server.search("anything", account="PHI")

        assert ghost_jxa_calls >= 1, "nonexistent account reaches JXA"
        assert hidden == ghost
        assert mock_jxa.call_count == ghost_jxa_calls, (
            "hidden account must not reach JXA"
        )

    async def test_search_hidden_raise_paths_match_nonexistent(
        self, monkeypatch
    ):
        """Index-required paths raise identically for excluded and
        nonexistent accounts — raise-vs-return is the same oracle
        through a different channel (#90)."""
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")

        class _NoIndex:
            db_path = Path("/nonexistent/index.db")

            def has_index(self):
                return False

        monkeypatch.setattr(server, "_get_index_manager", lambda: _NoIndex())

        for kwargs in (
            {"scope": "body"},
            {"scope": "attachments"},
            {"after": "2026-01-01"},
        ):
            with pytest.raises(ValueError) as hidden_exc:
                await server.search("x", account="PHI", **kwargs)
            with pytest.raises(ValueError) as ghost_exc:
                await server.search("x", account="NoSuchAccount", **kwargs)
            assert str(hidden_exc.value) == str(ghost_exc.value), kwargs

    async def test_search_hidden_indexed_gets_standard_hint(self, monkeypatch):
        """With a healthy index, a hidden account gets the ordinary
        zero-match hint — the shape shared by every account that
        matches nothing."""
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")

        class _Indexed:
            db_path = Path("/nonexistent/index.db")

            def has_index(self):
                return True

            def is_empty(self):
                return False

        monkeypatch.setattr(server, "_get_index_manager", lambda: _Indexed())

        result = await server.search("anything", account="PHI")
        assert result["result"] == []
        assert "keywords" in result["hint"]

    # The accessory extractors (links/attachments) must be gated too —
    # they once leaked. The explicit-account
    # gate in _resolve_emlx_path fires before any index/JXA access.
    async def test_get_email_links_hidden_raises(self, monkeypatch):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")

        with pytest.raises(ValueError, match="not found"):
            await get_email_links(message_id=123, account="PHI")

    async def test_get_email_attachment_hidden_raises(self, monkeypatch):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")

        with pytest.raises(ValueError, match="not found"):
            await get_email_attachment(
                message_id=123, filename="x.pdf", account="PHI"
            )

    async def test_deprecated_get_attachment_hidden_raises(self, monkeypatch):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")

        with pytest.raises(ValueError, match="not found"):
            await get_attachment(
                message_id=123, filename="x.pdf", account="PHI"
            )

    # When EVERY account is excluded, the None fall-through must not
    # reach JXA (Mail.accounts()[0] would be a hidden account).
    @patch(
        "apple_mail_mcp.server.execute_with_core_async", new_callable=AsyncMock
    )
    async def test_get_emails_all_hidden_returns_empty_no_jxa(
        self, mock_jxa, monkeypatch
    ):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")
        monkeypatch.delenv("APPLE_MAIL_DEFAULT_ACCOUNT", raising=False)
        AccountMap.get_instance().load_from_jxa(
            [{"name": "PHI", "id": "UUID-P"}]
        )

        assert await get_emails() == []
        mock_jxa.assert_not_called()

    @patch(
        "apple_mail_mcp.server.execute_with_core_async", new_callable=AsyncMock
    )
    async def test_get_email_all_hidden_raises_not_found(
        self, mock_jxa, monkeypatch
    ):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")
        monkeypatch.delenv("APPLE_MAIL_DEFAULT_ACCOUNT", raising=False)
        AccountMap.get_instance().load_from_jxa(
            [{"name": "PHI", "id": "UUID-P"}]
        )

        with pytest.raises(ValueError, match="not found"):
            await get_email(message_id=123)
        mock_jxa.assert_not_called()

    @patch(
        "apple_mail_mcp.server.execute_with_core_async", new_callable=AsyncMock
    )
    async def test_search_jxa_fallback_all_hidden_returns_empty(
        self, mock_jxa, monkeypatch
    ):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")
        monkeypatch.delenv("APPLE_MAIL_DEFAULT_ACCOUNT", raising=False)
        AccountMap.get_instance().load_from_jxa(
            [{"name": "PHI", "id": "UUID-P"}]
        )

        class _NoIndex:
            db_path = Path("/nonexistent/index.db")

            def has_index(self):
                return False

        monkeypatch.setattr(server, "_get_index_manager", lambda: _NoIndex())
        result = await server.search("anything")
        # Same shape as an empty JXA result — not a bare [], which
        # would signal "every account here is excluded" (#90).
        assert result["result"] == []
        assert "hint" in result
        mock_jxa.assert_not_called()


# ─── _resolve_emlx_path (links/attachments resolver) ─────────


class TestResolveEmlxPath:
    async def test_no_exclusions_no_account_stays_index_only(
        self, tmp_path, monkeypatch
    ):
        # Regression: with nothing excluded and no account given, the
        # links/attachment resolver must not touch JXA at all — it
        # worked from pure index+disk before the exclusion feature and
        # must keep working when Mail.app is unavailable.

        emlx = tmp_path / "UUID-A" / "INBOX.mbox" / "1.emlx"
        emlx.parent.mkdir(parents=True)
        emlx.write_text("x")

        class _Mgr:
            def has_index(self):
                return True

            def find_email_path(self, message_id, account=None, mailbox=None):
                return emlx

        async def _no_jxa(self):
            raise AssertionError("JXA map load must not run")

        monkeypatch.setattr(server, "_get_index_manager", lambda: _Mgr())
        monkeypatch.setattr(AccountMap, "ensure_loaded", _no_jxa)
        assert await server._resolve_emlx_path(1) == emlx

    async def test_stale_row_in_hidden_account_refused(
        self, tmp_path, monkeypatch
    ):
        # A row indexed before the account was excluded still resolves
        # to a path under the hidden UUID dir — must read as not found.

        emlx = tmp_path / "UUID-P" / "INBOX.mbox" / "1.emlx"
        emlx.parent.mkdir(parents=True)
        emlx.write_text("x")

        class _Mgr:
            def has_index(self):
                return True

            def find_email_path(self, message_id, account=None, mailbox=None):
                return emlx

        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "PHI")
        AccountMap.get_instance().load_from_jxa(
            [{"name": "PHI", "id": "UUID-P"}]
        )
        monkeypatch.setattr(server, "_get_index_manager", lambda: _Mgr())
        with pytest.raises(ValueError, match="not found"):
            await server._resolve_emlx_path(1)


class TestExclusionFailClosed:
    """#3: unresolvable exclusions stop indexing instead of ignoring them."""

    def teardown_method(self):
        IndexManager._instance = None

    def _manager(self, tmp_path, monkeypatch):
        mail_dir = tmp_path / "V10"
        msgs = mail_dir / "HIDDEN-UUID" / "INBOX.mbox" / "Data" / "Messages"
        msgs.mkdir(parents=True)
        mime = b"From: a@b.c\nSubject: secret\nContent-Type: text/plain\n\nx\n"
        (msgs / "1.emlx").write_bytes(
            str(len(mime)).encode() + b"\n" + mime + b"<plist/>"
        )
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory", lambda: mail_dir
        )
        manager = IndexManager(db_path=tmp_path / "idx.db")

        def boom():
            raise ExclusionUnresolvedError("Mail.app unavailable")

        monkeypatch.setattr(manager, "_resolve_exclusions", boom)
        return manager

    def test_sync_skips_and_reports_blocked(self, tmp_path, monkeypatch):
        manager = self._manager(tmp_path, monkeypatch)
        manager._get_conn()
        assert manager.sync_updates() == 0
        assert manager.last_sync_blocked == "exclusions_unresolved"
        count = (
            manager._get_conn()
            .execute("SELECT COUNT(*) FROM emails")
            .fetchone()[0]
        )
        assert count == 0

    def test_watcher_does_not_start(self, tmp_path, monkeypatch):
        manager = self._manager(tmp_path, monkeypatch)
        assert manager.start_watcher() is False
        assert manager._watcher is None

    def test_build_raises_before_wiping_index(self, tmp_path, monkeypatch):
        manager = self._manager(tmp_path, monkeypatch)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox, subject) "
            "VALUES (9, 'VIS', 'INBOX', 'keep me')"
        )
        conn.commit()
        with pytest.raises(ExclusionUnresolvedError):
            manager.build_from_disk()
        assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 1
