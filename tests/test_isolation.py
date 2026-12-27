"""The suite must never touch the developer's real mail store or Mail.app."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from tests.conftest import _FAKE_HOME, RealMailAccessError


def test_home_points_at_fake_dir():
    assert Path.home() == Path(_FAKE_HOME)
    assert not (Path.home() / "Library" / "Mail").exists()


def test_import_time_paths_are_under_fake_home(tmp_path):
    """config.py/server.py resolve ~ at import; it must be the fake one."""
    from apple_mail_mcp import config, server

    fake = Path(_FAKE_HOME)
    # conftest's _no_host_config repoints CONFIG_FILE_PATH at a per-test
    # scratch file; either way it must not be the developer's real one.
    assert config.CONFIG_FILE_PATH.is_relative_to(
        fake
    ) or config.CONFIG_FILE_PATH.is_relative_to(tmp_path.resolve())
    assert config.DEFAULT_INDEX_PATH.is_relative_to(fake)
    assert server.ATTACHMENT_CACHE_DIR.is_relative_to(fake)


@pytest.mark.allows_blocked_osascript
def test_sync_osascript_is_blocked():
    with pytest.raises(RealMailAccessError):
        subprocess.run(["osascript", "-e", "1"], check=False)


@pytest.mark.allows_blocked_osascript
def test_async_osascript_is_blocked():
    async def go():
        await asyncio.create_subprocess_exec("osascript", "-e", "1")

    with pytest.raises(RealMailAccessError):
        asyncio.run(go())


@pytest.mark.allows_blocked_osascript
def test_executor_run_jxa_is_blocked():
    from apple_mail_mcp.executor import run_jxa

    with pytest.raises(RealMailAccessError):
        run_jxa("1")
