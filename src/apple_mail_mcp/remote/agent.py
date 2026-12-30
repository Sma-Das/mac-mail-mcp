"""Mac-side agent: sync the local index, push deltas to the backend.

Messages drain from ``replication_log`` (trimmed only after the backend
acks, so restarts and outages lose nothing); live read/flagged rows are sent
when their hash changes; account names hourly. A second thread long-polls for
on-demand attachments/links. Read-only to Mail. Excluded accounts never leave
the Mac: unindexed, and unresolvable exclusions skip the live push.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

import httpx

from .. import config
from ..index import disk, envelope_direct
from ..index.manager import persisted_exclusions
from ..index.schema import get_meta, init_database, set_meta
from . import PROTOCOL_VERSION
from .protocol import (
    LIVE_BATCH,
    MESSAGE_BATCH,
    MESSAGE_KEY,
    live_hash,
    message_payload,
)

logger = logging.getLogger(__name__)


DEFAULT_TOKEN_FILE = Path.home() / ".apple-mail-mcp" / "agent.token"
LIVE_WINDOW_DAYS = 120
FULL_SYNC_EVERY = 300.0  # seconds, when the watcher isn't running
ACCOUNTS_EVERY = 3600.0
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
_TEXT_TYPES = ("text/", "application/json", "application/xml")


class AgentFatalError(RuntimeError):
    """Misconfiguration: retrying can't help."""


def _pkg_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("apple-mail-mcp")
    except PackageNotFoundError:
        return "unknown"


def local_timezone_name() -> str:
    _, found, name = os.path.realpath("/etc/localtime").partition("zoneinfo/")
    return name if found else time.tzname[0]


def read_token(token_file: Path | None = None) -> str:
    env = os.environ.get("APPLE_MAIL_AGENT_TOKEN", "").strip()
    if env:
        return env
    path = token_file or DEFAULT_TOKEN_FILE
    try:
        token = path.read_text().strip()
    except FileNotFoundError:
        raise AgentFatalError(
            f"No agent token: set APPLE_MAIL_AGENT_TOKEN or write it to {path}"
        ) from None
    if path.stat().st_mode & 0o077:
        logger.warning("%s is readable by other users; chmod 600 it", path)
    return token


class BackendClient:
    def __init__(self, base_url: str, token: str, *, transport=None):
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(60.0, connect=10.0),
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def post(self, path: str, body: dict) -> dict:
        return self._check(self._http.post(path, json=body))

    def get(self, path: str, params: dict | None = None, timeout=None) -> dict:
        return self._check(self._http.get(path, params=params, timeout=timeout))

    @staticmethod
    def _check(r: httpx.Response) -> dict:
        if r.status_code == 401:
            raise AgentFatalError(
                "Backend rejected the agent token (401). Check "
                "APPLE_MAIL_AGENT_TOKEN / the token file."
            )
        if r.status_code == 409:
            raise AgentFatalError(f"Backend refused: {r.json().get('error')}")
        r.raise_for_status()
        return r.json()


class Agent:
    def __init__(
        self,
        client: BackendClient,
        *,
        manager=None,
        use_jxa: bool = True,
        live_window_days: int = LIVE_WINDOW_DAYS,
        watch: bool = True,
    ):
        from ..index import IndexManager

        self.client = client
        self.manager = manager or IndexManager.get_instance()
        self.use_jxa = use_jxa
        self.live_window_days = live_window_days
        self.watch = watch
        self._stop = threading.Event()
        # None = never. Not 0.0: monotonic() counts from boot on Linux, so
        # early after boot that would skip the first (and forced) sync.
        self._last_full_sync: float | None = None
        self._last_accounts: float | None = None
        self._conn: sqlite3.Connection | None = None

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = init_database(self.manager.db_path)
        return self._conn

    def _exclusions(self) -> set[str] | None:
        """Excluded account UUIDs, or None if unresolvable (fail closed)."""
        names = config.get_index_exclude_accounts()
        if not names:
            return set()
        if not self.use_jxa:
            return persisted_exclusions(self._db(), names)
        try:
            return self.manager._resolve_exclusions()
        except Exception as e:
            logger.warning("Account exclusions unresolved (%s)", e)
            return None

    def ensure_index(self) -> None:
        if not self.manager.has_index():
            logger.info("No local index yet: building from disk...")
            from ..index.bulk_parse import default_workers

            self.manager.build_from_disk(workers=default_workers())
            self._last_full_sync = time.monotonic()

    def hello(self) -> None:
        from ..triage import infer_my_addresses

        mine = infer_my_addresses(self._db())
        reply = self.client.post(
            "/v1/agent/hello",
            {
                "protocol": PROTOCOL_VERSION,
                "agent_version": _pkg_version(),
                "timezone": local_timezone_name(),
                "my_addresses": sorted(mine) if mine else None,
            },
        )
        db_id = reply.get("db_id")
        conn = self._db()
        if get_meta(conn, "backend_db_id") != db_id:  # new or reset backend
            logger.info("Backend database is new to this agent: full resend")
            self.client.post("/v1/ingest/reset", {})
            conn.execute("DELETE FROM replication_log")
            conn.execute(
                "INSERT INTO replication_log "
                "(account, mailbox, message_id, op) "
                "SELECT account, mailbox, message_id, 'upsert' FROM emails"
            )
            conn.execute("DELETE FROM live_sent")
            set_meta(conn, "backend_db_id", db_id)
            conn.commit()

    def push_messages(self) -> int:
        conn = self._db()
        pushed = 0
        while True:
            log = conn.execute(
                "SELECT seq, account, mailbox, message_id, op FROM "
                "replication_log ORDER BY seq LIMIT 1000"
            ).fetchall()
            if not log:
                return pushed
            latest = {
                (r["account"], r["mailbox"], r["message_id"]): r["op"]
                for r in log
            }
            upserts, deletes = [], []
            for key, op in latest.items():
                row = None
                if op == "upsert":
                    row = conn.execute(
                        "SELECT * FROM emails WHERE account = ? "
                        "AND mailbox = ? AND message_id = ?",
                        key,
                    ).fetchone()
                if row is None:
                    deletes.append(dict(zip(MESSAGE_KEY, key, strict=True)))
                    continue
                attachments = conn.execute(
                    "SELECT filename, mime_type, "
                    "COALESCE(file_size, 0) AS size "
                    "FROM attachments WHERE email_rowid = ?",
                    (row["rowid"],),
                )
                upserts.append(
                    message_payload(dict(row), [dict(a) for a in attachments])
                )
            for i in range(0, max(len(upserts), 1), MESSAGE_BATCH):
                chunk = upserts[i : i + MESSAGE_BATCH]
                self.client.post(
                    "/v1/ingest/messages",
                    {"upserts": chunk, "deletes": deletes if i == 0 else []},
                )
            conn.execute(
                "DELETE FROM replication_log WHERE seq <= ?", (log[-1]["seq"],)
            )
            conn.commit()
            pushed += len(upserts) + len(deletes)

    def push_live(self) -> int | None:
        excluded = self._exclusions()
        if excluded is None:
            logger.warning("Skipping live-state push: exclusions unresolved")
            return None
        try:
            env = envelope_direct.locate()
        except (FileNotFoundError, PermissionError) as e:
            logger.warning("Envelope Index unavailable: %s", e)
            return None
        current = {
            item["rowid"]: item
            for item in envelope_direct.iter_live_rows(
                env,
                since_epoch=time.time() - self.live_window_days * 86400,
                exclude_account_uuids=excluded,
            )
        }
        conn = self._db()
        sent = {
            r["rowid_"]: r["hash"]
            for r in conn.execute("SELECT rowid_, hash FROM live_sent")
        }
        hashes = {rowid: live_hash(item) for rowid, item in current.items()}
        changed = [i for r, i in current.items() if sent.get(r) != hashes[r]]
        gone = [rowid for rowid in sent if rowid not in current]
        # At least one post: an empty one tells the backend we're current.
        for i in range(0, max(len(changed), 1), LIVE_BATCH):
            chunk = changed[i : i + LIVE_BATCH]
            deletes = gone if i == 0 else []
            self.client.post(
                "/v1/ingest/live", {"upserts": chunk, "deletes": deletes}
            )
            conn.executemany(
                "INSERT INTO live_sent (rowid_, hash) VALUES (?, ?) "
                "ON CONFLICT(rowid_) DO UPDATE SET hash = excluded.hash",
                [(c["rowid"], hashes[c["rowid"]]) for c in chunk],
            )
            conn.executemany(
                "DELETE FROM live_sent WHERE rowid_ = ?",
                [(rowid,) for rowid in deletes],
            )
            conn.commit()
        return len(changed) + len(gone)

    def push_accounts(self) -> int | None:
        if not self.use_jxa:
            return None
        from ..builders import LIST_ACCOUNTS_JS
        from ..executor import execute_with_core

        try:
            accounts = execute_with_core(LIST_ACCOUNTS_JS)
        except Exception as e:
            logger.info("Account names unavailable via JXA: %s", e)
            return None
        hidden = config.get_index_exclude_accounts()
        visible = [
            {"uuid": a["id"], "name": a["name"]}
            for a in accounts
            if a.get("id") and a.get("name") not in hidden
        ]
        self.client.post("/v1/ingest/accounts", {"accounts": visible})
        return len(visible)

    def handle_request(self, req: dict) -> dict:
        p = req.get("params") or {}
        excluded = self._exclusions()
        if excluded is None or p.get("account") in excluded:
            return {"error": "not found"}
        path = self.manager.find_email_path(
            int(p["message_id"]),
            account=p.get("account"),
            mailbox=p.get("mailbox"),
            # The backend only asks about rows this index sent it.
            indexed_only=True,
        )
        if path is None:
            return {"error": "email file not found on the Mac"}
        try:
            if req["kind"] == "links":
                links = disk.get_email_links(path)
                return {
                    "links": [{"url": i.url, "text": i.text} for i in links]
                }
            if req["kind"] == "attachment":
                return self._read_attachment(path, str(p.get("filename", "")))
        except PermissionError:
            return {"error": "read denied on the Mac (Full Disk Access)"}
        return {"error": f"unknown request kind {req.get('kind')!r}"}

    @staticmethod
    def _read_attachment(path: Path, filename: str) -> dict:
        found = disk.get_attachment_content(path, filename)
        if found is None:
            return {"error": f"attachment {filename!r} not found"}
        data, mime = found
        out = {
            "filename": Path(filename).name,
            "mime_type": mime,
            "size": len(data),
        }
        if mime.startswith(_TEXT_TYPES):
            with contextlib.suppress(UnicodeDecodeError):
                return {**out, "text": data.decode("utf-8")[:200_000]}
        if len(data) > MAX_ATTACHMENT_BYTES:
            return {**out, "error": "attachment too large to transfer (> 8 MB)"}
        return {**out, "content_base64": base64.b64encode(data).decode()}

    def request_loop(self) -> None:
        while not self._stop.is_set():
            try:
                reply = self.client.get(
                    "/v1/agent/requests", params={"wait": 25}, timeout=40.0
                )
                for req in reply.get("requests", []):
                    try:
                        result = self.handle_request(req)
                    except Exception as e:  # never kill the loop
                        logger.exception("request %s failed", req.get("id"))
                        result = {"error": f"agent error: {type(e).__name__}"}
                    self.client.post(
                        f"/v1/agent/requests/{req['id']}", {"result": result}
                    )
            except AgentFatalError:
                logger.error("Request loop stopping: fatal backend error")
                return
            except (httpx.HTTPError, OSError) as e:
                logger.debug("request poll failed: %s", e)
                self._stop.wait(5)

    def cycle(self) -> dict:
        """One sync+push round; returns counts."""
        now = time.monotonic()
        if not self.manager.watcher_running and (
            self._last_full_sync is None
            or now - self._last_full_sync >= FULL_SYNC_EVERY
        ):
            self.manager.sync_updates()
            self._last_full_sync = now
        out = {"messages": self.push_messages(), "live": self.push_live()}
        if (
            self._last_accounts is None
            or now - self._last_accounts >= ACCOUNTS_EVERY
        ):
            out["accounts"] = self.push_accounts()
            self._last_accounts = now
        return out

    def run(self, interval: float = 30.0, once: bool = False) -> None:
        self.ensure_index()
        self.hello()
        if once:
            self._last_full_sync = None  # force reconciliation
            logger.info("cycle: %s", self.cycle())
            return
        if self.watch:
            with contextlib.suppress(Exception):
                if self.manager.start_watcher():
                    logger.info("File watcher started")
        threading.Thread(
            target=self.request_loop, name="AgentRequests", daemon=True
        ).start()
        backoff = interval
        while not self._stop.is_set():
            try:
                logger.debug("cycle: %s", self.cycle())
                backoff = interval
            except AgentFatalError:
                raise
            except (httpx.HTTPError, OSError, sqlite3.Error) as e:
                backoff = min(backoff * 2, 600)
                logger.warning(
                    "Push failed (%s); retrying in %.0fs", e, backoff
                )
            self._stop.wait(backoff)

    def stop(self) -> None:
        self._stop.set()
        with contextlib.suppress(Exception):
            self.manager.stop_watcher()
