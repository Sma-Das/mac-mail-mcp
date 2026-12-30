"""Tests for AccountMap — account name ↔ UUID translation."""

from __future__ import annotations

import asyncio
import os
import time
from unittest.mock import AsyncMock, Mock, patch

import pytest

from apple_mail_mcp.executor import run_jxa_async
from apple_mail_mcp.index.accounts import (
    _CACHE_TTL,
    AccountMap,
    ExclusionUnresolvedError,
    _snapshot_path,
    resolve_excluded_account_uuids,
)

SAMPLE_ACCOUNTS = [
    {"name": "Work", "id": "AAAAAAAA-0000-4000-8000-000000000001"},
    {"name": "Personal", "id": "BBBBBBBB-0000-4000-8000-000000000002"},
]


@pytest.fixture(autouse=True)
def _reset_singleton():
    """Reset AccountMap singleton between tests."""
    AccountMap._instance = None
    yield
    AccountMap._instance = None


@pytest.fixture
def loaded_map() -> AccountMap:
    """An AccountMap pre-loaded with sample accounts."""
    m = AccountMap()
    m.load_from_jxa(SAMPLE_ACCOUNTS)
    return m


class TestSingleton:
    def test_get_instance_returns_same_object(self):
        assert AccountMap.get_instance() is AccountMap.get_instance()


class TestLoadFromJxa:
    def test_populates_both_directions(self, loaded_map):
        """Loading builds both name→UUID and UUID→name maps."""
        assert loaded_map.name_to_uuid("Work") is not None
        assert loaded_map.uuid_to_name(SAMPLE_ACCOUNTS[0]["id"]) == "Work"

    def test_skips_entries_with_missing_fields(self):
        """Entries missing name or id are silently skipped."""
        m = AccountMap()
        m.load_from_jxa(
            [
                {"name": "Good", "id": "UUID-1"},
                {"name": "", "id": "UUID-2"},  # empty name
                {"name": "NoId", "id": ""},  # empty id
                {"id": "UUID-3"},  # missing name
                {"name": "NoIdKey"},  # missing id
            ]
        )
        assert m.name_to_uuid("Good") == "UUID-1"
        assert m.name_to_uuid("") is None
        assert m.name_to_uuid("NoId") is None
        assert m.name_to_uuid("NoIdKey") is None

    def test_reload_replaces_old_data(self):
        """Calling load_from_jxa again replaces the previous mapping."""
        m = AccountMap()
        m.load_from_jxa([{"name": "Old", "id": "OLD-UUID"}])
        assert m.name_to_uuid("Old") == "OLD-UUID"

        m.load_from_jxa([{"name": "New", "id": "NEW-UUID"}])
        assert m.name_to_uuid("Old") is None
        assert m.name_to_uuid("New") == "NEW-UUID"


class TestNameToUuid:
    def test_returns_uuid_for_known_name(self, loaded_map):
        assert loaded_map.name_to_uuid("Work") == SAMPLE_ACCOUNTS[0]["id"]

    def test_returns_none_for_unknown_name(self, loaded_map):
        assert loaded_map.name_to_uuid("Nonexistent") is None


class TestUuidToName:
    def test_returns_name_for_known_uuid(self, loaded_map):
        assert loaded_map.uuid_to_name(SAMPLE_ACCOUNTS[0]["id"]) == "Work"

    def test_returns_uuid_as_fallback_for_unknown(self, loaded_map):
        """Unknown UUIDs fall back to returning the UUID string itself."""
        unknown = "AAAA-BBBB-CCCC"
        assert loaded_map.uuid_to_name(unknown) == unknown


class TestCacheStaleness:
    def test_fresh_cache_is_not_stale(self, loaded_map):
        assert not loaded_map._is_stale()

    def test_unloaded_map_is_stale(self):
        assert AccountMap()._is_stale()

    def test_expired_cache_is_stale(self, loaded_map):
        loaded_map._loaded_at -= _CACHE_TTL + 1
        assert loaded_map._is_stale()


class TestEnsureLoaded:
    @patch("apple_mail_mcp.executor.execute_with_core_async")
    async def test_fetches_via_jxa_when_stale(self, mock_exec):
        """ensure_loaded calls JXA when cache is empty/stale."""
        mock_exec.return_value = SAMPLE_ACCOUNTS
        m = AccountMap()

        await m.ensure_loaded()

        mock_exec.assert_called_once()
        assert m.name_to_uuid("Work") == SAMPLE_ACCOUNTS[0]["id"]

    @patch("apple_mail_mcp.executor.execute_with_core_async")
    async def test_skips_jxa_when_fresh(self, mock_exec):
        """ensure_loaded is a no-op when cache is still fresh."""
        m = AccountMap()
        m.load_from_jxa(SAMPLE_ACCOUNTS)  # Pre-seed

        await m.ensure_loaded()

        mock_exec.assert_not_called()


class TestSnapshot:
    """Names from the last run let a new server answer before Mail does."""

    @pytest.fixture(autouse=True)
    def _index_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("APPLE_MAIL_INDEX_PATH", str(tmp_path / "index.db"))

    @pytest.fixture
    def saved(self, loaded_map):
        loaded_map.save_snapshot()
        return _snapshot_path()

    @patch("apple_mail_mcp.executor.execute_with_core_async")
    async def test_served_at_once_then_refreshed(self, mock_exec, saved):
        renamed = [{"name": "Renamed", "id": SAMPLE_ACCOUNTS[0]["id"]}]
        mock_exec.return_value = renamed
        m = AccountMap()
        m.load_snapshot()
        assert m.get_cached_accounts() is None  # list_accounts asks Mail

        await m.ensure_loaded("Work")
        mock_exec.assert_not_called()
        assert m.name_to_uuid("Work") == SAMPLE_ACCOUNTS[0]["id"]

        await m._refresh_task
        assert m.get_cached_accounts() == renamed
        again = AccountMap()
        again.load_snapshot()
        assert again.get_cached_accounts(allow_stale=True) == renamed

    @patch("apple_mail_mcp.executor.execute_with_core_async")
    async def test_unknown_name_still_asks_mail(self, mock_exec, saved):
        mock_exec.return_value = [{"name": "New", "id": "N"}]
        m = AccountMap()
        m.load_snapshot()
        await m.ensure_loaded("New")
        assert m.name_to_uuid("New") == "N"

    @patch(
        "apple_mail_mcp.executor.execute_with_core", side_effect=RuntimeError
    )
    def test_exclusions_never_rest_on_it(self, _exec, saved, monkeypatch):
        m = AccountMap.get_instance()
        m.load_snapshot()
        with pytest.raises(ExclusionUnresolvedError):
            resolve_excluded_account_uuids({"Work"})

        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "Work")
        m = AccountMap()
        m.load_snapshot()
        assert m.get_cached_accounts(allow_stale=True) is None

    def test_not_written_with_exclusions(self, loaded_map, monkeypatch):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "Work")
        loaded_map.save_snapshot()
        assert not _snapshot_path().exists()

    @pytest.mark.parametrize("text", ["", "{", "3", "[1]", "{}", "[]", "null"])
    def test_damaged_file_means_cold(self, saved, text):
        saved.write_text(text)
        m = AccountMap()
        m.load_snapshot()
        assert m.get_cached_accounts(allow_stale=True) is None

    def test_private_and_expires(self, saved):
        assert saved.stat().st_mode & 0o777 == 0o600
        old = time.time() - 8 * 86400
        os.utime(saved, (old, old))
        m = AccountMap()
        m.load_snapshot()
        assert m.get_cached_accounts(allow_stale=True) is None


async def test_cancelled_script_is_killed(monkeypatch):
    monkeypatch.setattr("apple_mail_mcp.executor._OSASCRIPT", ("sleep",))
    started = []
    running = asyncio.Event()
    real = asyncio.create_subprocess_exec

    async def spy(*args, **kw):
        started.append(await real(*args, **kw))
        running.set()
        return started[0]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    task = asyncio.create_task(run_jxa_async("30"))
    await running.wait()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert started[0].returncode is not None


async def test_cancelled_as_the_script_exits(monkeypatch):
    """kill() on a reaped child must not replace the cancellation."""
    process = AsyncMock()
    process.communicate.side_effect = asyncio.CancelledError
    process.kill = Mock(side_effect=ProcessLookupError)
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )
    with pytest.raises(asyncio.CancelledError):
        await run_jxa_async("x")
