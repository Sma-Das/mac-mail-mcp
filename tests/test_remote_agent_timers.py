"""Agent sync timers must not depend on how long the machine has been up.

time.monotonic() counts from boot on Linux (and is arbitrary in
general), so "never synced" cannot be encoded as 0.0: on a host up
for less than FULL_SYNC_EVERY seconds, ``now - 0.0`` is below the
threshold and the first or a forced sync is silently skipped. That is
what failed on freshly booted CI runners.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from apple_mail_mcp.remote import agent as agent_mod


def _agent():
    a = agent_mod.Agent.__new__(agent_mod.Agent)
    a.manager = MagicMock()
    a.manager.watcher_running = False
    a._last_full_sync = None
    a._last_accounts = 1.0
    a.push_messages = MagicMock(return_value=0)
    a.push_live = MagicMock(return_value=0)
    a.push_accounts = MagicMock(return_value=0)
    return a


def test_first_sync_runs_right_after_boot():
    a = _agent()
    with patch.object(agent_mod.time, "monotonic", return_value=60.0):
        a.cycle()
    a.manager.sync_updates.assert_called_once()
    assert a._last_full_sync == 60.0


def test_sync_not_repeated_within_interval():
    a = _agent()
    a._last_full_sync = 60.0
    with patch.object(agent_mod.time, "monotonic", return_value=120.0):
        a.cycle()
    a.manager.sync_updates.assert_not_called()


def test_forced_sync_runs_right_after_boot():
    a = _agent()
    a._last_full_sync = None  # what run(once=True) sets
    with patch.object(agent_mod.time, "monotonic", return_value=5.0):
        a.cycle()
    a.manager.sync_updates.assert_called_once()
