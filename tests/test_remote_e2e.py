"""End-to-end: Mac agent → backend (Postgres) → MCP client over HTTP.

Uses a synthetic mail store (fake .emlx files + fake Envelope Index) and a
real Postgres given by APPLE_MAIL_TEST_PG_DSN; skipped without it. The
backend runs in-process under uvicorn on 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import os
import socket
import sqlite3
import threading
import time
from pathlib import Path

import pytest

PG_DSN = os.environ.get("APPLE_MAIL_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(
    not PG_DSN, reason="APPLE_MAIL_TEST_PG_DSN unset"
)

AGENT_TOKEN = "agent-token-for-tests"
CLIENT_TOKEN = "client-token-for-tests"
ACC_W, ACC_P = "UUID-WORK", "UUID-PERS"
NOW = time.time()


# --------------------------------------------------------------- fixtures


def _emlx(path: Path, headers: str, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    mime = (headers + "\n" + body).encode()
    path.write_bytes(f"{len(mime)}\n".encode() + mime)
    return path


def _msg_path(mail: Path, acct: str, mbox: str, mid: int) -> Path:
    p = mail / acct
    for part in mbox.split("/"):
        p = p / f"{part}.mbox"
    return p / "Data" / "Messages" / f"{mid}.emlx"


def _build_mail_store(mail: Path) -> None:
    specs = [
        (
            ACC_W,
            "INBOX",
            101,
            "From: The Boss <boss@work.example>\nTo: me@work.example\n"
            "Subject: Need sign-off on the budget?\nMessage-ID: <t1-b@x>\n"
            "In-Reply-To: <t1-a@x>\nReferences: <t1-a@x>\n"
            "Date: Tue, 10 Nov 2026 10:00:00 +0000",
            "Can you approve the quarterly budget by Friday?",
        ),
        (
            ACC_W,
            "INBOX",
            102,
            "From: Shop <news@shop.example>\nTo: me@work.example\n"
            "Subject: Huge sale\nList-Unsubscribe: <mailto:u@shop.example>\n"
            "Date: Tue, 10 Nov 2026 09:00:00 +0000",
            "Fifty percent off everything this week.",
        ),
        (
            ACC_W,
            "Sent",
            201,
            "From: Me <me@work.example>\nTo: boss@work.example\n"
            "Subject: Budget\nMessage-ID: <t1-a@x>\n"
            "Date: Mon, 09 Nov 2026 10:00:00 +0000",
            "Here is the budget draft.",
        ),
        (ACC_W, "Sent", 202, "From: Me <me@work.example>\nSubject: a", "x"),
        (ACC_W, "Sent", 203, "From: Me <me@work.example>\nSubject: b", "x"),
        (
            ACC_P,
            "[Gmail]/All Mail",
            103,
            "From: Friend <friend@example.com>\nTo: me@work.example\n"
            "Subject: Dinner Friday\nDate: Tue, 10 Nov 2026 08:00:00 +0000\n"
            "Content-Type: multipart/mixed; boundary=B",
            "--B\nContent-Type: text/plain\n\nAre you free for dinner?\n"
            "--B\nContent-Type: text/plain\n"
            'Content-Disposition: attachment; filename="menu.txt"\n\n'
            "pasta, salad\n--B--\n",
        ),
    ]
    for acct, mbox, mid, headers, body in specs:
        _emlx(_msg_path(mail, acct, mbox, mid), headers, body)

    env = mail / "MailData" / "Envelope Index"
    env.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(env)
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
            (2, f"imap://{ACC_W}/Sent"),
            (3, f"imap://{ACC_P}/%5BGmail%5D/All%20Mail"),
            (4, f"imap://{ACC_P}/INBOX"),
        ],
    )
    conn.executemany(
        "INSERT INTO addresses VALUES (?, ?, ?)",
        [
            (1, "boss@work.example", "The Boss"),
            (2, "news@shop.example", "Shop"),
            (3, "friend@example.com", "Friend"),
            (4, "me@work.example", "Me"),
        ],
    )
    conn.executemany(
        "INSERT INTO subjects VALUES (?, ?)",
        [
            (1, "Need sign-off on the budget?"),
            (2, "Huge sale"),
            (3, "Dinner Friday"),
            (4, "Budget"),
        ],
    )
    for rowid, sender, subj, age_h, mbox, read in [
        (101, 1, 1, 1, 1, 0),
        (102, 2, 2, 2, 1, 0),
        (103, 3, 3, 3, 3, 0),
        (201, 4, 4, 30, 2, 1),
    ]:
        conn.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?,?,0,0,?)",
            (
                rowid,
                rowid,
                sender,
                subj,
                int(NOW - age_h * 3600),
                mbox,
                read,
                rowid,
            ),
        )
    conn.execute("INSERT INTO labels VALUES (103, 4)")  # Gmail INBOX label
    conn.commit()
    conn.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def pg_clean():
    import psycopg

    with psycopg.connect(PG_DSN, autocommit=True) as conn:
        conn.execute(
            "DROP TABLE IF EXISTS meta, accounts, messages, live_state, "
            "agent_requests CASCADE"
        )
    yield


@pytest.fixture
def backend_url(pg_clean, monkeypatch):
    import uvicorn

    from apple_mail_mcp.remote.backend.app import create_app

    monkeypatch.setenv("APPLE_MAIL_BACKEND_DSN", PG_DSN)
    port = _free_port()
    app = create_app(agent_token=AGENT_TOKEN, client_token=CLIENT_TOKEN)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    import httpx

    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{url}/healthz", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    yield url
    server.should_exit = True
    t.join(timeout=10)


@pytest.fixture
def mail_store(tmp_path, monkeypatch):
    mail = tmp_path / "Mail" / "V10"
    _build_mail_store(mail)
    monkeypatch.setenv("APPLE_MAIL_MAIL_DIR", str(mail))
    monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_MAILBOXES", "Drafts")
    # conftest stubs find_mail_directory() for every test; point it at
    # this fake store (reads are confined to the Mail store).
    monkeypatch.setattr(
        "apple_mail_mcp.index.disk.find_mail_directory", lambda: mail
    )
    return mail


@pytest.fixture
def agent(backend_url, mail_store, tmp_path):
    from apple_mail_mcp.index.manager import IndexManager
    from apple_mail_mcp.remote.agent import Agent, BackendClient

    mgr = IndexManager(db_path=tmp_path / "index.db")
    client = BackendClient(backend_url, AGENT_TOKEN)
    a = Agent(client, manager=mgr, use_jxa=False, watch=False)
    yield a
    a.stop()
    client.close()
    mgr.close()


def _mcp(backend_url: str, token: str = CLIENT_TOKEN):
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    return Client(
        StreamableHttpTransport(
            f"{backend_url}/mcp", headers={"Authorization": f"Bearer {token}"}
        )
    )


async def _call(backend_url, tool, args=None):
    async with _mcp(backend_url) as c:
        res = await c.call_tool(tool, args or {})
        sc = res.structured_content
        # FastMCP wraps non-object outputs (lists, unions) as {"result": x}.
        if isinstance(sc, dict) and set(sc) == {"result"}:
            return sc["result"]
        return sc if sc is not None else res.data


# --------------------------------------------------------------- tests


class TestAuth:
    def test_tokens_are_required_and_separate(self, backend_url):
        import httpx

        assert httpx.get(f"{backend_url}/healthz").status_code == 200
        r = httpx.post(f"{backend_url}/v1/agent/hello", json={})
        assert r.status_code == 401
        # The client token must not unlock the agent API, nor vice versa.
        r = httpx.post(
            f"{backend_url}/v1/agent/hello",
            json={},
            headers={"Authorization": f"Bearer {CLIENT_TOKEN}"},
        )
        assert r.status_code == 401
        r = httpx.post(
            f"{backend_url}/mcp",
            json={},
            headers={"Authorization": f"Bearer {AGENT_TOKEN}"},
        )
        assert r.status_code == 401

    def test_identical_tokens_rejected(self):
        from apple_mail_mcp.remote.backend.app import create_app

        with pytest.raises(ValueError):
            create_app(
                agent_token="same", client_token="same"
            ).build_middleware_stack()


class TestEndToEnd:
    def test_push_then_triage_search_read(self, agent, backend_url):
        agent.run(once=True)

        triage = asyncio.run(_call(backend_url, "triage_inbox"))
        ids = [m["id"] for m in triage["messages"]]
        # Gmail INBOX via label; Sent message (read) excluded; newest first
        # within equal score.
        assert set(ids) == {101, 102, 103}
        boss = next(m for m in triage["messages"] if m["id"] == 101)
        news = next(m for m in triage["messages"] if m["id"] == 102)
        assert "in_thread_i_joined" in boss["signals"]
        assert "addressed_to_me" in boss["signals"]
        assert "bulk_or_automated" in news["signals"]
        assert boss["score"] > news["score"]
        assert "approve the quarterly budget" in boss["snippet"]

        hits = asyncio.run(_call(backend_url, "search", {"query": "budget"}))
        assert {h["id"] for h in hits} >= {101, 201}
        body_only = asyncio.run(
            _call(backend_url, "search", {"query": "pasta", "scope": "body"})
        )
        assert body_only == {
            "result": [],
            "hint": body_only["hint"],
        }  # attachment text excluded
        prefix = asyncio.run(
            _call(backend_url, "search", {"query": "quarter*"})
        )
        assert [h["id"] for h in prefix] == [101]
        weird = asyncio.run(
            _call(backend_url, "search", {"query": 'foo OR "unbalanced -'})
        )
        assert isinstance(weird, (list, dict))  # never a syntax error

        thread = asyncio.run(
            _call(backend_url, "get_thread", {"message_id": 101})
        )
        assert [m["id"] for m in thread["messages"]] == [201, 101]
        assert thread["awaiting_my_reply"] is True

        batch = asyncio.run(
            _call(backend_url, "get_emails_batch", {"message_ids": [101, 999]})
        )
        assert batch["emails"][0]["read"] is False
        assert batch["errors"] == [{"id": 999, "error": "not found"}]

        status = asyncio.run(_call(backend_url, "backend_status"))
        assert status["messages"] == 6 and status["live_state"] == 4

    def test_batch_picks_the_same_row_as_get_email(self, agent, backend_url):
        """An id can exist in two accounts; live state says which is real."""
        import psycopg

        agent.run(once=True)
        with psycopg.connect(PG_DSN, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO messages (account, mailbox, message_id, subject, "
                "date_epoch) VALUES ('A-STALE', 'INBOX', 101, 'stale', 9e9), "
                "('A-STALE', 'INBOX', 555, 'older', 1), "
                "('B-STALE', 'INBOX', 555, 'newer', 2)"
            )

        batch = asyncio.run(
            _call(
                backend_url,
                "get_emails_batch",
                {"message_ids": [555, 101], "strip_quoted": False},
            )
        )
        singles = [
            asyncio.run(_call(backend_url, "get_email", {"message_id": i}))
            for i in (555, 101)
        ]
        assert batch["emails"] == singles
        assert singles[0]["subject"] == "newer"
        assert singles[1]["subject"].startswith("Need sign-off")

    def test_incremental_changes_and_deletes(
        self, agent, backend_url, mail_store
    ):
        agent.run(once=True)
        # Mark 101 read in Mail and delete message 102's file.
        env = sqlite3.connect(mail_store / "MailData" / "Envelope Index")
        env.execute("UPDATE messages SET read = 1 WHERE ROWID = 101")
        env.execute("UPDATE messages SET deleted = 1 WHERE ROWID = 102")
        env.commit()
        env.close()
        _msg_path(mail_store, ACC_W, "INBOX", 102).unlink()
        agent._last_full_sync = None  # force reconciliation
        out = agent.cycle()
        assert out["messages"] == 1 and out["live"] == 2

        triage = asyncio.run(_call(backend_url, "triage_inbox"))
        assert {m["id"] for m in triage["messages"]} == {103}
        gone = asyncio.run(_call(backend_url, "search", {"query": "sale"}))
        assert gone["result"] == []
        # Nothing changed → nothing resent.
        assert agent.cycle() == {"messages": 0, "live": 0}

    def test_attachment_and_links_via_agent(self, agent, backend_url):
        agent.run(once=True)
        stop = threading.Event()

        def serve_requests():
            while not stop.is_set():
                reply = agent.client.get(
                    "/v1/agent/requests", params={"wait": 1}, timeout=10
                )
                for req in reply["requests"]:
                    agent.client.post(
                        f"/v1/agent/requests/{req['id']}",
                        {"result": agent.handle_request(req)},
                    )

        t = threading.Thread(target=serve_requests, daemon=True)
        t.start()
        try:
            att = asyncio.run(
                _call(
                    backend_url,
                    "get_email_attachment",
                    {"message_id": 103, "filename": "menu.txt"},
                )
            )
            assert att["text"].strip() == "pasta, salad"
            links = asyncio.run(
                _call(backend_url, "get_email_links", {"message_id": 101})
            )
            assert links["links"] == []
        finally:
            stop.set()
            t.join(timeout=5)

    def test_backend_reset_triggers_full_resend(self, agent, backend_url):
        import psycopg

        agent.run(once=True)
        with psycopg.connect(PG_DSN, autocommit=True) as conn:
            conn.execute("UPDATE meta SET value = 'new-db' WHERE key = 'db_id'")
            conn.execute("TRUNCATE messages, live_state")
        agent.hello()
        out = agent.cycle()
        assert out["messages"] == 6 and out["live"] == 4

    def test_excluded_account_never_leaves_the_mac(
        self, backend_url, mail_store, tmp_path, monkeypatch
    ):
        import json

        from apple_mail_mcp.index.manager import IndexManager
        from apple_mail_mcp.index.schema import set_meta
        from apple_mail_mcp.remote.agent import Agent, BackendClient

        monkeypatch.setenv("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "Personal")
        mgr = IndexManager(db_path=tmp_path / "ex.db")
        conn = mgr._get_conn()
        set_meta(
            conn,
            "excluded_account_uuids",
            json.dumps({"names": ["Personal"], "uuids": [ACC_P]}),
        )
        conn.commit()
        # Index build resolves exclusions from the persisted record.
        monkeypatch.setattr(
            "apple_mail_mcp.index.accounts.resolve_excluded_account_uuids",
            lambda names=None: {ACC_P},
        )
        client = BackendClient(backend_url, AGENT_TOKEN)
        a = Agent(client, manager=mgr, use_jxa=False, watch=False)
        try:
            a.run(once=True)
        finally:
            client.close()
            mgr.close()
        import psycopg

        with psycopg.connect(PG_DSN) as pg:
            accts = {
                r[0]
                for r in pg.execute(
                    "SELECT account FROM messages UNION "
                    "SELECT account FROM live_state"
                )
            }
        assert accts == {ACC_W}
