"""Regression tests for the ingestion fixes.

All data is synthetic (tmp_path); nothing touches the real mail store.
"""

from __future__ import annotations

import email
import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from apple_mail_mcp.index import accounts
from apple_mail_mcp.index import watcher as watcher_mod
from apple_mail_mcp.index.accounts import AccountMap
from apple_mail_mcp.index.disk import (
    EmlxParseError,
    _extract_body_text,
    _find_external_attachment,
    is_mailbox_excluded,
    mailbox_from_parts,
    parse_emlx_location,
    parse_emlx_strict,
    strip_quoted_text,
)
from apple_mail_mcp.index.manager import IndexManager
from apple_mail_mcp.index.schema import (
    SCHEMA_SQL,
    SCHEMA_VERSION,
    SchemaUpgradePendingError,
    init_database,
    upsert_email,
)
from apple_mail_mcp.index.search import search_fts
from apple_mail_mcp.index.sync import enforce_mailbox_cap, sync_from_disk
from apple_mail_mcp.index.watcher import IndexWatcher, _existing_variant
from tests.helpers import INSERT_EMAIL_SQL, account_mailbox, scan_paths


def make_emlx(path: Path, headers: bytes, body: bytes = b"Body", plist=b""):
    path.parent.mkdir(parents=True, exist_ok=True)
    mime = headers + b"\n" + body
    path.write_bytes(f"{len(mime)}\n".encode() + mime + plist)
    return path


def msg_path(mail_dir: Path, account: str, *mailboxes: str, msg_id: int):
    p = mail_dir / account
    for mb in mailboxes:
        p = p / f"{mb}.mbox"
    return p / "Data" / "0" / "Messages" / f"{msg_id}.emlx"


@pytest.fixture
def db(tmp_path: Path) -> sqlite3.Connection:
    conn = init_database(tmp_path / "index.db")
    yield conn
    conn.close()


@pytest.fixture
def mail_dir(tmp_path: Path) -> Path:
    d = tmp_path / "Mail" / "V10"
    d.mkdir(parents=True)
    return d


class TestNestedMailboxes:
    def test_gmail_system_folders_keep_full_path(self):
        assert (
            mailbox_from_parts(
                ["[Gmail].mbox", "Spam.mbox", "Data", "1", "Messages"]
            )
            == "[Gmail]/Spam"
        )
        assert (
            mailbox_from_parts(["Inbox.mbox", "Clients.mbox", "Data"])
            == "Inbox/Clients"
        )
        assert mailbox_from_parts(["INBOX.mbox", "Data"]) == "INBOX"
        assert mailbox_from_parts(["nothing", "here"]) == "Unknown"

    def test_infer_and_location_agree(self, mail_dir: Path):
        p = msg_path(mail_dir, "UUID", "[Gmail]", "All Mail", msg_id=7)
        assert account_mailbox(p, mail_dir) == (
            "UUID",
            "[Gmail]/All Mail",
        )
        assert parse_emlx_location(p) == ("UUID", "[Gmail]/All Mail", 7)
        partial = p.with_name("8.partial.emlx")
        assert parse_emlx_location(partial) == ("UUID", "[Gmail]/All Mail", 8)

    @pytest.mark.parametrize(
        ("mailbox", "entry", "expected"),
        [
            ("[Gmail]/Drafts", "Drafts", True),
            ("[Gmail]/Spam", "[gmail]/spam", True),
            ("Archive/2024", "Archive", True),
            ("Inbox", "Drafts", False),
            ("DraftsArchive", "Drafts", False),
        ],
    )
    def test_exclusion_matching(self, mailbox, entry, expected):
        assert is_mailbox_excluded(mailbox, {entry}) is expected

    def test_scan_skips_nested_excluded_but_not_siblings(self, mail_dir):
        make_emlx(
            msg_path(mail_dir, "A", "[Gmail]", "Drafts", msg_id=1),
            b"Subject: draft",
        )
        make_emlx(
            msg_path(mail_dir, "A", "[Gmail]", "All Mail", msg_id=2),
            b"Subject: keep",
        )
        found = [p.name for p in scan_paths(mail_dir, {"Drafts"})]
        assert found == ["2.emlx"]


class TestStrictParsing:
    def test_rfc6532_raw_utf8_subject(self, tmp_path: Path):
        p = make_emlx(
            tmp_path / "1.emlx",
            "From: Zoë <zoe@example.com>\nSubject: Réunion à midi\n".encode(),
        )
        e = parse_emlx_strict(p)
        assert e.subject == "Réunion à midi"
        assert e.sender_name == "Zoë"
        assert e.sender_address == "zoe@example.com"

    def test_encoded_word_subject(self, tmp_path: Path):
        p = make_emlx(
            tmp_path / "2.emlx", b"Subject: =?utf-8?q?W=C3=B6rld_news?=\n"
        )
        assert parse_emlx_strict(p).subject == "Wörld news"

    def test_dates_normalized_to_utc(self, tmp_path: Path):
        p = make_emlx(
            tmp_path / "3.emlx",
            b"Date: Mon, 05 Jan 2026 23:30:00 -0800\n",
        )
        e = parse_emlx_strict(p)
        assert e.date_received == "2026-01-06T07:30:00+00:00"
        assert e.date_epoch == pytest.approx(1767684600.0)

    def test_plist_date_fallback(self, tmp_path: Path):
        plist = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<plist version="1.0"><dict><key>date-received</key>'
            b"<integer>1767684600</integer></dict></plist>\n"
        )
        p = make_emlx(tmp_path / "4.emlx", b"Subject: x\n", plist=plist)
        assert parse_emlx_strict(p).date_received == (
            "2026-01-06T07:30:00+00:00"
        )

    def test_truncated_is_retryable_error(self, tmp_path: Path):
        p = tmp_path / "5.emlx"
        p.write_bytes(b"999\nSubject: x\n\nshort")
        with pytest.raises(EmlxParseError) as exc:
            parse_emlx_strict(p)
        assert exc.value.kind == "truncated" and exc.value.retryable

    def test_empty_is_malformed(self, tmp_path: Path):
        p = tmp_path / "6.emlx"
        p.write_bytes(b"")
        with pytest.raises(EmlxParseError) as exc:
            parse_emlx_strict(p)
        assert exc.value.kind == "malformed"

    def test_triage_headers(self, tmp_path: Path):
        p = make_emlx(
            tmp_path / "7.emlx",
            b"From: News <noreply@shop.example>\n"
            b"To: Me <ME@example.com>, other@example.com\n"
            b"Cc: boss@example.com\n"
            b"Message-ID: <c@x>\n"
            b"In-Reply-To: <b@x>\n"
            b"References: <a@x> <b@x>\n"
            b"List-Unsubscribe: <mailto:u@shop.example>\n",
        )
        e = parse_emlx_strict(p)
        assert (
            e.recipients == "me@example.com,other@example.com,boss@example.com"
        )
        assert e.thread_key == "<a@x>"
        assert e.in_reply_to == "<b@x>"
        assert e.is_bulk is True

    def test_noreply_sender_is_bulk_without_list_headers(self, tmp_path):
        p = make_emlx(tmp_path / "8.emlx", b"From: no-reply@svc.example\n")
        assert parse_emlx_strict(p).is_bulk is True
        p2 = make_emlx(tmp_path / "9.emlx", b"From: alice@example.com\n")
        assert parse_emlx_strict(p2).is_bulk is False


class TestBodySelection:
    @pytest.mark.parametrize(
        "p0, p1, p2",
        [
            pytest.param(
                (
                    b"Content-Type: multipart/mixed; boundary=XX\n"
                    b"\n"
                    b"--XX\n"
                    b"Content-Type: text/html\n"
                    b"\n"
                    b"<p>URGENT: sign by Friday</p>\n"
                    b"--XX\n"
                    b"Content-Type: text/plain\n"
                    b'Content-Disposition: attachment; filename="notes.txt"\n'
                    b"\n"
                    b"attached notes\n"
                    b"--XX--\n"
                ),
                "URGENT",
                "attached notes",
                id="text_attachment_does_not_hide_html_body",
            ),
            pytest.param(
                (
                    b"Content-Type: multipart/mixed; boundary=YY\n"
                    b"\n"
                    b"--YY\n"
                    b"Content-Type: text/plain\n"
                    b"\n"
                    b"See below.\n"
                    b"--YY\n"
                    b"Content-Type: message/rfc822\n"
                    b"\n"
                    b"Subject: inner\n"
                    b"\n"
                    b"inner text\n"
                    b"--YY--\n"
                ),
                "See below.",
                "inner text",
                id="forwarded_message_text_not_used_as_body",
            ),
        ],
    )
    def test_right_part_is_the_body(self, p0, p1, p2):
        raw = p0
        body = _extract_body_text(email.message_from_bytes(raw))
        assert p1 in body
        assert p2 not in body


class TestUpsert:
    def _fts_count(self, conn):
        return conn.execute("SELECT COUNT(*) FROM emails_fts").fetchone()[0]

    def test_reinsert_does_not_orphan_fts_rows(self, db):
        row = (1, "a", "INBOX", "s", "x@y", "old body", "", None, 0)
        db.execute(INSERT_EMAIL_SQL, row)
        db.execute(INSERT_EMAIL_SQL, (*row[:5], "new body", *row[6:]))
        db.commit()
        assert db.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 1
        assert self._fts_count(db) == 1
        hits = db.execute(
            "SELECT COUNT(*) FROM emails_fts WHERE emails_fts MATCH 'old'"
        ).fetchone()[0]
        assert hits == 0
        db.execute(
            "INSERT INTO emails_fts(emails_fts) VALUES('integrity-check')"
        )

    def test_upsert_email_replaces_attachments_on_right_row(self, db, tmp_path):
        boundary = (
            b"Content-Type: multipart/mixed; boundary=B\n\n"
            b"--B\nContent-Type: text/plain\n\nhi\n"
            b"--B\nContent-Type: application/pdf\n"
            b'Content-Disposition: attachment; filename="a.pdf"\n\n'
            b"PDF\n--B--\n"
        )
        p1 = make_emlx(tmp_path / "1.emlx", b"Subject: one\n" + boundary, b"")
        p2 = make_emlx(tmp_path / "2.emlx", b"Subject: two\n")
        e1, e2 = parse_emlx_strict(p1), parse_emlx_strict(p2)
        r1 = upsert_email(db, e1, "a", "INBOX")
        upsert_email(db, e2, "a", "INBOX")  # moves lastrowid elsewhere
        r1_again = upsert_email(db, e1, "a", "INBOX")
        assert r1_again == r1
        owners = db.execute("SELECT email_rowid FROM attachments").fetchall()
        assert [o[0] for o in owners] == [r1]


class TestSync:
    def test_reparses_changed_file(self, db, mail_dir):
        p = msg_path(mail_dir, "A", "INBOX", msg_id=1)
        make_emlx(p, b"Subject: before\n")
        sync_from_disk(db, mail_dir)
        make_emlx(p, b"Subject: after, longer\n")
        os.utime(p, (p.stat().st_atime, p.stat().st_mtime + 10))
        result = sync_from_disk(db, mail_dir)
        assert result.moved == 1
        subject = db.execute("SELECT subject FROM emails").fetchone()[0]
        assert subject == "after, longer"

    def test_partial_completion_is_reparsed(self, db, mail_dir):
        partial = msg_path(mail_dir, "A", "INBOX", msg_id=5).with_name(
            "5.partial.emlx"
        )
        make_emlx(partial, b"Subject: s\n", b"")
        sync_from_disk(db, mail_dir)
        partial.unlink()
        full = partial.with_name("5.emlx")
        make_emlx(full, b"Subject: s\n", b"now with the full body")
        sync_from_disk(db, mail_dir)
        row = db.execute("SELECT content, emlx_path FROM emails").fetchone()
        assert "full body" in row[0]
        assert row[1] == str(full)

    def test_parse_failures_reach_dlq(self, db, mail_dir):
        bad = msg_path(mail_dir, "A", "INBOX", msg_id=9)
        bad.parent.mkdir(parents=True)
        bad.write_bytes(b"garbage")
        result = sync_from_disk(db, mail_dir)
        assert result.errors == 1
        dlq = db.execute("SELECT error_type FROM failed_index_jobs").fetchall()
        assert [r[0] for r in dlq] == ["malformed"]

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores modes")
    def test_unreadable_dir_does_not_delete_rows(self, db, mail_dir):
        p = msg_path(mail_dir, "A", "INBOX", msg_id=1)
        make_emlx(p, b"Subject: keep me\n")
        sync_from_disk(db, mail_dir)
        locked = mail_dir / "A"
        locked.chmod(0)
        try:
            result = sync_from_disk(db, mail_dir)
        finally:
            locked.chmod(0o755)
        assert result.deleted == 0
        assert result.errors >= 1
        assert db.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 1

    def test_rolling_cap_keeps_newest(self, db, mail_dir, monkeypatch):
        monkeypatch.setattr(
            "apple_mail_mcp.index.sync.get_index_max_emails", lambda: 1
        )
        old = make_emlx(
            msg_path(mail_dir, "A", "INBOX", msg_id=1), b"Subject: old\n"
        )
        os.utime(old, (1_000_000, 1_000_000))
        sync_from_disk(db, mail_dir)
        make_emlx(msg_path(mail_dir, "A", "INBOX", msg_id=2), b"Subject: new\n")
        sync_from_disk(db, mail_dir)
        subjects = [r[0] for r in db.execute("SELECT subject FROM emails")]
        assert subjects == ["new"]

    def test_enforce_mailbox_cap(self, db):
        for i in range(5):
            db.execute(
                "INSERT INTO emails (message_id, account, mailbox, file_mtime)"
                " VALUES (?, 'a', 'm', ?)",
                (i, float(i)),
            )
        enforce_mailbox_cap(db, "a", "m", 2)
        ids = sorted(r[0] for r in db.execute("SELECT message_id FROM emails"))
        assert ids == [3, 4]


class TestWatcher:
    def _watcher(self, db_path: Path, mail_dir: Path, **cfg):
        w = IndexWatcher(db_path)
        w._mail_dir = mail_dir
        w._exclude_mailboxes = cfg.get("exclude_mailboxes", {"Drafts"})
        return w

    def test_watcher_honors_mailbox_exclusions(self, tmp_path, mail_dir):
        db_path = tmp_path / "w.db"
        init_database(db_path).close()
        w = self._watcher(db_path, mail_dir)
        draft = make_emlx(
            msg_path(mail_dir, "A", "[Gmail]", "Drafts", msg_id=1),
            b"Subject: secret draft\n",
        )
        inbox = make_emlx(
            msg_path(mail_dir, "A", "INBOX", msg_id=2), b"Subject: hi\n"
        )
        for p in (draft, inbox):
            loc = parse_emlx_location(p)
            w._pending_adds[loc] = p
        w._process_pending()
        w.stop()
        conn = sqlite3.connect(db_path)
        rows = conn.execute("SELECT mailbox, subject FROM emails").fetchall()
        assert rows == [("INBOX", "hi")]

    def test_truncated_file_is_requeued_not_dropped(self, tmp_path, mail_dir):
        db_path = tmp_path / "w.db"
        init_database(db_path).close()
        w = self._watcher(db_path, mail_dir)
        p = msg_path(mail_dir, "A", "INBOX", msg_id=3)
        p.parent.mkdir(parents=True)
        p.write_bytes(b"500\nSubject: x\n\npartial")
        key = parse_emlx_location(p)
        w._pending_adds[key] = p
        orig = watcher_mod.FILE_RETRY_DELAY_MS
        watcher_mod.FILE_RETRY_DELAY_MS = 0
        try:
            w._process_pending()
        finally:
            watcher_mod.FILE_RETRY_DELAY_MS = orig
        assert key in w._pending_adds  # requeued for next batch
        make_emlx(p, b"Subject: done\n")
        w._process_pending()
        w.stop()
        conn = sqlite3.connect(db_path)
        assert conn.execute("SELECT subject FROM emails").fetchall() == [
            ("done",)
        ]

    def test_partial_rename_delete_event_becomes_update(self, tmp_path):
        p = tmp_path / "Messages" / "9.partial.emlx"
        full = p.with_name("9.emlx")
        full.parent.mkdir()
        full.write_bytes(b"x")
        assert _existing_variant(p) == full
        assert _existing_variant(full) is None

    def test_overflow_triggers_full_sync(self, tmp_path, mail_dir):
        db_path = tmp_path / "w.db"
        init_database(db_path).close()
        w = self._watcher(db_path, mail_dir, exclude_mailboxes=set())
        make_emlx(msg_path(mail_dir, "A", "INBOX", msg_id=4), b"Subject: s\n")
        w._needs_full_sync = True
        w._process_pending()
        w.stop()
        conn = sqlite3.connect(db_path)
        assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 1


class TestMigrations:
    def test_v1_database_upgrades_without_duplicate_column(self, tmp_path):
        db_path = tmp_path / "v1.db"
        conn = sqlite3.connect(db_path)
        conn.executescript(
            "CREATE TABLE schema_version (version INTEGER PRIMARY KEY);"
            "INSERT INTO schema_version VALUES (1);"
            "CREATE TABLE emails (id INTEGER PRIMARY KEY, subject TEXT);"
        )
        conn.commit()
        conn.close()
        conn = init_database(db_path)
        v = conn.execute("SELECT version FROM schema_version").fetchone()[0]
        assert v == SCHEMA_VERSION
        conn.close()

    def test_v5_rows_get_full_mailbox_and_utc_dates(self, tmp_path):
        db_path = tmp_path / "v5.db"
        conn = sqlite3.connect(db_path)
        # v5 schema = current schema minus v6 columns/table.
        v5 = SCHEMA_SQL
        for col in (
            "date_epoch REAL,",
            "sender_name TEXT,",
            "sender_address TEXT,",
            "recipients TEXT,",
            "message_id_header TEXT,",
            "in_reply_to TEXT,",
            "thread_key TEXT,",
            "is_bulk INTEGER DEFAULT 0,",
            "file_size INTEGER,",
            "file_mtime REAL,",
        ):
            v5 = "\n".join(line for line in v5.splitlines() if col not in line)
        v5 = v5.split("CREATE INDEX IF NOT EXISTS idx_emails_epoch")[0] + (
            "CREATE VIRTUAL TABLE IF NOT EXISTS emails_fts USING fts5("
            "subject, sender, content, content='emails', "
            "content_rowid='rowid');"
        )
        conn.executescript(v5)
        conn.execute("INSERT INTO schema_version VALUES (5)")
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox, emlx_path, "
            "date_received) VALUES (1, 'U', '[Gmail]', ?, ?)",
            (
                "/x/Mail/V10/U/[Gmail].mbox/Spam.mbox/Data/Messages/1.emlx",
                "2026-01-05T23:30:00-08:00",
            ),
        )
        conn.commit()
        conn.close()

        conn = init_database(db_path)
        row = conn.execute(
            "SELECT mailbox, date_received, date_epoch FROM emails"
        ).fetchone()
        assert row[0] == "[Gmail]/Spam"
        assert row[1] == "2026-01-06T07:30:00+00:00"
        assert row[2] == pytest.approx(1767684600.0)
        conn.close()


def test_no_thread_leak_from_watcher(tmp_path, mail_dir):
    before = threading.active_count()
    w = IndexWatcher(tmp_path / "x.db")
    w.stop()
    assert threading.active_count() == before


class TestAccountExclusionSafety:
    def test_duplicate_display_names_all_excluded(self):
        m = AccountMap()
        m.load_from_jxa(
            [
                {"name": "Private", "id": "U1"},
                {"name": "Private", "id": "U2"},
                {"name": "Work", "id": "U3"},
            ]
        )
        assert m.names_to_uuids({"Private"}) == {"U1", "U2"}
        assert len(m.get_cached_accounts()) == 3

    def test_strict_resolution_raises_when_mail_unavailable(self, monkeypatch):
        accounts.AccountMap._instance = None

        def boom(_script):
            raise RuntimeError("Automation denied")

        monkeypatch.setattr("apple_mail_mcp.executor.execute_with_core", boom)
        with pytest.raises(accounts.ExclusionUnresolvedError):
            accounts.resolve_excluded_account_uuids({"Private"})

    def test_manager_falls_back_to_persisted_uuids(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "apple_mail_mcp.config.get_index_exclude_accounts",
            lambda: {"Private"},
        )
        mgr = IndexManager(db_path=tmp_path / "i.db")
        monkeypatch.setattr(
            accounts,
            "resolve_excluded_account_uuids",
            lambda names: {"U1"},
        )
        assert mgr._resolve_exclusions() == {"U1"}

        def unavailable(names):
            raise accounts.ExclusionUnresolvedError("no Mail")

        monkeypatch.setattr(
            accounts, "resolve_excluded_account_uuids", unavailable
        )
        assert mgr._resolve_exclusions() == {"U1"}

        # Different configured names: nothing trustworthy saved → fail closed.
        monkeypatch.setattr(
            "apple_mail_mcp.config.get_index_exclude_accounts",
            lambda: {"Other"},
        )
        with pytest.raises(accounts.ExclusionUnresolvedError):
            mgr._resolve_exclusions()
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory", lambda: tmp_path
        )
        assert mgr.sync_updates() == 0
        assert mgr.last_sync_blocked == "exclusions_unresolved"
        mgr.close()


class TestSearchQueries:
    @pytest.fixture
    def idx(self, db):
        rows = [
            (
                1,
                "a",
                "INBOX",
                "Quarterly report",
                "boss@x.com",
                "numbers inside",
            ),
            (2, "a", "[Gmail]/Spam", "Win money", "spam@x.com", "report prize"),
            (3, "a", "Archive/2024", "Old report", "old@x.com", "archive body"),
            (4, "a", "INBOX", "Lunch?", "pal@x.com", "the report is late"),
        ]
        for mid, acct, mb, subj, sender, body in rows:
            db.execute(
                INSERT_EMAIL_SQL,
                (mid, acct, mb, subj, sender, body, "", None, 0),
            )
        db.commit()
        return db

    @pytest.mark.parametrize(
        "query",
        [
            "foo OR",
            "x AND",
            "OR",
            "NOT x",
            "*foo",
            "**",
            "a AND OR b",
            "john@example.com",
            "re: report",
            "c++",
            '""',
            "(",
            "subject:",
        ],
    )
    def test_llm_style_queries_never_raise(self, idx, query):
        search_fts(idx, query)  # must not raise

    def test_operator_between_terms_still_works(self, idx):
        ids = {r.id for r in search_fts(idx, "numbers OR prize")}
        assert ids == {1, 2}

    def test_exclusions_match_nested_paths(self, idx):
        ids = {
            r.id
            for r in search_fts(
                idx, "report", exclude_mailboxes=["Spam", "Archive"]
            )
        }
        assert ids == {1, 4}

    def test_mailbox_filter_accepts_leaf_name(self, idx):
        assert [r.id for r in search_fts(idx, "report", mailbox="spam")] == [2]

    def test_date_filter_uses_instants_not_strings(self, db, monkeypatch):
        monkeypatch.setenv("TZ", "UTC")

        time.tzset()
        try:
            # 23:30 at -08:00 on Jan 5 == 07:30 UTC on Jan 6.
            db.execute(
                INSERT_EMAIL_SQL,
                (
                    9,
                    "a",
                    "INBOX",
                    "late night",
                    "x@y",
                    "tz body",
                    "2026-01-05T23:30:00-08:00",
                    None,
                    0,
                ),
            )
            db.commit()
            assert [r.id for r in search_fts(db, "tz", after="2026-01-06")] == [
                9
            ]
            assert search_fts(db, "tz", before="2026-01-06") == []
        finally:
            monkeypatch.delenv("TZ")
            time.tzset()


def test_search_mailbox_prefers_exact_path(db):
    for mid, mb in ((1, "INBOX"), (2, "Archive/INBOX")):
        db.execute(
            INSERT_EMAIL_SQL,
            (mid, "a", mb, "hello", "x@y", "body", "", None, 0),
        )
    db.commit()
    assert [r.id for r in search_fts(db, "hello", mailbox="inbox")] == [1]


class TestConcurrencyAndQuotes:
    def test_tool_commit_cannot_publish_half_a_sync(self, tmp_path):
        mgr = IndexManager(db_path=tmp_path / "i.db")
        reader = mgr._get_conn()
        with mgr._writer_conn() as w:
            w.execute(
                INSERT_EMAIL_SQL, (1, "a", "INBOX", "s", "x", "b", "", None, 0)
            )
            reader.commit()  # e.g. a DLQ write from a tool call
            other = sqlite3.connect(tmp_path / "i.db")
            assert other.execute("SELECT COUNT(*) FROM emails").fetchone() == (
                0,
            )
            other.close()
            w.rollback()
        mgr.close()

    def test_passive_instance_does_not_migrate(self, tmp_path):
        db_path = tmp_path / "old.db"
        init_database(db_path).close()
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE schema_version SET version = 5")
        conn.commit()
        conn.close()
        with pytest.raises(SchemaUpgradePendingError):
            init_database(db_path, migrate=False)
        conn = sqlite3.connect(db_path)
        assert conn.execute(
            "SELECT version FROM schema_version"
        ).fetchone() == (5,)
        conn.close()

    def test_background_refresh_skips_when_fresh(self, tmp_path):
        mgr = IndexManager(db_path=tmp_path / "i.db")
        conn = mgr._get_conn()

        conn.execute(
            "INSERT INTO sync_state VALUES ('_global', '_sync', ?, 0)",
            (datetime.now().isoformat(),),
        )
        conn.commit()
        assert mgr.maybe_refresh_in_background(max_age_minutes=10) is False
        mgr.index_writer = False
        assert mgr.maybe_refresh_in_background(max_age_minutes=0) is False
        mgr.close()

    @pytest.mark.parametrize(
        "body",
        [
            "Sounds good.\n\nOn Mon, Jan 5, 2026 at 9:00 AM Bob <b@x> "
            "wrote:\n> old",
            "Sounds good.\n-----Original Message-----\nFrom: Bob",
            "Sounds good.\n> quoted line\n>> deeper",
        ],
    )
    def test_strip_quoted(self, body):
        assert strip_quoted_text(body).strip() == "Sounds good."

    def test_strip_quoted_never_empties(self):
        assert strip_quoted_text("> only quotes") == "> only quotes"


def test_external_attachment_ignores_symlinks(tmp_path):
    emlx = tmp_path / "Messages" / "5.partial.emlx"
    emlx.parent.mkdir()
    emlx.write_bytes(b"0\n")
    part = tmp_path / "Attachments" / "5" / "2"
    part.mkdir(parents=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("outside")
    (part / "Mail Attachment.txt").symlink_to(secret)
    assert _find_external_attachment(emlx, 5, 2, "x.txt") is None
    assert _find_external_attachment(emlx, 5, 2, "Mail Attachment.txt") is None
