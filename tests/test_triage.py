"""Tests for triage_inbox / get_emails_batch / get_thread.

A synthetic Envelope Index and FTS index stand in for Mail's data; no
real mailbox, Mail.app, or JXA is touched.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import Client

import apple_mail_mcp.triage as triage_mod
from apple_mail_mcp.index.disk import find_message_file, parse_emlx_strict
from apple_mail_mcp.index.envelope_direct import (
    TriageQuery,
    fetch_triage_candidates,
)
from apple_mail_mcp.index.manager import IndexManager
from apple_mail_mcp.index.schema import upsert_email
from apple_mail_mcp.server import get_email, get_email_links, mcp
from apple_mail_mcp.triage import (
    get_emails_batch,
    get_thread,
    infer_my_addresses,
    triage_inbox,
)
from apple_mail_mcp.triage_core import (
    _bulk_verdict,
    decode_cursor,
    encode_cursor,
    parse_since,
    priority_bucket,
    score_message,
)

NOW = time.time()
ACC_W, ACC_P = "UUID-WORK", "UUID-PERS"


def _make_envelope(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE subjects (ROWID INTEGER PRIMARY KEY, subject TEXT);
        CREATE TABLE addresses (
            ROWID INTEGER PRIMARY KEY, address TEXT, comment TEXT);
        CREATE TABLE mailboxes (ROWID INTEGER PRIMARY KEY, url TEXT);
        CREATE TABLE messages (
            ROWID INTEGER PRIMARY KEY, message_id INTEGER, sender INTEGER,
            subject INTEGER, date_received INTEGER, mailbox INTEGER,
            read INTEGER DEFAULT 0, flagged INTEGER DEFAULT 0,
            deleted INTEGER DEFAULT 0, conversation_id INTEGER);
        CREATE TABLE labels (message_id INTEGER, mailbox_id INTEGER);
        """
    )
    conn.executemany(
        "INSERT INTO mailboxes VALUES (?, ?)",
        [
            (1, f"imap://{ACC_W}/INBOX"),
            (2, f"imap://{ACC_W}/Archive/INBOX"),
            (3, f"imap://{ACC_P}/%5BGmail%5D/All%20Mail"),
            (4, f"imap://{ACC_P}/INBOX"),
            (5, f"imap://{ACC_P}/%5BGmail%5D/Spam"),
        ],
    )
    conn.executemany(
        "INSERT INTO addresses VALUES (?, ?, ?)",
        [
            (1, "boss@work.example", "The Boss"),
            (2, "news@shop.example", "Shop"),
            (3, "friend@example.com", "Friend"),
            (4, "spam@bad.example", ""),
            (5, "me@work.example", "Me"),
        ],
    )
    conn.executemany(
        "INSERT INTO subjects VALUES (?, ?)",
        [
            (i, s)
            for i, s in enumerate(
                [
                    "",
                    "Need sign-off?",
                    "Sale!",
                    "Dinner",
                    "WIN",
                    "Old archived",
                    "Read but flagged",
                ],
                start=0,
            )
        ],
    )
    msgs = [
        # rowid, sender, subject, age_h, mailbox, read, flagged, deleted
        (101, 1, 1, 1, 1, 0, 0, 0),  # work inbox, unread, from boss
        (102, 2, 2, 2, 1, 0, 0, 0),  # work inbox, newsletter
        (103, 3, 3, 3, 3, 0, 0, 0),  # gmail: All Mail + INBOX label
        (104, 4, 4, 4, 5, 0, 0, 0),  # gmail spam
        (105, 1, 5, 5, 2, 0, 0, 0),  # Archive/INBOX (must not be "INBOX")
        (106, 3, 6, 50, 1, 1, 1, 0),  # read+flagged, 2 days old
        (107, 3, 3, 1, 1, 0, 0, 1),  # deleted
        (108, 3, 3, 1, 1, 1, 0, 0),  # read, not flagged
    ]
    for rowid, sender, subj, age, mbox, read, flagged, deleted in msgs:
        conn.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                rowid,
                rowid,
                sender,
                subj,
                int(NOW - age * 3600),
                mbox,
                read,
                flagged,
                deleted,
                rowid // 2,
            ),
        )
    conn.execute("INSERT INTO labels VALUES (103, 4)")
    conn.commit()
    conn.close()


def _set_automated(env: Path, values: dict[int, int]) -> None:
    """Add Mail's automated_conversation column (newer Mail versions)."""
    conn = sqlite3.connect(env)
    conn.execute(
        "ALTER TABLE messages ADD COLUMN automated_conversation "
        "INTEGER DEFAULT 0"
    )
    for rowid, value in values.items():
        conn.execute(
            "UPDATE messages SET automated_conversation = ? WHERE ROWID = ?",
            (value, rowid),
        )
    conn.commit()
    conn.close()


def _add_my_reply(env: Path, conversation_id: int, mailbox: int = 2) -> None:
    """A message from me@work.example in the given Mail conversation."""
    conn = sqlite3.connect(env)
    conn.execute(
        "INSERT INTO messages (ROWID, message_id, sender, subject, "
        "date_received, mailbox, read, flagged, deleted, conversation_id) "
        "VALUES (301, 301, 5, 1, ?, ?, 1, 0, 0, ?)",
        (int(NOW - 30 * 86400), mailbox, conversation_id),
    )
    conn.commit()
    conn.close()


def _emlx(path: Path, headers: str, body: str = "body") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    mime = (headers + "\n" + body).encode()
    path.write_bytes(f"{len(mime)}\n".encode() + mime)
    return path


@pytest.fixture
def env_dir(tmp_path: Path):
    mail_dir = tmp_path / "Mail" / "V10"
    (mail_dir / "MailData").mkdir(parents=True)
    _make_envelope(mail_dir / "MailData" / "Envelope Index")
    return mail_dir


@pytest.fixture
def index(tmp_path: Path, env_dir: Path):
    mgr = IndexManager(db_path=tmp_path / "index.db")
    conn = mgr._get_conn()
    specs = [
        (
            ACC_W,
            "INBOX",
            101,
            "From: The Boss <boss@work.example>\nTo: me@work.example\n"
            "Subject: Need sign-off?\nMessage-ID: <t1-b@x>\n"
            "Date: Tue, 10 Nov 2026 10:00:00 +0000\n"
            "In-Reply-To: <t1-a@x>\nReferences: <t1-a@x>",
            "Can you approve the budget by Friday?",
        ),
        (
            ACC_W,
            "INBOX",
            102,
            "From: Shop <news@shop.example>\nTo: me@work.example\n"
            "Subject: Sale!\nList-Unsubscribe: <mailto:u@shop.example>",
            "50% off everything",
        ),
        (
            ACC_W,
            "Sent",
            201,
            "From: Me <me@work.example>\nTo: boss@work.example\n"
            "Subject: Budget\nMessage-ID: <t1-a@x>\n"
            "Date: Mon, 09 Nov 2026 10:00:00 +0000",
            "Here is the budget.",
        ),
        (
            ACC_W,
            "Sent",
            202,
            "From: Me <me@work.example>\nTo: x@y.z\nSubject: a",
            "x",
        ),
        (
            ACC_W,
            "Sent",
            203,
            "From: Me <me@work.example>\nTo: x@y.z\nSubject: b",
            "x",
        ),
    ]
    for acct, mbox, mid, headers, body in specs:
        p = (
            env_dir
            / acct
            / f"{mbox}.mbox"
            / "Data"
            / "Messages"
            / f"{mid}.emlx"
        )
        upsert_email(
            conn, parse_emlx_strict(_emlx(p, headers, body)), acct, mbox
        )
    conn.execute(
        "INSERT INTO sync_state VALUES ('_global', '_sync', ?, 0)",
        (time.strftime("%Y-%m-%dT%H:%M:%S"),),
    )
    conn.commit()
    yield mgr
    mgr.close()


def _acct_map():
    m = MagicMock()
    m.get_cached_accounts.return_value = [
        {"name": "Work", "id": ACC_W},
        {"name": "Personal", "id": ACC_P},
    ]
    m.ensure_loaded = AsyncMock()
    m.names_to_uuids.return_value = set()
    m.name_to_all_uuids.side_effect = lambda n: {
        "Work": [ACC_W],
        "Personal": [ACC_P],
    }.get(n, [])
    m.uuid_to_name.side_effect = lambda u: {
        ACC_W: "Work",
        ACC_P: "Personal",
    }.get(u, u)
    return m


@pytest.fixture
def server_env(env_dir, index, monkeypatch):
    monkeypatch.setenv("APPLE_MAIL_TRIAGE_MAILBOXES", "INBOX")
    monkeypatch.delenv("APPLE_MAIL_MY_ADDRESSES", raising=False)
    with (
        patch(
            "apple_mail_mcp.index.disk.find_mail_directory",
            return_value=env_dir,
        ),
        patch("apple_mail_mcp.server._get_index_manager", return_value=index),
        patch(
            "apple_mail_mcp.server._get_account_map", return_value=_acct_map()
        ),
    ):
        yield


class TestHelpers:
    def test_parse_since_relative_and_checkpoint(self):
        assert parse_since("24h", now=100_000) == 100_000 - 86400
        assert parse_since("2w", now=2_000_000) == 2_000_000 - 14 * 86400
        assert parse_since("ck:1234.5") == 1234.5
        assert parse_since(None) is None
        with pytest.raises(ValueError):
            parse_since("yesterday-ish")

    @pytest.mark.parametrize(
        ("headers", "mail", "expected"),
        [
            (None, None, None),
            (None, False, False),
            (None, True, True),
            (False, None, False),
            (False, False, False),
            (False, True, True),
            (True, None, True),
            (True, False, True),
            (True, True, True),
        ],
    )
    def test_bulk_verdict_merges_sources(self, headers, mail, expected):
        assert _bulk_verdict(headers, mail) is expected

    def test_cursor_roundtrip(self):
        assert decode_cursor(encode_cursor(1.5, 42)) == (1.5, 42)
        with pytest.raises(ValueError):
            decode_cursor("garbage!")

    def test_score_signals_are_explained(self):
        score, signals = score_message(
            read=False,
            flagged=True,
            age_hours=2,
            sender_address="ceo@corp.example",
            is_bulk=False,
            addressed_to_me=True,
            in_my_thread=True,
            asks_question=True,
            has_attachments=False,
            vip_senders={"@corp.example"},
            my_addresses={"me@corp.example"},
        )
        assert {
            "flagged",
            "vip_sender",
            "addressed_to_me",
            "in_thread_i_joined",
            "unread",
            "asks_question",
            "last_24h",
        } <= set(signals)
        assert priority_bucket(score) == "high"
        bulk_score, bulk_signals = score_message(
            read=False,
            flagged=False,
            age_hours=2,
            sender_address="n@x",
            is_bulk=True,
            addressed_to_me=None,
            in_my_thread=False,
            asks_question=False,
            has_attachments=False,
            vip_senders=set(),
            my_addresses=set(),
        )
        assert "bulk_or_automated" in bulk_signals
        assert priority_bucket(bulk_score) == "low"


class TestEnvelopeCandidates:
    def test_inbox_across_accounts_with_gmail_labels(self, env_dir):
        rows = fetch_triage_candidates(
            env_dir / "MailData" / "Envelope Index", TriageQuery()
        )
        ids = [r.message_id for r in rows]
        # 103 is in INBOX only via its Gmail label; 105 lives in
        # Archive/INBOX and 104 in Spam; 107 is deleted; 108 is read.
        assert ids == [101, 102, 103, 106]

    def test_star_mailboxes_skip_spam_and_keep_archive(self, env_dir):
        rows = fetch_triage_candidates(
            env_dir / "MailData" / "Envelope Index",
            TriageQuery(mailbox_names=()),
        )
        ids = {r.message_id for r in rows}
        assert 104 not in ids and 105 in ids

    def test_keyset_pagination_has_no_gaps_or_repeats(self, env_dir):
        env = env_dir / "MailData" / "Envelope Index"
        seen, before = [], None
        while True:
            rows = fetch_triage_candidates(
                env,
                TriageQuery(limit=1, before=before),
            )
            if not rows:
                break
            seen.extend(r.message_id for r in rows)
            before = (rows[-1].date_epoch, rows[-1].message_id)
        assert seen == [101, 102, 103, 106]

    def test_since_drops_older_mail(self, env_dir):
        env = env_dir / "MailData" / "Envelope Index"
        rows = fetch_triage_candidates(
            env, TriageQuery(since_epoch=parse_since("4h", NOW))
        )
        # 106 is 50 hours old; the rest arrived within 4 hours.
        assert [r.message_id for r in rows] == [101, 102, 103]
        rows = fetch_triage_candidates(
            env, TriageQuery(since_epoch=parse_since("2w", NOW))
        )
        assert [r.message_id for r in rows] == [101, 102, 103, 106]

    def test_automated_is_none_without_mail_column(self, env_dir):
        rows = fetch_triage_candidates(
            env_dir / "MailData" / "Envelope Index", TriageQuery()
        )
        assert {r.automated for r in rows} == {None}

    def test_automated_read_from_mail(self, env_dir):
        env = env_dir / "MailData" / "Envelope Index"
        _set_automated(env, {102: 2, 103: 1})
        rows = {
            r.message_id: r.automated
            for r in fetch_triage_candidates(env, TriageQuery())
        }
        assert rows == {101: False, 102: True, 103: True, 106: False}

    def test_in_my_conversation_flag(self, env_dir):
        env = env_dir / "MailData" / "Envelope Index"
        _add_my_reply(env, conversation_id=101 // 2)
        rows = fetch_triage_candidates(
            env, TriageQuery(my_addresses=("me@work.example",))
        )
        assert {r.message_id for r in rows if r.in_my_conversation} == {101}
        rows = fetch_triage_candidates(env, TriageQuery())
        assert not any(r.in_my_conversation for r in rows)

    def test_reply_in_excluded_account_does_not_count(self, env_dir):
        env = env_dir / "MailData" / "Envelope Index"
        # My reply lives only in the Personal account's INBOX.
        _add_my_reply(env, conversation_id=101 // 2, mailbox=4)
        mine = ("me@work.example",)
        rows = fetch_triage_candidates(env, TriageQuery(my_addresses=mine))
        assert {r.message_id for r in rows if r.in_my_conversation} == {101}
        rows = fetch_triage_candidates(
            env,
            TriageQuery(my_addresses=mine, exclude_account_uuids=(ACC_P,)),
        )
        assert not any(r.in_my_conversation for r in rows)

    def test_sender_names_and_account_exclusion(self, env_dir):
        rows = fetch_triage_candidates(
            env_dir / "MailData" / "Envelope Index",
            TriageQuery(exclude_account_uuids=(ACC_P,)),
        )
        assert {r.account_uuid for r in rows} == {ACC_W}
        assert rows[0].sender_name == "The Boss"


class TestTriageInbox:
    async def test_ranks_boss_over_newsletter_with_signals(self, server_env):
        out = await triage_inbox()
        by_id = {m["id"]: m for m in out["messages"]}
        boss, news = by_id[101], by_id[102]
        assert out["messages"][0]["id"] in (101, 106)
        assert boss["score"] > news["score"]
        assert "in_thread_i_joined" in boss["signals"]
        assert "addressed_to_me" in boss["signals"]
        assert "bulk_or_automated" in news["signals"]
        assert boss["account"] == "Work"
        assert boss["from"] == "The Boss"
        assert "approve the budget" in boss["snippet"]
        assert out["notice"].startswith("Subjects, senders")
        assert out["checkpoint"].startswith("ck:")
        assert out["index_age_minutes"] is not None

    async def test_checkpoint_returns_only_newer_mail(self, server_env):
        first = await triage_inbox()
        again = await triage_inbox(since=first["checkpoint"])
        assert again["messages"] == []

    async def test_exclude_bulk_keeps_flagged(self, server_env):
        out = await triage_inbox(include_bulk=False)
        assert 102 not in {m["id"] for m in out["messages"]}

    async def test_since_filters_and_reports_cutoff(self, server_env):
        out = await triage_inbox(since="4h")
        assert {m["id"] for m in out["messages"]} == {101, 102, 103}
        assert out["since"] is not None
        assert (
            abs(
                datetime.fromisoformat(out["since"]).timestamp()
                - (time.time() - 4 * 3600)
            )
            < 60
        )
        assert (await triage_inbox())["since"] is None
        wide = await triage_inbox(since="2w")
        assert {m["id"] for m in wide["messages"]} == {101, 102, 103, 106}

    async def test_mail_automated_flag_marks_unindexed_mail_bulk(
        self, server_env, env_dir
    ):
        # 103 is not in the search index, so only Mail's verdict can
        # mark it. 101 has Mail's verdict "human" and no bulk headers.
        _set_automated(env_dir / "MailData" / "Envelope Index", {103: 2})
        by_id = {m["id"]: m for m in (await triage_inbox())["messages"]}
        assert "bulk_or_automated" in by_id[103]["signals"]
        assert "bulk_or_automated" not in by_id[101]["signals"]
        # 102's List-Unsubscribe header still counts when Mail says 0.
        assert "bulk_or_automated" in by_id[102]["signals"]
        kept = await triage_inbox(include_bulk=False)
        assert {m["id"] for m in kept["messages"]} == {101, 106}

    async def test_exclude_bulk_keeps_vip_and_threads_i_joined(
        self, server_env, env_dir, monkeypatch
    ):
        env = env_dir / "MailData" / "Envelope Index"
        _set_automated(env, {102: 2, 103: 2})
        with sqlite3.connect(env) as c:  # own conversation (not 102's)
            c.execute(
                "UPDATE messages SET conversation_id = 999 WHERE ROWID = 103"
            )
        _add_my_reply(env, conversation_id=999)
        monkeypatch.setenv("APPLE_MAIL_VIP_SENDERS", "@shop.example")
        out = await triage_inbox(include_bulk=False)
        by_id = {m["id"]: m for m in out["messages"]}
        # 102: VIP, despite its List-Unsubscribe header and Mail's
        # verdict; 103: automated, but in a Mail conversation I wrote
        # in (it is not in the search index at all).
        assert sorted(by_id) == [101, 102, 103, 106]
        assert "vip_sender" in by_id[102]["signals"]
        assert "in_thread_i_joined" in by_id[103]["signals"]
        monkeypatch.delenv("APPLE_MAIL_VIP_SENDERS")
        out = await triage_inbox(include_bulk=False)
        assert sorted(m["id"] for m in out["messages"]) == [101, 103, 106]

    async def test_exclude_bulk_keeps_thread_known_only_to_index(
        self, server_env, env_dir
    ):
        # Mail says 101 is automated and Mail's conversation holds no
        # reply of mine; the search index links it to my Sent 201.
        _set_automated(env_dir / "MailData" / "Envelope Index", {101: 2})
        out = await triage_inbox(include_bulk=False)
        by_id = {m["id"]: m for m in out["messages"]}
        assert 101 in by_id
        assert "in_thread_i_joined" in by_id[101]["signals"]

    async def test_reply_in_hidden_account_leaves_no_trace(
        self, server_env, env_dir, monkeypatch
    ):
        env = env_dir / "MailData" / "Envelope Index"
        _set_automated(env, {102: 2})
        with sqlite3.connect(env) as c:
            c.execute(
                "UPDATE messages SET conversation_id = 999 WHERE ROWID = 102"
            )
        _add_my_reply(env, conversation_id=999, mailbox=4)  # Personal
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "Personal")
        acct = _acct_map()
        acct.names_to_uuids.side_effect = lambda names: (
            {ACC_P} if "Personal" in names else set()
        )
        with patch("apple_mail_mcp.server._get_account_map", return_value=acct):
            kept = await triage_inbox(include_bulk=False)
            assert 102 not in {m["id"] for m in kept["messages"]}
            everything = await triage_inbox()
        news = {m["id"]: m for m in everything["messages"]}[102]
        assert "in_thread_i_joined" not in news["signals"]

    async def test_stale_hidden_account_rows_in_index_do_not_count(
        self, server_env, env_dir, index, monkeypatch
    ):
        # Personal was indexed before it was excluded: its Sent reply
        # (thread <hidden@x>) and its owner address are still in the
        # search index. Neither may influence visible results.
        conn = index._get_conn()
        for mid in (401, 402, 403, 404):
            path = (
                env_dir
                / ACC_P
                / "Sent.mbox"
                / "Data"
                / "Messages"
                / f"{mid}.emlx"
            )
            upsert_email(
                conn,
                parse_emlx_strict(
                    _emlx(
                        path,
                        "From: Hidden <hidden@personal.example>\n"
                        "To: news@shop.example\nSubject: re",
                        "x",
                    )
                ),
                ACC_P,
                "Sent",
            )
        conn.execute(
            "UPDATE emails SET thread_key = '<hidden@x>', "
            "sender_address = 'me@work.example' WHERE message_id = 401"
        )
        conn.execute(
            "UPDATE emails SET thread_key = '<hidden@x>' WHERE message_id = 102"
        )
        conn.commit()
        _set_automated(env_dir / "MailData" / "Envelope Index", {102: 2})

        assert "hidden@personal.example" in infer_my_addresses(conn)
        assert "hidden@personal.example" not in infer_my_addresses(
            conn, {ACC_P}
        )
        # Not excluded: the Personal reply counts.
        out = await triage_inbox(include_bulk=False)
        assert 102 in {m["id"] for m in out["messages"]}

        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "Personal")
        acct = _acct_map()
        acct.names_to_uuids.side_effect = lambda names: (
            {ACC_P} if "Personal" in names else set()
        )
        with patch("apple_mail_mcp.server._get_account_map", return_value=acct):
            kept = await triage_inbox(include_bulk=False)
            everything = await triage_inbox()
        assert 102 not in {m["id"] for m in kept["messages"]}
        news = {m["id"]: m for m in everything["messages"]}[102]
        assert "in_thread_i_joined" not in news["signals"]

    async def test_exclude_bulk_fills_pages_without_gaps(
        self, server_env, env_dir, monkeypatch
    ):
        monkeypatch.setattr(triage_mod, "SCAN_BATCH", 1)
        _set_automated(env_dir / "MailData" / "Envelope Index", {102: 2})
        seen, cursor = [], None
        for _ in range(10):
            page = await triage_mod.triage_inbox(
                include_bulk=False, limit=1, sort="newest", cursor=cursor
            )
            seen.extend(m["id"] for m in page["messages"])
            cursor = page["next_cursor"]
            if not cursor:
                break
        # 102 (bulk) is skipped inside a page, never leaving it empty.
        assert seen == [101, 103, 106]

    async def test_scan_cap_returns_cursor_to_resume(
        self, server_env, env_dir, monkeypatch
    ):
        monkeypatch.setattr(triage_mod, "SCAN_BATCH", 1)
        monkeypatch.setattr(triage_mod, "MAX_SCAN_ROWS", 1)
        _set_automated(env_dir / "MailData" / "Envelope Index", {102: 2})
        first = await triage_mod.triage_inbox(
            include_bulk=False, limit=1, sort="newest"
        )
        assert [m["id"] for m in first["messages"]] == [101]
        capped = await triage_mod.triage_inbox(
            include_bulk=False, limit=1, cursor=first["next_cursor"]
        )
        # Only 102 was scanned (bulk); the cursor resumes after it.
        assert capped["messages"] == [] and capped["next_cursor"]
        after = await triage_mod.triage_inbox(
            include_bulk=False, limit=1, cursor=capped["next_cursor"]
        )
        assert [m["id"] for m in after["messages"]] == [103]

    async def test_account_filter(self, server_env):
        out = await triage_inbox(accounts=["Personal"])
        assert [m["id"] for m in out["messages"]] == [103]

    async def test_cursor_pages(self, server_env):
        page1 = await triage_inbox(limit=2, sort="newest")
        assert page1["next_cursor"]
        page2 = await triage_inbox(
            limit=2, sort="newest", cursor=page1["next_cursor"]
        )
        ids = [m["id"] for m in page1["messages"] + page2["messages"]]
        assert ids == [101, 102, 103, 106]

    async def test_hidden_account_requested_returns_nothing(
        self, server_env, monkeypatch
    ):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "Personal")
        out = await triage_inbox(accounts=["Personal"])
        assert out["messages"] == []

    async def test_no_full_disk_access_gives_actionable_error(self, server_env):
        with (
            patch(
                "apple_mail_mcp.index.envelope_direct.locate",
                side_effect=PermissionError("denied"),
            ),
            pytest.raises(RuntimeError, match="Full Disk Access"),
        ):
            await triage_inbox()


class TestBatchAndThread:
    async def test_batch_reads_and_reports_missing(self, server_env):
        out = await get_emails_batch([101, 999], max_chars=10)
        assert [e["id"] for e in out["emails"]] == [101]
        email = out["emails"][0]
        assert email["content_truncated"] is True
        assert email["read"] is False  # live state from Envelope Index
        assert out["errors"] == [{"id": 999, "error": "not found in index"}]

    async def test_thread_includes_my_sent_reply(self, server_env):
        out = await get_thread(101)
        assert [m["id"] for m in out["messages"]] == [201, 101]
        assert out["messages"][0]["from_me"] is True
        assert out["last_from_me"] is False
        assert out["awaiting_my_reply"] is True

    async def test_thread_ignores_excluded_account_rows(
        self, server_env, env_dir, index, monkeypatch
    ):
        # Stale rows of Personal (indexed before it was excluded): an
        # older message in the same thread, a row sharing 101's numeric
        # id, and a Personal-only message (501) used as a seed.
        conn = index._get_conn()
        stale = [
            (500, "Date: Sun, 01 Nov 2026 10:00:00 +0000"),
            (101, "Date: Wed, 11 Nov 2026 10:00:00 +0000"),
            (501, "Date: Thu, 12 Nov 2026 10:00:00 +0000"),
        ]
        for mid, date in stale:
            path = (
                env_dir
                / ACC_P
                / "INBOX.mbox"
                / "Data"
                / "Messages"
                / f"{mid}.emlx"
            )
            upsert_email(
                conn,
                parse_emlx_strict(
                    _emlx(
                        path,
                        "From: X <x@hidden.example>\nTo: y@hidden.example\n"
                        f"Subject: hidden\nMessage-ID: <h{mid}@x>\n{date}\n"
                        "References: <t1-a@x>",
                    )
                ),
                ACC_P,
                "INBOX",
            )
        conn.commit()
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "Personal")
        acct = _acct_map()
        acct.names_to_uuids.side_effect = lambda names: (
            {ACC_P} if "Personal" in names else set()
        )
        with patch("apple_mail_mcp.server._get_account_map", return_value=acct):
            # The hidden older row must not use up the limit.
            first = await get_thread(101, limit=1)
            assert [m["id"] for m in first["messages"]] == [201]
            out = await get_thread(101)
            assert [m["id"] for m in out["messages"]] == [201, 101]
            # The hidden row with id 101 must not stand in for the
            # visible one when judging the last message.
            assert out["awaiting_my_reply"] is True
            with pytest.raises(ValueError):
                await get_thread(501)


class TestMailNewerThanTheIndex:
    """Ids from triage_inbox open before the next sync indexes them."""

    @pytest.fixture
    def new_mail(self, env_dir):
        """On disk and in the Envelope Index, but never indexed."""

        def write(account: str, mailbox: str, name: str) -> None:
            box = env_dir / account
            for part in mailbox.split("/"):
                box = box / f"{part}.mbox"
            _emlx(
                box / "STORE-GUID" / "Data" / "Messages" / name,
                "From: a@b.example\nSubject: Just in\nContent-Type: text/html",
                '<a href="https://example.com/new">open</a>',
            )

        write(ACC_W, "Archive/INBOX", "105.partial.emlx")
        write(ACC_W, "INBOX", "107.emlx")  # marked deleted by Mail
        write(ACC_P, "[Gmail]/All Mail", "103.emlx")
        write(ACC_P, "[Gmail]/Spam", "104.emlx")

    async def test_every_read_tool_opens_it_without_mail_app(
        self, server_env, new_mail
    ):
        # conftest fails the test on any osascript call.
        assert (await get_email(105))["subject"] == "Just in"
        links = await get_email_links(105)
        assert links["links"][0]["url"] == "https://example.com/new"
        out = await get_emails_batch([105, 103])
        assert out["errors"] == []
        assert [e["mailbox"] for e in out["emails"]] == [
            "Archive/INBOX",
            "[Gmail]/All Mail",
        ]

    async def test_hidden_account_stays_hidden(
        self, server_env, new_mail, monkeypatch
    ):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "Personal")
        acct = _acct_map()
        acct.names_to_uuids.side_effect = lambda names: (
            {ACC_P} if "Personal" in names else set()
        )
        jxa = AsyncMock(side_effect=RuntimeError("Message not found"))
        with (
            patch("apple_mail_mcp.server._get_account_map", return_value=acct),
            patch("apple_mail_mcp.server.execute_with_core_async", jxa),
        ):
            # Indistinguishable from an id that doesn't exist.
            for tool in (get_email, get_email_links):
                seen = []
                for mid in (103, 999):
                    jxa.reset_mock()
                    with pytest.raises(ValueError) as e:
                        await tool(mid)
                    text = str(e.value).replace(str(mid), "N")
                    seen.append((text, jxa.await_count))
                assert seen[0] == seen[1]
            out = await get_emails_batch([103])
        assert out["emails"] == []
        assert out["errors"] == [{"id": 103, "error": "not found in index"}]

    def test_filters_and_exclusions_apply(
        self, server_env, new_mail, index, monkeypatch
    ):
        assert index.find_email_path(105, account=ACC_W, mailbox="inbox")
        assert index.find_email_path(105, account=ACC_P) is None
        assert index.find_email_path(105, mailbox="Sent") is None
        assert index.find_email_path(105, indexed_only=True) is None
        assert index.find_email_path(107) is None  # deleted in Mail
        assert index.find_email_path(104)
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_MAILBOXES", "Spam")
        assert index.find_email_path(104) is None

    def test_finished_download_is_found_under_its_new_name(
        self, server_env, new_mail, index
    ):
        old = index.find_email_path(105)
        conn = index._get_conn()
        upsert_email(conn, parse_emlx_strict(old), ACC_W, "Archive/INBOX")
        conn.commit()
        new = old.rename(old.with_name("105.emlx"))
        assert index.find_email_path(105) == new
        assert index.find_email_path(105, indexed_only=True) == old


class TestFindMessageFile:
    @pytest.mark.parametrize(
        ("message_id", "shard"),
        [(999, ""), (1000, "1"), (12345, "2/1"), (123456, "3/2/1")],
    )
    def test_shards(self, tmp_path, message_id, shard):
        folder = tmp_path / "A" / "INBOX.mbox" / "G" / "Data" / shard
        path = folder / "Messages" / f"{message_id}.emlx"
        path.parent.mkdir(parents=True)
        path.touch()
        assert find_message_file(tmp_path, "A", "INBOX", message_id) == path
        assert find_message_file(tmp_path, "A", "INBOX", 7) is None
        assert find_message_file(tmp_path, "A", "Gone", message_id) is None

    def test_mailbox_name_cannot_leave_the_store(self, tmp_path):
        store = tmp_path / "V10"
        (store / "A").mkdir(parents=True)
        _emlx(
            tmp_path / "x.mbox" / "G" / "Data" / "Messages" / "1.emlx",
            "From: a@b",
        )
        assert find_message_file(store, "A", "../../x", 1) is None
        assert find_message_file(store, "..", "x", 1) is None


class TestOverMcpProtocol:
    async def test_tools_listed_and_callable_via_client(self, server_env):
        async with Client(mcp.server) as client:
            tools = {t.name: t for t in await client.list_tools()}
            assert {"triage_inbox", "get_emails_batch", "get_thread"} <= set(
                tools
            )
            assert all(t.annotations.readOnlyHint for t in tools.values())
            init = client.initialize_result
            assert "untrusted" in (init.instructions or "")

            res = await client.call_tool("triage_inbox", {"limit": 10})
            data = res.structured_content or res.data
            assert data["messages"][0]["signals"]
            assert data["notice"]

            batch = await client.call_tool(
                "get_emails_batch", {"message_ids": [101]}
            )
            assert batch.structured_content["emails"][0]["id"] == 101
