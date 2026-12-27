"""Shared pytest fixtures for apple-mail-mcp tests."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Real-mailbox isolation guard.
#
# The suite must never read the developer's mail or drive Mail.app. HOME is
# pointed at an empty temp dir BEFORE the package is imported (config.py
# and server.py resolve ~ at import time),
# so ~/Library/Mail, ~/.apple-mail-mcp and friends all resolve inside it.
# Any osascript call that a test has not mocked fails loudly instead of
# launching Mail.app or triggering a TCC (Automation) prompt.
# ---------------------------------------------------------------------------
_REAL_HOME = os.environ.get("HOME", "")
_FAKE_HOME = tempfile.mkdtemp(prefix="apple-mail-mcp-test-home-")
os.environ["HOME"] = _FAKE_HOME
# The developer's own server config must not leak into the suite.
for _var in [
    v
    for v in os.environ
    if v.startswith("APPLE_MAIL_") and not v.startswith("APPLE_MAIL_TEST_")
]:
    os.environ.pop(_var, None)

from apple_mail_mcp.index.schema import (  # noqa: E402
    DEFAULT_PRAGMAS,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)
from tests.helpers import INSERT_EMAIL_SQL  # noqa: E402


class RealMailAccessError(AssertionError):
    """Raised when a test reaches for the real Mail.app or mail store."""


# Production code often wraps JXA calls in broad ``except Exception`` blocks,
# which would silently swallow the guard's error. Every blocked attempt is
# therefore also recorded here and turned into a test failure afterwards.
_BLOCKED_CALLS: list[str] = []


def _is_osascript(argv) -> bool:
    if isinstance(argv, (list, tuple)) and argv:
        return Path(str(argv[0])).name == "osascript"
    if isinstance(argv, str):
        return argv.strip().split(" ", 1)[0].endswith("osascript")
    return False


@pytest.fixture(autouse=True, scope="session")
def _block_real_mail_access():
    real_run = subprocess.run
    real_exec = asyncio.create_subprocess_exec

    def guarded_run(args, *a, **kw):
        if _is_osascript(args):
            _BLOCKED_CALLS.append("subprocess.run(osascript)")
            raise RealMailAccessError(
                "test tried to run osascript without mocking it"
            )
        return real_run(args, *a, **kw)

    async def guarded_exec(program, *args, **kw):
        if _is_osascript([program]):
            _BLOCKED_CALLS.append("asyncio.create_subprocess_exec(osascript)")
            raise RealMailAccessError(
                "test tried to run osascript without mocking it"
            )
        return await real_exec(program, *args, **kw)

    subprocess.run = guarded_run
    asyncio.create_subprocess_exec = guarded_exec
    try:
        yield
    finally:
        subprocess.run = real_run
        asyncio.create_subprocess_exec = real_exec


@pytest.fixture(autouse=True)
def _fail_on_swallowed_mail_access(request):
    before = len(_BLOCKED_CALLS)
    yield
    if request.node.get_closest_marker("allows_blocked_osascript"):
        del _BLOCKED_CALLS[before:]
        return
    new = _BLOCKED_CALLS[before:]
    del _BLOCKED_CALLS[before:]
    if new:
        pytest.fail(
            f"unmocked osascript call(s), even if swallowed: {new}",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _no_real_mail_directory(request, monkeypatch):
    """Keep the suite off the developer's real ``~/Library/Mail``.

    ``IndexManager.get_stats()`` (and everything that calls it, e.g.
    ``is_stale()``) counts ``.emlx`` files on disk. Unpatched, that is
    a full walk of the real mailbox — ~20s per call on a 73K-message
    Mail.app, which made 9 tests account for ~98% of suite wall time.
    Raising ``FileNotFoundError`` exercises the documented "no Full
    Disk Access" branch instead. Tests that patch
    ``apple_mail_mcp.index.disk.find_mail_directory`` themselves still
    win (their patch is applied later). Opt out with
    ``@pytest.mark.real_mail_dir`` for tests that exercise the real
    lookup against a sandboxed ``Path.home``.
    """
    import apple_mail_mcp.index.disk as disk_mod

    monkeypatch.setattr(disk_mod, "_cached_mail_dir", None)
    if request.node.get_closest_marker("real_mail_dir"):
        return

    def _blocked() -> Path:
        raise FileNotFoundError(
            "tests must not touch the real Mail directory — patch "
            "apple_mail_mcp.index.disk.find_mail_directory or mark the "
            "test @pytest.mark.real_mail_dir"
        )

    monkeypatch.setattr(disk_mod, "find_mail_directory", _blocked)


@pytest.fixture(autouse=True)
def _no_host_config(monkeypatch, tmp_path):
    """Keep the suite off the developer's ``~/.apple-mail-mcp/config.toml``
    and ``APPLE_MAIL_*`` environment.

    A real ``[defaults] account`` on the host changes which branch
    ``_resolve_visible_account()`` takes, so a test can pass locally
    and fail on a clean CI runner (or vice versa). Every test starts
    from "no config file, no env"; tests that need a value set it with
    ``monkeypatch`` (applied after this fixture, so it wins).

    The one exception is ``APPLE_MAIL_INDEX_PATH``: with it unset,
    ``get_index_path()`` falls back to the real
    ``~/.apple-mail-mcp/index.db``, so any test reaching
    ``IndexManager.get_instance()`` unmocked would open the developer's
    live index. Point it at a per-test scratch file instead.
    """
    import os

    from apple_mail_mcp import config

    monkeypatch.setattr(config, "CONFIG_FILE_PATH", tmp_path / "no.toml")
    for key in [k for k in os.environ if k.startswith("APPLE_MAIL_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("APPLE_MAIL_INDEX_PATH", str(tmp_path / "index.db"))
    config._invalidate_config_cache()
    # Warm the cache as "empty config" now, so tests that patch
    # ``pathlib.Path.exists`` globally never trigger a lazy load that
    # tries to open the non-existent file.
    config._load_config_file()
    yield
    config._invalidate_config_cache()


@pytest.fixture
def temp_db():
    """Create an in-memory database with the schema and standard PRAGMAs."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    for pragma, value in DEFAULT_PRAGMAS.items():
        if pragma != "journal_mode":  # WAL not supported for :memory:
            conn.execute(f"PRAGMA {pragma}={value}")
    conn.executescript(SCHEMA_SQL)
    conn.execute(
        "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,)
    )
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture
def temp_db_path(tmp_path: Path) -> Path:
    """Return a temporary path for a database file."""
    return tmp_path / "test_index.db"


@pytest.fixture
def sample_emails() -> list[dict]:
    """Return sample email data for testing."""
    return [
        {
            "message_id": 1001,
            "account": "test-account-uuid",
            "mailbox": "INBOX",
            "subject": "Meeting tomorrow at 3pm",
            "sender": "boss@company.com",
            "content": "Please review the quarterly report before the meeting.",
            "date_received": "2024-01-15T10:30:00",
        },
        {
            "message_id": 1002,
            "account": "test-account-uuid",
            "mailbox": "INBOX",
            "subject": "Invoice #12345 attached",
            "sender": "billing@vendor.com",
            "content": "Your invoice for January is attached. Total: $500",
            "date_received": "2024-01-14T09:00:00",
        },
        {
            "message_id": 1003,
            "account": "test-account-uuid",
            "mailbox": "Sent",
            "subject": "Re: Project deadline",
            "sender": "me@company.com",
            "content": "The project deadline has been extended to Friday.",
            "date_received": "2024-01-13T14:22:00",
        },
        {
            "message_id": 1001,  # Same ID as first, different mailbox
            "account": "test-account-uuid",
            "mailbox": "Archive",
            "subject": "Archived: Old meeting notes",
            "sender": "archive@company.com",
            "content": "These are archived meeting notes from last year.",
            "date_received": "2023-06-01T08:00:00",
        },
    ]


@pytest.fixture
def populated_db(temp_db: sqlite3.Connection, sample_emails: list[dict]):
    for email in sample_emails:
        row = (
            email["message_id"],  # message_id
            email["account"],  # account
            email["mailbox"],  # mailbox
            email["subject"],  # subject
            email["sender"],  # sender
            email["content"],  # content
            email["date_received"],  # date_received
            None,  # emlx_path (not used in test fixtures)
            0,  # attachment_count
        )
        temp_db.execute(INSERT_EMAIL_SQL, row)
    temp_db.commit()

    # Rebuild FTS index
    temp_db.execute("INSERT INTO emails_fts(emails_fts) VALUES('rebuild')")
    temp_db.commit()

    return temp_db


@pytest.fixture
def sample_emlx_content() -> bytes:
    """Return sample .emlx file content."""
    mime_content = b"""\
From: sender@example.com
To: recipient@example.com
Subject: Test Email Subject
Date: Mon, 15 Jan 2024 10:30:00 -0500
Content-Type: text/plain; charset="utf-8"

This is the body of the test email.
It has multiple lines.
"""
    byte_count = len(mime_content)
    plist_footer = b"""\
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN">
<plist version="1.0">
<dict>
    <key>date-received</key>
    <real>727531800</real>
</dict>
</plist>
"""
    return f"{byte_count}\n".encode() + mime_content + plist_footer


@pytest.fixture
def temp_emlx_file(tmp_path: Path, sample_emlx_content: bytes) -> Path:
    """Create a temporary .emlx file."""
    emlx_path = tmp_path / "12345.emlx"
    emlx_path.write_bytes(sample_emlx_content)
    return emlx_path
