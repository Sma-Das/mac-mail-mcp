"""Read-only SQL over Mail's own ``MailData/Envelope Index``.

Live read/flagged state and listings in ms, no JXA. Schema notes:
- ``messages.ROWID`` is Mail's message id (= JXA ``msg.id()`` = .emlx name);
  ``messages.message_id`` is a 63-bit header hash that JSON floats mangle.
- ``date_received`` is Unix epoch; subject/sender are FKs.
- Gmail keeps every message in ``[Gmail]/All Mail``; INBOX etc. membership
  exists only in ``labels``.
- Mailbox URLs: ``scheme://<account uuid>/<percent-encoded path>``. Account
  names aren't stored: this module deals in UUIDs.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Collection, Generator, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

from . import disk


class MailboxNotFoundError(LookupError):
    """Unknown (vs. empty) mailbox: lets the caller fall back to JXA."""


@dataclass(frozen=True)
class EnvelopeMessageRow:
    message_id: int
    subject: str
    sender: str
    date_received: str  # local-time ISO: an LLM ranks "today" better
    account_uuid: str
    mailbox_name: str
    read: bool
    flagged: bool
    sender_name: str = ""
    date_epoch: float | None = None
    conversation_id: int | None = None
    automated: bool | None = None  # Mail's bulk verdict; None = no column
    in_my_conversation: bool = False  # TriageQuery.my_addresses wrote in it


def envelope_index_path(mail_dir: Path) -> Path:
    return mail_dir / "MailData" / "Envelope Index"


def locate() -> Path:
    """This Mac's Envelope Index; FileNotFoundError / PermissionError."""
    path = envelope_index_path(disk.find_mail_directory())
    if not path.exists():
        raise FileNotFoundError(path)
    return path


@contextlib.contextmanager
def connect(envelope_path: Path) -> Generator[sqlite3.Connection]:
    conn = sqlite3.connect(f"file:{envelope_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def local_midnight_epoch(days_back: int = 0) -> float:
    """DST-aware; same boundaries as MailCore.daysAgo(n) in JXA."""
    day = (datetime.now().astimezone() - timedelta(days=days_back)).date()
    return datetime(day.year, day.month, day.day).astimezone().timestamp()


def _local_iso(ts: float | None) -> str:
    if ts is None:
        return ""
    try:
        return datetime.fromtimestamp(ts, tz=UTC).astimezone().isoformat()
    except (ValueError, OverflowError, OSError):
        return ""


def _marks(values: Collection) -> str:
    return ", ".join("?" * len(values))


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(
        r[1] == column for r in conn.execute(f"PRAGMA table_info({table})")
    )


def _parse_mailbox_url(url: str | None) -> tuple[str, str]:
    """(account uuid, decoded path); ("", "") if malformed."""
    _, sep, rest = (url or "").partition("://")
    account, _, path = rest.partition("/")
    return (account, unquote(path)) if sep else ("", "")


def _mailboxes(conn: sqlite3.Connection) -> dict[int, tuple[str, str]]:
    return {
        int(rowid): _parse_mailbox_url(url)
        for rowid, url in conn.execute(
            "SELECT ROWID, url FROM mailboxes WHERE url IS NOT NULL"
        )
    }


_ALIAS_GROUPS = (  # mirrors MailCore.getMailbox() in mail_core.js
    ("inbox",),
    ("sent", "sent items", "sent messages", "sent mail"),
    ("trash", "deleted items", "deleted messages", "bin"),
    ("drafts", "draft"),
    ("junk", "junk email", "spam"),
    ("archive", "all mail"),
)
MAILBOX_ALIASES: dict[str, tuple[str, ...]] = {
    name: tuple(n for n in group if n != name)
    for group in _ALIAS_GROUPS
    for name in group
}


def _normalize(mailbox: str) -> str:
    return mailbox.strip().strip("/").casefold()


def _leaf(path: str) -> str:
    return path.casefold().rsplit("/", 1)[-1]


def _match_boxes(boxes: Iterable[tuple[int, str]], name: str) -> list[int]:
    """Exact path ("INBOX" ≠ "Archive/INBOX"), else leaf ("Sent Mail" →
    "[Gmail]/Sent Mail").
    """
    boxes = list(boxes)
    return [r for r, path in boxes if path.casefold() == name] or [
        r for r, path in boxes if _leaf(path) == name
    ]


def _in_mailboxes(
    conn: sqlite3.Connection, ids: list[int]
) -> tuple[str, list[int]]:
    """Membership condition: own mailbox or Gmail label."""
    own = f"m.mailbox IN ({_marks(ids)})"
    if not _has_column(conn, "labels", "mailbox_id"):
        return own, ids
    return (
        f"({own} OR m.ROWID IN (SELECT message_id FROM labels "
        f"WHERE mailbox_id IN ({_marks(ids)})))",
        [*ids, *ids],
    )


def _select_messages(
    conn: sqlite3.Connection,
    where: list[str],
    params: list,
    *,
    limit: int = -1,
    mine: tuple[str, list] = ("0", []),
) -> sqlite3.Cursor:
    """Newest first. Columns that vary by Mail version degrade to ''/NULL.
    ``mine``: SELECT-list condition, so its params bind first.
    """
    name, conversation, automated = (
        f"{alias}.{column}" if _has_column(conn, table, column) else fallback
        for alias, table, column, fallback in (
            ("a", "addresses", "comment", "''"),
            ("m", "messages", "conversation_id", "NULL"),
            ("m", "messages", "automated_conversation", "NULL"),
        )
    )
    return conn.execute(
        f"""
        SELECT m.ROWID AS rowid, m.mailbox AS mailbox, mb.url AS url,
               COALESCE(s.subject, '') AS subject,
               COALESCE(a.address, '') AS sender,
               COALESCE({name}, '') AS sender_name,
               m.date_received AS epoch, m.read AS read, m.flagged AS flagged,
               {conversation} AS conversation_id, {automated} AS automated,
               ({mine[0]}) AS mine
        FROM messages m
        LEFT JOIN subjects  s  ON m.subject = s.ROWID
        LEFT JOIN addresses a  ON m.sender  = a.ROWID
        LEFT JOIN mailboxes mb ON m.mailbox = mb.ROWID
        WHERE m.deleted = 0 AND {" AND ".join(where) or "1"}
        ORDER BY m.date_received DESC, m.ROWID DESC LIMIT ?
        """,
        [*mine[1], *params, limit],
    )


def _to_row(r: sqlite3.Row) -> EnvelopeMessageRow:
    account, mailbox = _parse_mailbox_url(r["url"])
    epoch = None if r["epoch"] is None else float(r["epoch"])
    return EnvelopeMessageRow(
        message_id=r["rowid"],
        subject=r["subject"],
        sender=r["sender"],
        date_received=_local_iso(epoch),
        account_uuid=account,
        mailbox_name=mailbox,
        read=bool(r["read"]),
        flagged=bool(r["flagged"]),
        sender_name=r["sender_name"],
        date_epoch=epoch,
        conversation_id=r["conversation_id"],
        automated=None if r["automated"] is None else r["automated"] > 0,
        in_my_conversation=bool(r["mine"]),
    )


def fetch_recent_messages(
    envelope_path: Path,
    *,
    account_uuid: str | None,
    mailbox_name: str | None,
    filter_kind: str,
    limit: int,
) -> list[EnvelopeMessageRow]:
    """Newest ``limit`` messages of a mailbox / account / everything."""
    where: list[str] = []
    params: list = []
    with connect(envelope_path) as conn:
        if account_uuid or mailbox_name:
            boxes = [
                (rowid, path)
                for rowid, (account, path) in _mailboxes(conn).items()
                if account_uuid in (None, "", account)
            ]
            ids = [rowid for rowid, _ in boxes]
            if mailbox_name:
                want = _normalize(mailbox_name)
                ids = next(
                    filter(
                        None,
                        (
                            _match_boxes(boxes, name)
                            for name in (want, *MAILBOX_ALIASES.get(want, ()))
                        ),
                    ),
                    [],
                )
                if not ids:
                    raise MailboxNotFoundError(
                        f"no mailbox named {mailbox_name!r} in account "
                        f"{account_uuid} in Envelope Index"
                    )
                condition, params = _in_mailboxes(conn, ids)
            else:
                condition, params = f"m.mailbox IN ({_marks(ids)})", ids
            where.append(condition)
        if filter_kind == "unread":
            where.append("m.read = 0")
        elif filter_kind == "flagged":
            where.append("m.flagged = 1")
        elif filter_kind in ("today", "last_7_days", "this_week"):
            where.append("m.date_received >= ?")
            days_back = 0 if filter_kind == "today" else 7
            params = [*params, local_midnight_epoch(days_back)]
        cursor = _select_messages(conn, where, params, limit=limit)
        return [_to_row(r) for r in cursor]


def fetch_location(
    envelope_path: Path, message_id: int
) -> tuple[str, str] | None:
    """(account uuid, mailbox path) of the message's own mailbox; None if
    gone or marked deleted.
    """
    with connect(envelope_path) as conn:
        row = conn.execute(
            "SELECT mb.url FROM messages m "
            "JOIN mailboxes mb ON mb.ROWID = m.mailbox "
            "WHERE m.ROWID = ? AND m.deleted = 0",
            (message_id,),
        ).fetchone()
    account, mailbox = _parse_mailbox_url(row[0] if row else None)
    return (account, mailbox) if account and mailbox else None


def fetch_flags(
    envelope_path: Path, message_ids: list[int]
) -> dict[int, tuple[bool, bool]]:
    """Live {id: (read, flagged)}, absent if gone; the .emlx footer is only
    a snapshot.
    """
    out: dict[int, tuple[bool, bool]] = {}
    with connect(envelope_path) as conn:
        for start in range(0, len(message_ids), 500):
            chunk = message_ids[start : start + 500]
            for rowid, read, flagged in conn.execute(
                "SELECT ROWID, read, flagged FROM messages "
                f"WHERE deleted = 0 AND ROWID IN ({_marks(chunk)})",
                chunk,
            ):
                out[rowid] = (bool(read), bool(flagged))
    return out


NON_TRIAGE_MAILBOXES = frozenset(
    {
        "outbox",
        *(
            name
            for group in _ALIAS_GROUPS
            if group[0] in ("sent", "trash", "drafts", "junk")
            for name in group
        ),
    }
)


@dataclass(frozen=True)
class TriageQuery:
    status: str = "unread_or_flagged"  # | "unread" | "flagged" | "any"
    since_epoch: float | None = None
    # () = every mailbox except NON_TRIAGE_MAILBOXES
    mailbox_names: tuple[str, ...] = ("INBOX",)
    account_uuids: tuple[str, ...] = ()  # () = all
    exclude_account_uuids: tuple[str, ...] = ()
    # Exclusive (date_received, ROWID) keyset cursor: pages never skip/repeat.
    before: tuple[float, int] | None = None
    limit: int = 50
    my_addresses: tuple[str, ...] = ()  # lowercased


def _my_conversations(
    conn: sqlite3.Connection, my_addresses: tuple[str, ...], hidden: list[int]
) -> tuple[str, list]:
    """Condition: you wrote in ``m``'s conversation. Probed per returned row
    via the conversation index (listing yours up front scans the table).
    Messages in ``hidden`` mailboxes never count: a reply that exists only in
    an excluded account must leave no trace.
    """
    mine = sorted({a for a in my_addresses if a})
    if not mine or not _has_column(conn, "messages", "conversation_id"):
        return "0", []
    return (
        "m.conversation_id != 0 AND EXISTS (SELECT 1 FROM messages mm "
        "WHERE mm.conversation_id = m.conversation_id AND +mm.deleted = 0 "
        f"AND +mm.mailbox NOT IN ({_marks(hidden)}) AND +mm.sender IN ("
        f"SELECT ROWID FROM addresses WHERE LOWER(address) IN "
        f"({_marks(mine)})))",
        [*hidden, *mine],
    )


def fetch_triage_candidates(
    envelope_path: Path, q: TriageQuery
) -> list[EnvelopeMessageRow]:
    """Cross-account candidates, newest first."""
    with connect(envelope_path) as conn:
        hidden: list[int] = []
        by_account: dict[str, list[tuple[int, str]]] = {}
        for rowid, (account, path) in _mailboxes(conn).items():
            if account in q.exclude_account_uuids:
                hidden.append(rowid)
            elif not q.account_uuids or account in q.account_uuids:
                by_account.setdefault(account, []).append((rowid, path))
        wanted = {_normalize(m) for m in q.mailbox_names}
        keep = [
            rowid
            for boxes in by_account.values()
            for rowid in (
                {r for want in wanted for r in _match_boxes(boxes, want)}
                if wanted
                else [
                    r for r, p in boxes if _leaf(p) not in NON_TRIAGE_MAILBOXES
                ]
            )
        ]
        if not keep:
            return []

        condition, params = _in_mailboxes(conn, keep)
        where = [condition]
        if q.status != "any":
            where.append(
                {
                    "unread": "m.read = 0",
                    "flagged": "m.flagged = 1",
                    "unread_or_flagged": "(m.read = 0 OR m.flagged = 1)",
                }[q.status]
            )
        if q.since_epoch is not None:
            where.append("m.date_received >= ?")
            params = [*params, q.since_epoch]
        if q.before is not None:
            where.append("(m.date_received, m.ROWID) < (?, ?)")
            params = [*params, *q.before]
        cursor = _select_messages(
            conn,
            where,
            params,
            limit=q.limit,
            mine=_my_conversations(conn, q.my_addresses, hidden),
        )
        return [_to_row(r) for r in cursor]


def iter_live_rows(
    envelope_path: Path,
    *,
    since_epoch: float,
    exclude_account_uuids: Collection[str] = frozenset(),
) -> Iterator[dict]:
    """Live state for the remote agent: everything since ``since_epoch`` plus
    all unread/flagged. ``mailbox_paths`` = own mailbox + Gmail labels.
    """
    with connect(envelope_path) as conn:
        boxes = _mailboxes(conn)
        labels: dict[int, list[int]] = {}
        if _has_column(conn, "labels", "mailbox_id"):
            for rowid, box in conn.execute(
                "SELECT message_id, mailbox_id FROM labels"
            ):
                labels.setdefault(rowid, []).append(box)
        for r in _select_messages(
            conn,
            ["(m.date_received >= ? OR m.read = 0 OR m.flagged = 1)"],
            [since_epoch],
        ):
            account, own_path = boxes.get(r["mailbox"], ("", ""))
            if not account or account in exclude_account_uuids:
                continue
            paths = [own_path]
            for box in labels.get(r["rowid"], ()):
                label_account, path = boxes.get(box, ("", ""))
                if label_account == account:
                    paths.append(path)
            yield {
                "rowid": r["rowid"],
                "account": account,
                "mailbox": own_path,
                "mailbox_paths": [p for p in dict.fromkeys(paths) if p],
                "subject": r["subject"],
                "sender": r["sender"].lower(),
                "sender_name": r["sender_name"],
                "date_epoch": None if r["epoch"] is None else float(r["epoch"]),
                "read": bool(r["read"]),
                "flagged": bool(r["flagged"]),
                "conversation_id": r["conversation_id"],
            }
