"""Postgres storage for the backend.

``messages`` mirrors the agent's local index (weighted tsvector: subject A,
sender B, body C). ``live_state`` is Mail's current state per Envelope ROWID
(= ``message_id``) with every mailbox path incl. Gmail labels; triage reads
it. ``agent_requests`` queues work only the Mac can do.
"""

from __future__ import annotations

import uuid
from typing import Any, LiteralString, cast

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from ..protocol import LIVE_FIELDS, MESSAGE_FIELDS, MESSAGE_KEY

SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS accounts (
    uuid TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS messages (
    account TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    message_id BIGINT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    sender TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    sender_address TEXT NOT NULL DEFAULT '',
    recipients TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    date_received TEXT NOT NULL DEFAULT '',
    date_epoch DOUBLE PRECISION,
    message_id_header TEXT NOT NULL DEFAULT '',
    in_reply_to TEXT NOT NULL DEFAULT '',
    thread_key TEXT NOT NULL DEFAULT '',
    is_bulk BOOLEAN NOT NULL DEFAULT false,
    attachment_count INTEGER NOT NULL DEFAULT 0,
    attachments JSONB NOT NULL DEFAULT '[]'::jsonb,
    fingerprint TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    tsv tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('english', subject), 'A')
        || setweight(to_tsvector('english', sender), 'B')
        || setweight(to_tsvector('english', left(content, 200000)), 'C')
    ) STORED,
    PRIMARY KEY (account, mailbox, message_id)
);
CREATE INDEX IF NOT EXISTS messages_tsv ON messages USING GIN (tsv);
CREATE INDEX IF NOT EXISTS messages_mid ON messages (message_id);
CREATE INDEX IF NOT EXISTS messages_thread ON messages (thread_key);
CREATE INDEX IF NOT EXISTS messages_hdr ON messages (message_id_header);
CREATE INDEX IF NOT EXISTS messages_sender ON messages (sender_address);
CREATE INDEX IF NOT EXISTS messages_date ON messages (date_epoch DESC);
-- Predicate must equal the WHERE in app._my_addresses (hot path).
CREATE INDEX IF NOT EXISTS messages_sent_sender ON messages (sender_address)
    WHERE sender_address <> '' AND lower(mailbox) LIKE '%sent%';

CREATE TABLE IF NOT EXISTS live_state (
    rowid BIGINT PRIMARY KEY,
    account TEXT NOT NULL,
    mailbox TEXT NOT NULL DEFAULT '',
    mailbox_paths TEXT[] NOT NULL DEFAULT '{}',
    subject TEXT NOT NULL DEFAULT '',
    sender TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    date_epoch DOUBLE PRECISION,
    read BOOLEAN NOT NULL DEFAULT false,
    flagged BOOLEAN NOT NULL DEFAULT false,
    conversation_id BIGINT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS live_date
    ON live_state (date_epoch DESC, rowid DESC);
CREATE INDEX IF NOT EXISTS live_paths ON live_state USING GIN (mailbox_paths);
CREATE INDEX IF NOT EXISTS live_account ON live_state (account);

CREATE TABLE IF NOT EXISTS agent_requests (
    id UUID PRIMARY KEY,
    kind TEXT NOT NULL,
    params JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    result JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS agent_requests_pending
    ON agent_requests (created_at) WHERE status = 'pending';
"""


def _upsert_sql(
    table: str, cols: tuple[str, ...], key: tuple[str, ...]
) -> LiteralString:
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c not in key)
    return cast(
        LiteralString,
        f"INSERT INTO {table} ({', '.join(cols)}) "
        f"VALUES ({', '.join(['%s'] * len(cols))}) "
        f"ON CONFLICT ({', '.join(key)}) DO UPDATE SET "
        f"{updates}, updated_at = now()",
    )


_MSG_UPSERT = _upsert_sql("messages", MESSAGE_FIELDS, MESSAGE_KEY)
_LIVE_UPSERT = _upsert_sql("live_state", LIVE_FIELDS, ("rowid",))


def _values(item: dict, cols: tuple[str, ...]) -> tuple:
    """Postgres TEXT rejects NUL; one would fail the whole batch."""
    return tuple(
        v.replace("\x00", "")
        if isinstance(v := item.get(c), str)
        else Jsonb(v or [])
        if c == "attachments"
        else v
        for c in cols
    )


class Store:
    def __init__(self, dsn: str, *, min_size: int = 1, max_size: int = 8):
        self.pool = AsyncConnectionPool(
            dsn,
            min_size=min_size,
            max_size=max_size,
            open=False,
            kwargs={"row_factory": dict_row},
        )

    async def open(self) -> None:
        await self.pool.open(wait=True, timeout=60)
        async with self.pool.connection() as conn:
            await conn.execute(SCHEMA_SQL)
            # db_id is random per database: seeing a new one, the agent
            # resends everything (fresh volume, restored backup).
            for key, value in (
                ("schema_version", str(SCHEMA_VERSION)),
                ("db_id", uuid.uuid4().hex),
            ):
                await conn.execute(
                    "INSERT INTO meta (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO NOTHING",
                    (key, value),
                )

    async def close(self) -> None:
        await self.pool.close()

    async def get_meta(self, key: str) -> str | None:
        row = await self.fetchone(
            "SELECT value FROM meta WHERE key = %s", (key,)
        )
        return row["value"] if row else None

    async def set_meta(self, items: dict[str, str]) -> None:
        async with self.pool.connection() as conn:
            for k, v in items.items():
                await conn.execute(
                    "INSERT INTO meta (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                    (k, v),
                )

    async def ingest_messages(
        self, upserts: list[dict], deletes: list[dict]
    ) -> dict[str, int]:
        async with self.pool.connection() as conn, conn.cursor() as cur:
            if upserts:
                await cur.executemany(
                    _MSG_UPSERT, [_values(m, MESSAGE_FIELDS) for m in upserts]
                )
            if deletes:
                await cur.executemany(
                    "DELETE FROM messages WHERE account = %s "
                    "AND mailbox = %s AND message_id = %s",
                    [
                        (d["account"], d["mailbox"], int(d["message_id"]))
                        for d in deletes
                    ],
                )
        return {"upserted": len(upserts), "deleted": len(deletes)}

    async def ingest_live(
        self, upserts: list[dict], deletes: list[int]
    ) -> dict[str, int]:
        async with self.pool.connection() as conn, conn.cursor() as cur:
            if upserts:
                await cur.executemany(
                    _LIVE_UPSERT, [_values(m, LIVE_FIELDS) for m in upserts]
                )
            if deletes:
                await cur.execute(
                    "DELETE FROM live_state WHERE rowid = ANY(%s)",
                    ([int(d) for d in deletes],),
                )
        return {"upserted": len(upserts), "deleted": len(deletes)}

    async def ingest_accounts(self, accounts: list[dict]) -> int:
        async with self.pool.connection() as conn:
            await conn.execute("DELETE FROM accounts")
            for a in accounts:
                await conn.execute(
                    "INSERT INTO accounts (uuid, name) VALUES (%s, %s)",
                    (a["uuid"], a["name"]),
                )
        return len(accounts)

    async def reset_all(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("TRUNCATE messages, live_state")

    # SQL is built from fixed fragments, values always go through params. The
    # casts only satisfy psycopg's stubs (they can't see dict_row either).
    async def fetch(self, sql: str, params: Any = ()) -> list[dict]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(cast(LiteralString, sql), params)
            return cast(list[dict], await cur.fetchall())

    async def fetchone(self, sql: str, params: Any = ()) -> dict | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(cast(LiteralString, sql), params)
            return cast(dict | None, await cur.fetchone())

    async def account_names(self) -> dict[str, str]:
        rows = await self.fetch("SELECT uuid, name FROM accounts")
        return {r["uuid"]: r["name"] for r in rows}

    async def enqueue_request(self, kind: str, params: dict) -> str:
        rid = uuid.uuid4()
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO agent_requests (id, kind, params) "
                "VALUES (%s, %s, %s)",
                (rid, kind, Jsonb(params)),
            )
        return str(rid)

    async def claim_requests(self, limit: int = 4) -> list[dict]:
        rows = await self.fetch(
            """UPDATE agent_requests SET status = 'claimed', claimed_at = now()
               WHERE id IN (
                   SELECT id FROM agent_requests
                   WHERE status = 'pending'
                     AND created_at > now() - interval '2 minutes'
                   ORDER BY created_at
                   FOR UPDATE SKIP LOCKED
                   LIMIT %s)
               RETURNING id, kind, params""",
            (limit,),
        )
        return [{**r, "id": str(r["id"])} for r in rows]

    async def complete_request(self, rid: str, result: dict) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE agent_requests SET status = 'done', result = %s, "
                "completed_at = now() WHERE id = %s AND status = 'claimed'",
                (Jsonb(result), rid),
            )
            return cur.rowcount == 1

    async def request_result(self, rid: str) -> dict | None:
        row = await self.fetchone(
            "SELECT result FROM agent_requests "
            "WHERE id = %s AND status = 'done'",
            (rid,),
        )
        return row["result"] if row else None

    async def prune_requests(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "DELETE FROM agent_requests WHERE created_at < now() - "
                "interval '10 minutes'"
            )
