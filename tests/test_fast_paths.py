"""The fast paths must give the same answers as the slow ones they replace."""

from __future__ import annotations

import asyncio
import itertools
import os
import random
import sqlite3
import time
from concurrent import futures
from pathlib import Path
from unittest.mock import patch

import pytest

from apple_mail_mcp import config
from apple_mail_mcp.index import bulk_parse
from apple_mail_mcp.index.accounts import _CACHE_TTL, AccountMap
from apple_mail_mcp.index.bulk_parse import parse_store
from apple_mail_mcp.index.manager import IndexManager
from apple_mail_mcp.index.schema import (
    EMAIL_INDEXES,
    init_database,
    set_meta,
    trim_replication_log,
    upgrade_storage,
)
from apple_mail_mcp.index.search import (
    _FEW_MATCHES,
    indexed_mailboxes,
    local_day_start_epoch,
    search_fts,
)
from apple_mail_mcp.index.sync import sync_from_disk
from tests.helpers import disk_inventory, scan_paths


def write_emlx(mail: Path, mailbox: str, mid: int, body: str = "hello"):
    box = mail / "ACC"
    for part in mailbox.split("/"):
        box = box / f"{part}.mbox"
    path = box / "Data" / "Messages" / f"{mid}.emlx"
    path.parent.mkdir(parents=True, exist_ok=True)
    mime = (
        f"From: P{mid % 7} <p{mid % 7}@x.example>\nSubject: Note {mid}\n"
        f"Message-ID: <{mid}@x>\nDate: Tue, 10 Nov 2026 10:00:00 +0000\n\n"
        f"{body} {mid}"
    ).encode()
    path.write_bytes(f"{len(mime)}\n".encode() + mime)
    return path


@pytest.fixture
def db(tmp_path):
    conn = init_database(tmp_path / "fast.db")
    yield conn
    conn.close()


@pytest.fixture
def mail(tmp_path):
    d = tmp_path / "Mail" / "V10"
    d.mkdir(parents=True)
    return d


def fts_ok(conn: sqlite3.Connection) -> bool:
    """True when the FTS index matches the emails table exactly."""
    try:
        conn.execute(
            "INSERT INTO emails_fts(emails_fts, rank) "
            "VALUES('integrity-check', 1)"
        )
    except sqlite3.DatabaseError:
        return False
    return True


# --------------------------------------------------------------- parsing


class TestParseStore:
    @pytest.fixture
    def store(self, mail, monkeypatch):
        monkeypatch.setattr(bulk_parse, "_MIN_PARALLEL_FILES", 100)
        for mid in range(300):
            write_emlx(mail, "INBOX" if mid % 3 else "Work/Clients", mid)
        bad = write_emlx(mail, "INBOX", 999)
        bad.write_bytes(b"not a length\ngarbage")
        return mail

    def test_parallel_matches_serial_in_order(self, store):
        serial = list(parse_store(store))
        parallel = list(parse_store(store, workers=2))
        assert parallel == serial
        assert len(serial) == 301
        assert sum(p.failure is not None for p in serial) == 1

    def test_worker_death_falls_back_without_losing_mail(
        self, store, monkeypatch, caplog
    ):
        serial = list(parse_store(store))

        real = futures.ProcessPoolExecutor

        class Dying(real):
            def submit(self, fn, *args):
                return super().submit(os._exit, 1)

        monkeypatch.setattr(futures, "ProcessPoolExecutor", Dying)
        assert list(parse_store(store, workers=2)) == serial
        assert "Parser workers died" in caplog.text

    def test_closing_early_does_not_hang(self, store):
        gen = parse_store(store, workers=2)
        next(gen)
        gen.close()


def test_attachments_folder_is_not_mail(mail):
    """A forwarded .emlx saved as an attachment is not a mailbox message."""
    real = write_emlx(mail, "INBOX", 1)
    saved = real.parent.parent / "Attachments" / "1" / "2" / "77.emlx"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(real.read_bytes())
    # A mailbox that happens to be called Attachments is ordinary mail.
    named = write_emlx(mail, "Attachments", 5)
    assert {k[2] for k in disk_inventory(mail)} == {1, 5}
    assert set(map(str, scan_paths(mail))) == {str(real), str(named)}


# --------------------------------------------------------------- storage


def _index_names(conn, kind):
    return {
        r[0]: r[1] or ""
        for r in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = ?", (kind,)
        )
    }


def test_upgrade_storage_on_an_index_from_an_older_release(db):
    for name in EMAIL_INDEXES:
        db.execute(f"DROP INDEX {name}")
    db.execute("CREATE INDEX idx_emails_path ON emails(emlx_path)")
    db.execute("DROP TRIGGER emails_au")
    db.executescript(
        """CREATE TRIGGER emails_au AFTER UPDATE ON emails BEGIN
        INSERT INTO emails_fts(emails_fts, rowid, subject, sender, content)
        VALUES('delete', old.rowid, old.subject, old.sender, old.content);
        INSERT INTO emails_fts(rowid, subject, sender, content)
        VALUES (new.rowid, new.subject, new.sender, new.content); END;"""
    )
    upgrade_storage(db)
    indexes = _index_names(db, "index")
    assert set(EMAIL_INDEXES) <= set(indexes)
    assert "idx_emails_path" not in indexes
    assert "WHEN" in _index_names(db, "trigger")["emails_au"]

    before = db.total_changes
    upgrade_storage(db)
    assert db.total_changes == before
    assert not db.in_transaction


def test_flag_only_change_leaves_fts_alone_but_text_change_updates_it(db, mail):
    path = write_emlx(mail, "INBOX", 1, "walrus")
    sync_from_disk(db, mail)

    def fts_state():
        return db.execute(
            "SELECT id, block FROM emails_fts_data ORDER BY id"
        ).fetchall()

    before = [tuple(r) for r in fts_state()]
    os.utime(path, (time.time() + 60,) * 2)
    assert sync_from_disk(db, mail).total_changes == 1
    assert [tuple(r) for r in fts_state()] == before

    write_emlx(mail, "INBOX", 1, "narwhal tusk")
    sync_from_disk(db, mail)
    assert search_fts(db, "walrus") == []
    assert [r.id for r in search_fts(db, "narwhal")] == [1]
    assert fts_ok(db)


def test_replication_log_is_trimmed_only_without_a_backend(db, mail):
    def pending():
        return db.execute("SELECT count(*) FROM replication_log").fetchone()[0]

    write_emlx(mail, "INBOX", 1)
    sync_from_disk(db, mail)
    assert pending() == 0

    set_meta(db, "backend_db_id", "some-backend")
    write_emlx(mail, "INBOX", 2)
    sync_from_disk(db, mail)
    assert pending() > 0
    trim_replication_log(db)
    assert pending() > 0


def test_cap_keeps_the_newest_of_old_and_new_mail(db, mail, monkeypatch):
    monkeypatch.setenv("APPLE_MAIL_INDEX_MAX_EMAILS", "5")

    config._invalidate_config_cache()

    def add(mid, mtime):
        os.utime(write_emlx(mail, "INBOX", mid), (mtime, mtime))

    for mid, mtime in [(1, 100), (2, 500), (3, 300), (4, 700), (5, 200)]:
        add(mid, mtime)
    sync_from_disk(db, mail)
    # 6 and 8 displace the oldest two (1, 5); 7 is older than all kept.
    for mid, mtime in [(6, 400), (7, 50), (8, 900)]:
        add(mid, mtime)
    sync_from_disk(db, mail)
    kept = {r[0] for r in db.execute("SELECT message_id FROM emails")}
    assert kept == {2, 3, 4, 6, 8}
    assert fts_ok(db)


@pytest.mark.parametrize("cap", [None, "3"])
def test_rebuild_over_an_existing_index(mail, tmp_path, monkeypatch, cap):
    """Rebuilding replaces the old rows and leaves working triggers."""

    if cap:
        monkeypatch.setenv("APPLE_MAIL_INDEX_MAX_EMAILS", cap)
        config._invalidate_config_cache()
    monkeypatch.setattr(
        "apple_mail_mcp.index.disk.find_mail_directory", lambda: mail
    )
    for mid in range(6):
        path = write_emlx(mail, "INBOX", mid, "first")
        os.utime(path, (1000 + mid,) * 2)
    manager = IndexManager(tmp_path / "m.db")
    want = 3 if cap else 6
    assert manager.build_from_disk() == want
    for mid in range(6):
        os.utime(write_emlx(mail, "INBOX", mid, "second"), (2000 + mid,) * 2)
    assert manager.rebuild() == want

    with manager._writer_conn() as conn:
        assert search_fts(conn, "first") == []
        assert len(search_fts(conn, "second")) == want
        assert fts_ok(conn)
        triggers = _index_names(conn, "trigger")
        assert {"emails_ai", "emails_ad", "emails_au"} <= set(triggers)
        assert set(EMAIL_INDEXES) <= set(_index_names(conn, "index"))


# ---------------------------------------------------------------- search

BOXES = [
    ("A1", "INBOX"),
    ("A1", "Archive/INBOX"),
    ("A1", "Drafts"),
    ("A2", "Inbox"),
    ("A2", "Work/Clients"),
    ("A2", "Deleted Messages"),
]


@pytest.fixture
def corpus(db):
    """Messages across BOXES, some with only a legacy date string."""
    rng = random.Random(7)
    for n in range(900):
        account, mailbox = BOXES[n % len(BOXES)]
        day = 1 + n % 28
        epoch = time.mktime((2026, 1 + n % 6, day, 12, 0, 0, 0, 0, -1))
        words = ["common"] * rng.randint(1, 4)
        words += rng.choices(["alpha", "beta", "gamma"], k=6)
        if n % 90 == 0:
            words.append("scarce")
        db.execute(
            "INSERT INTO emails (message_id, account, mailbox, subject, "
            "sender, content, date_received, date_epoch) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                n,
                account,
                mailbox,
                f"Subject {rng.choice(words)}",
                f"p{n % 5}@x.example",
                " ".join(words),
                time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(epoch)),
                None if n % 10 == 3 else epoch,
            ),
        )
    db.commit()
    return db


def one_query_search(conn, query, account=None, mailbox=None, **filters):
    """Independent oracle: one plain join, every filter as a row predicate."""
    where, params = ["emails_fts MATCH ?"], [query]
    if account:
        where.append("e.account = ?")
        params.append(account)
    leaf = "LOWER(e.mailbox) LIKE '%/' || LOWER(?)"
    if mailbox:
        (exact,) = conn.execute(
            "SELECT EXISTS(SELECT 1 FROM emails "
            "WHERE LOWER(mailbox) = LOWER(?))",
            (mailbox,),
        ).fetchone()
        where.append("LOWER(e.mailbox) = LOWER(?)" if exact else leaf)
        params.append(mailbox)
    for box in filters.get("exclude_mailboxes", []):
        where.append(
            f"NOT (LOWER(e.mailbox) = LOWER(?) OR {leaf} "
            "OR LOWER(e.mailbox) LIKE LOWER(?) || '/%')"
        )
        params += [box] * 3
    for hidden in filters.get("exclude_accounts", []):
        where.append("e.account != ?")
        params.append(hidden)
    for name, op in (("after", ">="), ("before", "<")):
        if name in filters:
            where.append(
                "COALESCE(e.date_epoch, CAST(strftime('%s', "
                f"e.date_received) AS REAL)) {op} ?"
            )
            params.append(local_day_start_epoch(filters[name]))
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT e.message_id, e.account, e.mailbox, "
            "round(-bm25(emails_fts, 1.0, 0.5, 2.0), 3) "
            "FROM emails_fts JOIN emails e ON emails_fts.rowid = e.rowid "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY bm25(emails_fts, 1.0, 0.5, 2.0), e.rowid",
            params,
        )
    ]


@pytest.mark.parametrize("query", ["common", "scarce", "alpha beta", "absent"])
def test_search_matches_the_single_query_form(corpus, query):
    accounts = [None, "A1", "nope"]
    mailboxes = [None, "inbox", "Archive/INBOX", "clients", "Drafts", "nope"]
    dates = [
        {},
        {"after": "2026-03-01"},
        {"before": "2026-02-10"},
        {"after": "2026-02-01", "before": "2026-04-15"},
    ]
    exclusions = [
        {},
        {"exclude_mailboxes": ["Drafts", "Archive"]},
        {"exclude_accounts": ["A2"]},
    ]
    nonempty = 0
    for acct, box, when, skip in itertools.product(
        accounts, mailboxes, dates, exclusions
    ):
        filters = {"account": acct, "mailbox": box, **when, **skip}
        want = one_query_search(corpus, query, **filters)
        nonempty += bool(want)
        for highlight in (False, True):
            got = [
                (r.id, r.account, r.mailbox, r.score)
                for r in search_fts(
                    corpus,
                    query,
                    limit=40,
                    offset=2,
                    highlight=highlight,
                    **filters,
                )
            ]
            assert got == want[2:42], (highlight, filters)
    assert nonempty or query == "absent"


def test_both_filter_strategies_are_exercised(corpus):
    def matches(q):
        return len(one_query_search(corpus, q))

    assert 0 < matches("scarce") < _FEW_MATCHES < matches("common")


def test_indexed_mailboxes(corpus, tmp_path):
    assert indexed_mailboxes(corpus) == sorted(BOXES)
    empty = init_database(tmp_path / "empty.db")
    try:
        assert indexed_mailboxes(empty) == []
    finally:
        empty.close()


# -------------------------------------------------------------- accounts


OLD = [{"name": "Work", "id": "U1"}]
NEW = [*OLD, {"name": "New", "id": "U2"}]


class TestExpiredAccountMap:
    @pytest.fixture
    def expired(self):
        m = AccountMap()
        m.load_from_jxa(OLD)
        m._loaded_at = time.monotonic() - _CACHE_TTL - 1
        return m

    @pytest.fixture
    def jxa(self):
        """Mail.app, answering only once ``release`` is set."""
        release = asyncio.Event()

        async def answer(*_a, **_k):
            await release.wait()
            return NEW

        with patch(
            "apple_mail_mcp.executor.execute_with_core_async",
            side_effect=answer,
        ) as mock:
            mock.release = release
            yield mock

    async def test_known_account_is_served_while_refreshing(self, expired, jxa):
        await asyncio.wait_for(expired.ensure_loaded("Work"), 1)
        await asyncio.wait_for(expired.ensure_loaded(), 1)
        assert expired.name_to_uuid("New") is None
        jxa.release.set()
        await expired._refresh_task
        assert expired.name_to_uuid("New") == "U2"
        assert jxa.call_count == 1

    async def test_unknown_account_waits_for_the_fresh_list(self, expired, jxa):
        asyncio.get_running_loop().call_later(0.01, jxa.release.set)
        await expired.ensure_loaded("New")
        assert expired.name_to_uuid("New") == "U2"

    async def test_exclusions_never_use_an_expired_map(
        self, expired, jxa, monkeypatch
    ):
        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "Private")
        config._invalidate_config_cache()
        asyncio.get_running_loop().call_later(0.01, jxa.release.set)
        await expired.ensure_loaded("Work")
        assert expired.name_to_uuid("New") == "U2"

    async def test_failed_refresh_keeps_the_old_map(self, expired):
        with patch(
            "apple_mail_mcp.executor.execute_with_core_async",
            side_effect=RuntimeError("Mail is not running"),
        ):
            await expired.ensure_loaded("Work")
            await expired._refresh_task
        assert expired.name_to_uuid("Work") == "U1"
