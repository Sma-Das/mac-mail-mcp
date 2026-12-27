"""Regression tests for the v0.5.1 security audit fixes.

Each test pins one finding: hostile MIME must not crash indexing, an
empty account name must not reach JXA's first-account fallback, and
attachment enrichment must not merge rows from other messages.
"""

from __future__ import annotations

import dataclasses
import email as email_mod
import json
import os
import stat
import threading
import time
from pathlib import Path
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import Client

import apple_mail_mcp.server as server
from apple_mail_mcp.cli import _retry_until_exclusions_resolve
from apple_mail_mcp.index import IndexManager
from apple_mail_mcp.index.disk import (
    MAX_EMLX_SIZE,
    MAX_LINK_TEXT,
    MAX_LINKS,
    EmlxParseError,
    LinkInfo,
    _estimate_attachment_size,
    _extract_links_from_message,
    _is_public_web_url,
    get_attachment_content,
    get_email_links,
    parse_emlx,
    parse_emlx_strict,
    read_mail_bytes,
)
from apple_mail_mcp.index.manager import IndexStats
from apple_mail_mcp.index.schema import (
    SCHEMA_SQL,
    create_connection,
    init_database,
    sqlite_text,
    upsert_email,
)
from apple_mail_mcp.index.sync import sync_from_disk
from apple_mail_mcp.index.watcher import IndexWatcher
from apple_mail_mcp.server import (
    SERVER_INSTRUCTIONS,
    _resolve_visible_account,
    get_email,
    list_mailboxes,
    mcp,
)


def _write_emlx(path: Path, mime: bytes) -> Path:
    """Write a minimal .emlx: byte count line, MIME, empty plist."""
    plist = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<plist version="1.0"><dict></dict></plist>\n'
    )
    path.write_bytes(str(len(mime)).encode() + b"\n" + mime + plist)
    return path


HUGE_CL_MIME = b"""\
From: a@example.com
Subject: overflow
Content-Type: multipart/mixed; boundary="B"

--B
Content-Type: text/plain

hi
--B
Content-Type: application/octet-stream
Content-Disposition: attachment; filename="x.bin"
Content-Length: 9223372036854775808

AAAA
--B--
"""


class TestHostileContentLength:
    def test_out_of_range_content_length_is_ignored(self):
        msg = email_mod.message_from_bytes(HUGE_CL_MIME)
        part = next(p for p in msg.walk() if p.get_filename() == "x.bin")
        size = _estimate_attachment_size(part)
        assert 0 <= size <= MAX_EMLX_SIZE

    def test_negative_content_length_is_ignored(self):
        mime = HUGE_CL_MIME.replace(b"9223372036854775808", b"-5")
        msg = email_mod.message_from_bytes(mime)
        part = next(p for p in msg.walk() if p.get_filename() == "x.bin")
        assert _estimate_attachment_size(part) >= 0

    def test_parsed_attachments_insert_into_sqlite(self, tmp_path: Path):
        """The parsed size must bind as a SQLite INTEGER (was OverflowError)."""
        parsed = parse_emlx(_write_emlx(tmp_path / "1.emlx", HUGE_CL_MIME))
        assert parsed is not None and parsed.attachments
        upsert_email(init_database(tmp_path / "i.db"), parsed, "A", "INBOX")


class TestDeepMimeNesting:
    def test_deeply_nested_mime_returns_none(self, tmp_path: Path):
        depth = 3000
        head = b"From: a@example.com\nSubject: deep\n"
        parts = []
        for i in range(depth):
            parts.append(
                f'Content-Type: multipart/mixed; boundary="b{i}"\n\n'
                f"--b{i}\n".encode()
            )
        tail = b"Content-Type: text/plain\n\nx\n"
        mime = head + b"".join(parts) + tail
        # Must not raise RecursionError: either it parses, or it is
        # reported as the documented EmlxParseError.

        try:
            result = parse_emlx(_write_emlx(tmp_path / "2.emlx", mime))
        except EmlxParseError as e:
            assert isinstance(e.__cause__, RecursionError)
        else:
            assert result is None or result.id == 2


class TestEmptyAccountName:
    @patch("apple_mail_mcp.server._get_account_map")
    async def test_blank_account_resolves_to_visible(
        self, mock_acct_map, monkeypatch
    ):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "Hidden")
        acct_map = mock_acct_map.return_value
        acct_map.ensure_loaded = AsyncMock()
        acct_map.get_cached_accounts.return_value = [
            {"name": "Hidden"},
            {"name": "Visible"},
        ]
        assert await _resolve_visible_account("") == "Visible"

    @patch("apple_mail_mcp.server.execute_with_core_async")
    @patch("apple_mail_mcp.server._get_account_map")
    async def test_list_mailboxes_blank_account_skips_hidden(
        self, mock_acct_map, mock_exec, monkeypatch
    ):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "Hidden")
        acct_map = mock_acct_map.return_value
        acct_map.ensure_loaded = AsyncMock()
        acct_map.get_cached_accounts.return_value = [
            {"name": "Hidden"},
            {"name": "Visible"},
        ]
        mock_exec.return_value = []
        await list_mailboxes(account="")
        script = mock_exec.call_args.args[0]
        assert 'getAccount("Visible")' in script
        assert 'getAccount("")' not in script


class TestGetEmailEnrichmentCascade:
    JXA_RESULT: ClassVar[dict] = {
        "id": 42,
        "subject": "s",
        "sender": "a@b.c",
        "content": "",
        "date_received": None,
        "date_sent": None,
        "read": True,
        "flagged": False,
        "reply_to": "",
        "message_id": "<x>",
        "attachments": [],
    }

    async def test_unscoped_strategy1_does_not_enrich(self, monkeypatch):
        """No account known: Mail used accounts()[0]; don't guess."""

        monkeypatch.delenv("APPLE_MAIL_DEFAULT_ACCOUNT", raising=False)
        mgr = MagicMock()
        mgr.has_index.return_value = True
        mgr.find_email_path.return_value = None
        with (
            patch(
                "apple_mail_mcp.server.execute_with_core_async",
                new_callable=AsyncMock,
                return_value=dict(self.JXA_RESULT),
            ),
            patch("apple_mail_mcp.server._get_index_manager", return_value=mgr),
            patch("apple_mail_mcp.server._get_account_map") as amap,
        ):
            # Strategy 2 loads the JXA account map; keep it off osascript.
            amap.return_value.ensure_loaded = AsyncMock()
            amap.return_value.names_to_uuids.return_value = set()
            result = await get_email(42)
        assert result["attachments"] == []

    async def test_strategy3_does_not_enrich(self, monkeypatch):
        calls = 0

        async def fake_exec(script, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise Exception("not in this mailbox")
            return dict(self.JXA_RESULT)

        # Index present but cannot place the message (Strategies 0/2
        # miss), so the Strategy 3 hit is not the indexed row.
        mgr = MagicMock()
        mgr.has_index.return_value = True
        mgr.find_email_path.return_value = None
        mgr.find_email_location.return_value = None
        with (
            patch(
                "apple_mail_mcp.server.execute_with_core_async",
                side_effect=fake_exec,
            ),
            patch("apple_mail_mcp.server._get_index_manager", return_value=mgr),
            patch("apple_mail_mcp.server._get_account_map") as amap,
        ):
            # Strategy 2 loads the JXA account map; keep it off osascript.
            amap.return_value.ensure_loaded = AsyncMock()
            amap.return_value.names_to_uuids.return_value = set()
            result = await get_email(42)
        assert result["attachments"] == []


class TestHostileHeadersAndText:
    def test_malformed_encoded_subject_parses(self, tmp_path: Path):
        """A bad RFC 2047 word must not raise HeaderParseError."""
        mime = (
            b"From: a@example.com\nSubject: =?utf-8?b?a?=\n"
            b"Reply-To: =?utf-8?b?a?=\n"
            b"Content-Type: text/plain\n\nx\n"
        )
        parsed = parse_emlx(_write_emlx(tmp_path / "3.emlx", mime))
        assert parsed is not None
        assert parsed.subject == "=?utf-8?b?a?="

    def test_sqlite_text_replaces_lone_surrogates(self):
        assert sqlite_text("ok") == "ok"
        assert sqlite_text(None) is None
        assert sqlite_text("a\ud800b") == "a\ufffdb"

    def test_sync_indexes_surrogate_filename_with_attachments(
        self, tmp_path: Path
    ):
        """Email row and attachment rows land together (no partial row)."""

        mail_dir = tmp_path / "V10"
        msgs = mail_dir / "ACCT-UUID" / "INBOX.mbox" / "Data" / "Messages"
        msgs.mkdir(parents=True)
        _write_emlx(
            msgs / "9.emlx",
            b"From: a@example.com\nSubject: s\n"
            b"Content-Type: multipart/mixed; boundary=B\n\n"
            b"--B\nContent-Type: text/plain\n\nx\n--B\n"
            b"Content-Type: application/octet-stream\n"
            b"Content-Disposition: attachment; "
            b"filename*=unicode_escape''%5Cud800.bin\n\nAAAA\n--B--\n",
        )
        _write_emlx(
            msgs / "10.emlx",
            b"From: a@example.com\nSubject: =?utf-8?b?a?=\n"
            b"Content-Type: text/plain\n\nx\n",
        )
        conn = create_connection(str(tmp_path / "idx.db"))
        conn.executescript(SCHEMA_SQL)

        result = sync_from_disk(conn, mail_dir)

        assert result.added == 2
        names = [
            r[0]
            for r in conn.execute(
                "SELECT a.filename FROM attachments a JOIN emails e "
                "ON a.email_rowid = e.rowid WHERE e.message_id = 9"
            )
        ]
        assert names == ["\ufffd.bin"]


class TestWatcherSurvivesUnbindableValues:
    def test_lone_surrogate_body_does_not_kill_watcher(self, tmp_path):
        """A lone surrogate in decoded text can't bind; skip, don't die."""

        bad = _write_emlx(
            tmp_path / "7.emlx",
            b"From: a@example.com\nSubject: bad\n"
            b"Content-Type: text/plain; charset=unicode_escape\n\n"
            b"\\ud800\n",
        )
        good = _write_emlx(
            tmp_path / "8.emlx",
            b"From: a@example.com\nSubject: good\n"
            b"Content-Type: text/plain\n\nhello\n",
        )
        parsed = parse_emlx(bad)
        # parse_emlx already replaces the surrogate; the watcher's
        # per-message isolation is exercised by the insert below.
        assert parsed is not None and "\ud800" not in parsed.content

        db_path = tmp_path / "idx.db"
        conn = create_connection(str(db_path))
        conn.executescript(SCHEMA_SQL)
        conn.close()

        watcher = IndexWatcher(db_path=db_path)
        watcher._pending_adds = {
            ("acct", "INBOX", 7): bad,
            ("acct", "INBOX", 8): good,
        }

        watcher._process_pending()  # must not raise

        rows = dict(
            watcher._get_conn()
            .execute("SELECT subject, content FROM emails")
            .fetchall()
        )
        # Both indexed; the lone surrogate is stored as U+FFFD.
        assert set(rows) == {"bad", "good"}
        assert "\ufffd" in rows["bad"]


class TestSyncAtomicPerMessage:
    def test_failed_attachment_insert_leaves_no_partial_row(
        self, tmp_path: Path
    ):
        """If attachments fail to insert, the email row is rolled back too,
        and the path is recorded in the DLQ so the next sync retries it.
        """

        mail_dir = tmp_path / "V10"
        msgs = mail_dir / "ACCT-UUID" / "INBOX.mbox" / "Data" / "Messages"
        msgs.mkdir(parents=True)
        _write_emlx(msgs / "11.emlx", HUGE_CL_MIME)
        conn = create_connection(str(tmp_path / "idx.db"))
        conn.executescript(SCHEMA_SQL)

        with patch(
            # upsert_email() inserts the row, then its attachments.
            "apple_mail_mcp.index.schema.sqlite_text",
            side_effect=ValueError("boom"),
        ):
            result = sync_from_disk(conn, mail_dir)
        conn.commit()

        assert result.added == 0
        assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 0
        assert (
            conn.execute("SELECT COUNT(*) FROM failed_index_jobs").fetchone()[0]
            == 1
        )


SURROGATE_BODY_MIME = (
    b"From: a@example.com\nSubject: bad\n"
    b"Content-Type: text/plain; charset=unicode_escape\n\n"
    b"\\ud800\n"
)


class TestBuildFromDiskHostileMessages:
    def teardown_method(self):
        IndexManager._instance = None

    def test_build_indexes_surrogate_body_and_keeps_triggers(
        self, tmp_path, temp_db_path, monkeypatch
    ):
        mail_dir = tmp_path / "Mail" / "V10"
        msgs = mail_dir / "ACCT-UUID" / "INBOX.mbox" / "Data" / "Messages"
        msgs.mkdir(parents=True)
        _write_emlx(msgs / "1.emlx", SURROGATE_BODY_MIME)
        _write_emlx(
            msgs / "2.emlx",
            b"From: a@example.com\nSubject: good\n"
            b"Content-Type: text/plain\n\nhello\n",
        )
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory", lambda: mail_dir
        )
        manager = IndexManager(db_path=temp_db_path)

        assert manager.build_from_disk() == 2

        conn = manager._get_conn()
        triggers = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            )
        }
        assert {"emails_ai", "emails_ad", "emails_au"} <= triggers


class TestParseEmlxNeverRaises:
    @pytest.mark.parametrize(
        "header", [b"Received: \xff\n", b"Date: \xff\n", b"Date: 99999999\n"]
    )
    def test_raw_non_ascii_or_odd_date_headers_parse(self, tmp_path, header):
        mime = (
            b"From: a@example.com\nSubject: s\n"
            + header
            + b"Content-Type: text/plain\n\nx\n"
        )
        parsed = parse_emlx(_write_emlx(tmp_path / "4.emlx", mime))
        assert parsed is not None
        assert parsed.subject == "s"

    def test_unexpected_parser_error_raises_emlx_parse_error(self, tmp_path):
        """Unexpected failures surface as one documented type (for the DLQ)."""

        path = _write_emlx(
            tmp_path / "5.emlx",
            b"From: a@b.c\nSubject: s\nContent-Type: text/plain\n\nx\n",
        )
        with (
            patch(
                "apple_mail_mcp.index.disk._extract_body_text",
                side_effect=AttributeError("surprise"),
            ),
            pytest.raises(EmlxParseError),
        ):
            # parse_emlx() is the lenient read-path wrapper (-> None);
            # indexing uses the strict variant, which must raise.
            parse_emlx_strict(path)

    def test_parse_output_is_json_safe(self, tmp_path):
        """Surrogates and Header objects never reach the MCP JSON layer."""

        mime = (
            b"From: a@example.com\nSubject: s\nMessage-ID: <\xff@x>\n"
            b"Content-Type: text/plain; charset=unicode_escape\n\n"
            b"\\ud800\n"
        )
        parsed = parse_emlx(_write_emlx(tmp_path / "6.emlx", mime))
        assert parsed is not None
        assert isinstance(parsed.message_id_header, str)
        data = dataclasses.asdict(parsed)
        data["emlx_path"] = str(data["emlx_path"])
        json.dumps(data, ensure_ascii=False).encode("utf-8")


class TestParseErrorsReachDlq:
    def test_sync_records_unexpected_parse_error(self, tmp_path: Path):
        mail_dir = tmp_path / "V10"
        msgs = mail_dir / "ACCT-UUID" / "INBOX.mbox" / "Data" / "Messages"
        msgs.mkdir(parents=True)
        _write_emlx(
            msgs / "12.emlx",
            b"From: a@b.c\nSubject: s\nContent-Type: text/plain\n\nx\n",
        )
        conn = create_connection(str(tmp_path / "idx.db"))
        conn.executescript(SCHEMA_SQL)
        with patch(
            "apple_mail_mcp.index.disk._extract_body_text",
            side_effect=AttributeError("surprise"),
        ):
            result = sync_from_disk(conn, mail_dir)
        conn.commit()
        assert result.errors == 1
        row = conn.execute(
            "SELECT error_type FROM failed_index_jobs"
        ).fetchone()
        assert row[0] == "malformed"  # EmlxParseError.kind


class TestJxaReadsAreNeverEnriched:
    """Nothing ties a Mail.app result to an index row (aliases, per-
    mailbox IDs), so JXA strategies must not consult the index.
    """

    JXA_RESULT: ClassVar[dict] = {
        "id": 42,
        "subject": "Invoice",
        "sender": "a@b.c",
        "content": "",
        "date_received": None,
        "date_sent": None,
        "read": True,
        "flagged": False,
        "reply_to": "",
        "message_id": "<x>",
        "attachments": [],
    }

    @pytest.mark.parametrize("strategy", [1, 2])
    async def test_jxa_strategies_skip_enrichment(self, strategy):
        calls = 0

        async def fake_exec(script, **kwargs):
            nonlocal calls
            calls += 1
            if calls < strategy:
                raise Exception("not in this mailbox")
            return dict(self.JXA_RESULT)

        mgr = MagicMock()
        mgr.has_index.return_value = True
        mgr.find_email_path.return_value = None
        mgr.find_email_location.return_value = ("UUID-WORK", "Sent Messages")
        with (
            patch(
                "apple_mail_mcp.server.execute_with_core_async",
                side_effect=fake_exec,
            ),
            patch("apple_mail_mcp.server._get_index_manager", return_value=mgr),
            patch("apple_mail_mcp.server._get_account_map") as amap,
        ):
            amap.return_value.ensure_loaded = AsyncMock()
            amap.return_value.uuid_to_name.return_value = "Work"
            amap.return_value.names_to_uuids.return_value = set()
            result = await get_email(42, account="Work")
        assert result["attachments"] == []


class TestAdvertisedAttachmentsAreFetchable:
    @pytest.mark.parametrize(
        "part_headers",
        [
            # RFC 2231 name decoding to a lone surrogate
            b"Content-Type: application/pdf\n"
            b"Content-Disposition: attachment; "
            b"filename*=unicode_escape''%5Cud800.pdf\n",
            # Inline part, no filename, raw non-ASCII Content-ID
            b"Content-Type: image/png\n"
            b"Content-Disposition: inline\n"
            b"Content-ID: <\xff\xfeimg>\n",
        ],
    )
    def test_round_trip(self, tmp_path, part_headers):
        mime = (
            b"From: a@b.c\nSubject: s\n"
            b"Content-Type: multipart/mixed; boundary=B\n\n"
            b"--B\nContent-Type: text/plain\n\nbody\n--B\n"
            + part_headers
            + b"Content-Transfer-Encoding: base64\n\nSGVsbG8=\n--B--\n"
        )
        path = _write_emlx(tmp_path / "13.emlx", mime)
        parsed = parse_emlx(path)
        assert parsed is not None and parsed.attachments
        for att in parsed.attachments:
            got = get_attachment_content(path, att.filename)
            assert got is not None, att.filename
            assert got[0] == b"Hello"


class TestAttachmentNameCollisions:
    def test_exact_case_wins_over_case_insensitive(self, tmp_path):
        def part(name: bytes, b64: bytes) -> bytes:
            return (
                b"--B\nContent-Type: application/pdf\n"
                b'Content-Disposition: attachment; filename="' + name + b'"\n'
                b"Content-Transfer-Encoding: base64\n\n" + b64 + b"\n"
            )

        mime = (
            b"From: a@b.c\nSubject: s\n"
            b"Content-Type: multipart/mixed; boundary=B\n\n"
            + part(b"Report.pdf", b"dXBwZXI=")  # "upper"
            + part(b"report.pdf", b"bG93ZXI=")  # "lower"
            + b"--B--\n"
        )
        path = _write_emlx(tmp_path / "14.emlx", mime)
        assert get_attachment_content(path, "Report.pdf")[0] == b"upper"
        assert get_attachment_content(path, "report.pdf")[0] == b"lower"
        # No exact match: case-insensitive fallback still works.
        assert get_attachment_content(path, "REPORT.PDF") is not None


class TestAttachmentSaveName:
    @pytest.mark.parametrize("listed", ["", "..", "."])
    async def test_non_file_names_save_under_fallback(
        self, listed, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(server, "ATTACHMENT_CACHE_DIR", tmp_path / "c")
        mgr = MagicMock()
        mgr.has_index.return_value = True
        mgr.find_email_path.return_value = tmp_path / "42.emlx"
        with (
            patch.object(server, "_get_index_manager", return_value=mgr),
            patch(
                "apple_mail_mcp.index.disk.get_attachment_content",
                return_value=(b"data", "application/octet-stream"),
            ),
        ):
            out = await server.get_email_attachment(42, listed)
        assert out["filename"] == "attachment"
        assert Path(out["file_path"]).read_bytes() == b"data"


class TestAttachmentCacheBounds:
    """#7: repeated extraction cannot grow the cache without limit."""

    def test_same_bytes_reuse_one_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(server, "ATTACHMENT_CACHE_DIR", tmp_path / "c")
        first = server._store_attachment(b"x" * 1000, "a.pdf")
        second = server._store_attachment(b"x" * 1000, "a.pdf")
        assert first == second
        assert len([d for d in (tmp_path / "c").iterdir() if d.is_dir()]) == 1

    def test_total_size_is_capped(self, tmp_path, monkeypatch):
        cache = tmp_path / "c"
        monkeypatch.setattr(server, "ATTACHMENT_CACHE_DIR", cache)
        monkeypatch.setattr(server, "ATTACHMENT_CACHE_MAX_BYTES", 2500)
        paths = []
        for i in range(5):
            p = server._store_attachment(bytes([i]) * 1000, f"{i}.bin")
            # distinct, increasing ages
            t = time.time() - 100 + i
            os.utime(p.parent, (t, t))
            paths.append(p)
        total = sum(
            f.stat().st_size
            for d in cache.iterdir()
            if d.is_dir()
            for f in d.iterdir()
        )
        assert total <= 2500
        assert paths[-1].exists()  # newest kept
        assert not paths[0].exists()  # oldest evicted

    def test_oversized_attachment_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.setattr(server, "ATTACHMENT_CACHE_DIR", tmp_path / "c")
        monkeypatch.setattr(server, "ATTACHMENT_CACHE_MAX_BYTES", 100)
        with pytest.raises(ValueError, match="cache limit"):
            server._store_attachment(b"y" * 101, "big.bin")

    def test_cached_files_are_owner_only(self, tmp_path, monkeypatch):
        monkeypatch.setattr(server, "ATTACHMENT_CACHE_DIR", tmp_path / "c")
        p = server._store_attachment(b"secret", "s.txt")
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
        assert stat.S_IMODE((tmp_path / "c").stat().st_mode) == 0o700


class TestIndexFilePermissions:
    """#9: index files are private from creation, and existing ones are
    tightened.
    """

    def test_new_database_is_private(self, tmp_path):
        db = tmp_path / "state" / "index.db"
        init_database(db).close()
        assert stat.S_IMODE(db.stat().st_mode) == 0o600
        assert stat.S_IMODE(db.parent.stat().st_mode) == 0o700
        for side in ("index.db-wal", "index.db-shm"):
            f = db.parent / side
            if f.exists():
                assert stat.S_IMODE(f.stat().st_mode) == 0o600

    def test_existing_loose_permissions_are_tightened(self, tmp_path):
        state = tmp_path / "state"
        state.mkdir(mode=0o755)
        db = state / "index.db"
        init_database(db).close()
        os.chmod(db, 0o644)
        os.chmod(state, 0o755)
        init_database(db).close()
        assert stat.S_IMODE(db.stat().st_mode) == 0o600
        assert stat.S_IMODE(state.stat().st_mode) == 0o700

    def test_symlinked_database_is_refused(self, tmp_path):
        state = tmp_path / "state"
        state.mkdir(mode=0o700)
        target = tmp_path / "elsewhere.db"
        target.write_bytes(b"")
        (state / "index.db").symlink_to(target)
        with pytest.raises(PermissionError):
            init_database(state / "index.db")


class TestLinkAllowlist:
    """#11: only http(s) links to public hosts reach the agent."""

    @pytest.mark.parametrize(
        "url",
        [
            "https://example.com/a",
            "http://example.org",
            "https://8.8.8.8/x",
        ],
    )
    def test_public_web_links_kept(self, url):
        assert _is_public_web_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "vscode://task/run",
            "x-apple-systempreferences:com.apple",
            "javascript:alert(1)",
            "mailto:a@b.c",
            "https://127.0.0.1/admin",
            "http://localhost:8080",
            "http://printer.local/",
            "http://10.0.0.1/",
            "http://192.168.1.1/",
            "http://169.254.169.254/latest/meta-data",
            "http://[::1]/",
            "http://2130706433/",
            "http://0x7f.1/",
            "https:///nohost",
            # parser-disagreement forms (round-7 review)
            "http://127.0.0.0x1/",
            "http://localhost\u3002/",
            "http://127.0.0.1\\@example.com/",
            "http://user@example.com/",
            "http://[::ffff:127.0.0.1]/",
            "http://[fe80::1%25en0]/",
            "http://0x7f000001/",
            "http://017700000001/",
            "http://127.1/",
            "http://example.com:99999/",
        ],
    )
    def test_local_or_non_web_links_dropped(self, url):
        assert not _is_public_web_url(url)

    def test_get_email_links_filters(self, tmp_path):
        html = (
            b'<a href="https://example.com/ok">ok</a>'
            b'<a href="file:///etc/passwd">f</a>'
            b'<a href="http://127.0.0.1/admin">l</a>'
            b'<a href="vscode://task">v</a>'
        )
        mime = b"From: a@b.c\nSubject: s\nContent-Type: text/html\n\n" + html
        links = get_email_links(_write_emlx(tmp_path / "20.emlx", mime))
        assert [link.url for link in links] == ["https://example.com/ok"]


class TestUntrustedContentLabelling:
    def test_server_instructions_mark_mail_untrusted(self):
        assert "untrusted" in SERVER_INSTRUCTIONS
        assert mcp.server.instructions == SERVER_INSTRUCTIONS

    async def test_reading_tools_say_content_is_untrusted(self):
        async with Client(mcp.server) as c:
            tools = {t.name: t for t in await c.list_tools()}
        for name in (
            "get_email",
            "get_emails",
            "search",
            "get_email_links",
            "get_email_attachment",
        ):
            assert "untrusted" in (tools[name].description or ""), name


class TestStatusHidesExcludedNames:
    """#10: index://status must not reveal hidden account names."""

    async def test_status_has_no_excluded_names(self, monkeypatch):
        stats = IndexStats(
            email_count=1,
            mailbox_count=1,
            last_sync=None,
            db_size_mb=0.1,
            staleness_hours=None,
            excluded_accounts=["Secret Account"],
        )
        mgr = MagicMock()
        mgr.has_index.return_value = True
        mgr.get_stats.return_value = stats
        monkeypatch.setattr(server, "_get_index_manager", lambda: mgr)
        out = await server.index_status()
        assert "Secret Account" not in out
        assert "excluded_accounts" not in json.loads(out)


class TestMessageReadsAnchored:
    """Round-7 #1: the .emlx read itself is symlink-safe and anchored."""

    MIME = b"From: a@b.c\nSubject: s\nContent-Type: text/plain\n\nx\n"

    def test_symlinked_emlx_file_is_refused(self, tmp_path):
        outside = _write_emlx(tmp_path / "outside.emlx", self.MIME)
        store = tmp_path / "V10"
        store.mkdir()
        (store / "1.emlx").symlink_to(outside)
        assert parse_emlx(store / "1.emlx", (store.resolve(),)) is None

    def test_parent_dir_outside_anchor_is_refused(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        _write_emlx(outside / "1.emlx", self.MIME)
        store = tmp_path / "V10"
        store.mkdir()
        (store / "Messages").symlink_to(outside, target_is_directory=True)
        path = store / "Messages" / "1.emlx"
        anchors = (store.resolve(),)
        assert parse_emlx(path, anchors) is None
        assert get_email_links(path, anchors) == []
        assert get_attachment_content(path, "x", anchors) is None

    def test_anchored_read_inside_store_works(self, tmp_path):
        store = tmp_path / "V10"
        store.mkdir()
        path = _write_emlx(store / "1.emlx", self.MIME)
        parsed = parse_emlx(path, (store.resolve(),))
        assert parsed is not None and parsed.subject == "s"


class TestCacheConcurrency:
    """Round-7 #3: concurrent writers cannot overshoot the cap."""

    def test_parallel_stores_respect_cap(self, tmp_path, monkeypatch):
        cache = tmp_path / "c"
        monkeypatch.setattr(server, "ATTACHMENT_CACHE_DIR", cache)
        monkeypatch.setattr(server, "ATTACHMENT_CACHE_MAX_BYTES", 1000)
        barrier = threading.Barrier(8)

        def worker(i):
            barrier.wait()
            server._store_attachment(bytes([i]) * 700, f"{i}.bin")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        total = sum(
            f.stat().st_size
            for d in cache.iterdir()
            if d.is_dir()
            for f in d.iterdir()
        )
        assert total <= 1000


class TestLongAttachmentNames:
    def test_255_byte_name_is_stored(self, tmp_path, monkeypatch):
        monkeypatch.setattr(server, "ATTACHMENT_CACHE_DIR", tmp_path / "c")
        name = "a" * 251 + ".pdf"
        p = server._store_attachment(b"data", name)
        assert p.name == name and p.read_bytes() == b"data"


class TestExclusionRetry:
    """Round-7 #4: fail closed, then recover when Mail.app answers."""

    def test_backs_off_until_resolved(self):
        class FakeManager:
            calls = 0
            last_sync_blocked = "exclusions_unresolved"

            def sync_updates(self):
                self.calls += 1
                self.last_sync_blocked = (
                    "exclusions_unresolved" if self.calls < 3 else None
                )
                return 7 if self.calls >= 3 else 0

        delays = []
        mgr = FakeManager()
        count = _retry_until_exclusions_resolve(
            mgr, sleep=delays.append, first_delay=30, max_delay=100
        )
        assert count == 7
        assert delays == [30, 60, 100]


class TestAnchorSpellings:
    """Round-8: the same directory under another name (macOS firmlinks,
    /System/Volumes/Data/Users/... vs /Users/...) must still match.
    """

    MIME = b"From: a@b.c\nSubject: s\nContent-Type: text/plain\n\nx\n"

    def test_anchor_alias_matches_by_identity(self, tmp_path):
        store = tmp_path / "V10"
        store.mkdir()
        path = _write_emlx(store / "1.emlx", self.MIME)
        alias = tmp_path / "alias"
        alias.symlink_to(store, target_is_directory=True)
        # Unresolved alias: a different spelling of the same directory.
        assert read_mail_bytes(path, (alias,)) is not None

    def test_other_directory_still_refused(self, tmp_path):
        store = tmp_path / "V10"
        store.mkdir()
        other = tmp_path / "other"
        other.mkdir()
        path = _write_emlx(other / "1.emlx", self.MIME)
        assert read_mail_bytes(path, (store,)) is None


class TestLinkBudgets:
    @staticmethod
    def _nested_anchor_msg(n: int):
        html = "".join(
            f'<a href="https://e{i}.example.com/x">t{i} ' for i in range(n)
        ) + ("</a>" * n)
        return email_mod.message_from_string(
            "Content-Type: text/html\n\n" + html
        )

    def test_link_count_and_text_are_bounded(self):
        links = _extract_links_from_message(self._nested_anchor_msg(4000))
        # One past the budget, so callers can report truncation.
        assert len(links) == MAX_LINKS + 1
        assert max(len(link.text) for link in links) <= MAX_LINK_TEXT

    def test_small_messages_are_untouched(self):
        links = _extract_links_from_message(self._nested_anchor_msg(3))
        assert [link.url for link in links] == [
            "https://e0.example.com/x",
            "https://e1.example.com/x",
            "https://e2.example.com/x",
        ]
        assert links[2].text == "t2"

    async def test_tool_reports_truncation(self, monkeypatch):
        many = [
            LinkInfo(url=f"https://e{i}.example.com", text="t")
            for i in range(MAX_LINKS + 1)
        ]

        async def fake_resolve(*_a, **_k):
            return Path("/x/1.emlx")

        monkeypatch.setattr(server, "_resolve_emlx_path", fake_resolve)
        with patch(
            "apple_mail_mcp.index.disk.get_email_links", return_value=many
        ):
            out = await server.get_email_links(1)
        assert len(out["links"]) == MAX_LINKS
        assert out["truncated"] is True
