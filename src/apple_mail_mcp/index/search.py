"""FTS5 search (BM25) and attachment-filename search over the index."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from .disk import is_mailbox_excluded

# FTS5 barewords; any other token must be quoted (``-`` = NOT, ``:`` =
# column filter, ``.@/'()^`` = syntax error).
_BAREWORD = re.compile(r"^[\w\u0080-\U0010ffff]+$")
_TOKEN = re.compile(r'"[^"]*"|[^\s"]+')  # balanced phrase | bare token
_FTS5_OPERATORS = {"OR", "AND", "NOT"}  # case-sensitive in FTS5
_COLUMNS = ("subject", "sender", "content")


class QuerySyntaxError(ValueError):
    """The query could not be turned into valid FTS5."""


def _quote(text: str) -> str:
    return '"' + text.replace('"', '""') + '"'


def _sanitize_bare_token(token: str) -> str:
    """Quote unless bareword/operator. Trailing ``*`` (prefix search) stays,
    outside the quotes; leading ``*`` is invalid FTS5 and dropped.
    """
    if token in _FTS5_OPERATORS:
        return token
    core = token.strip("*")
    if not core:
        return ""
    star = "*" if token.endswith("*") else ""
    return (core if _BAREWORD.match(core) else _quote(core)) + star


def sanitize_fts_query(query: str) -> str:
    """Escape for MATCH, keeping phrases, ``prefix*`` and OR/AND/NOT.

    Operators are binary in FTS5: leading, trailing or doubled ones become
    literal words. Unbalanced quotes are dropped.
    """
    parts = [
        # An empty phrase ("") is a syntax error.
        (t if t.strip('"').strip() else "")
        if t.startswith('"')
        else _sanitize_bare_token(t)
        for t in _TOKEN.findall(query)
    ]
    parts = [p for p in parts if p]
    out: list[str] = []
    for i, part in enumerate(parts):
        binary = (
            0 < i < len(parts) - 1
            and out[-1] not in _FTS5_OPERATORS
            and parts[i + 1] not in _FTS5_OPERATORS
        )
        out.append(
            _quote(part) if part in _FTS5_OPERATORS and not binary else part
        )
    return " ".join(out)


def _escape_all_special(query: str) -> str:
    """Every term quoted literally: the retry that cannot fail to parse."""
    words = (w.strip("*") for w in query.replace('"', " ").split())
    return " ".join(_quote(w) for w in words if w)


def local_day_start_epoch(day: str) -> float:
    """Epoch of local midnight (DST-aware) starting ``YYYY-MM-DD``."""
    return datetime.strptime(day, "%Y-%m-%d").astimezone().timestamp()


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def indexed_mailboxes(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Distinct (account, mailbox): a skip-scan of the UNIQUE index, O(#boxes).

    Two probes per step: SQLite only half-uses the index for row-value ``>``.
    """
    found: list[tuple[str, str]] = []
    cols = "SELECT account, mailbox FROM emails"
    row = conn.execute(f"{cols} ORDER BY account, mailbox LIMIT 1").fetchone()
    while row is not None:
        account, mailbox = row
        found.append((account, mailbox))
        row = (
            conn.execute(
                f"{cols} WHERE account = ? AND mailbox > ? "
                "ORDER BY mailbox LIMIT 1",
                (account, mailbox),
            ).fetchone()
            or conn.execute(
                f"{cols} WHERE account > ? ORDER BY account, mailbox LIMIT 1",
                (account,),
            ).fetchone()
        )
    return found


def _scope_filters(
    conn: sqlite3.Connection,
    account: str | Collection[str] | None = None,
    mailbox: str | None = None,
    exclude_mailboxes: Collection[str] | None = None,
    exclude_accounts: Collection[str] | None = None,
    before: str | None = None,
    after: str | None = None,
) -> tuple[list[str], list] | None:
    """Filters as index-only rowid subqueries, or None if nothing can match.

    Joining instead would read one row per match (plus, for dates, its body's
    overflow pages) before ranking prunes. ``{only}`` marks where a further
    ``AND`` goes, once per SELECT. Mailboxes resolve in Python against those
    that exist, so the usual no-op exclusion costs nothing.
    """
    accounts = {account} if isinstance(account, str) else set(account or ())
    accounts.discard("")
    boxes = indexed_mailboxes(conn)
    keep = [
        (a, m)
        for a, m in boxes
        if (not accounts or a in accounts)
        and a not in (exclude_accounts or ())
        and not is_mailbox_excluded(m, exclude_mailboxes)
    ]
    if mailbox:
        want = mailbox.casefold()
        # An exact path anywhere wins ("INBOX" must not match
        # "Archive/INBOX"); else match trailing segments.
        exact = any(m.casefold() == want for _, m in boxes)
        keep = [
            (a, m)
            for a, m in keep
            if m.casefold() == want
            or (not exact and m.casefold().endswith("/" + want))
        ]
    if not keep:
        return None

    subqueries: list[str] = []
    params: list = []
    if len(keep) < len(boxes):
        subqueries.append(
            "SELECT rowid FROM emails WHERE (account, mailbox) IN "
            "(SELECT value ->> 0, value ->> 1 FROM json_each(?)){only}"
        )
        params.append(json.dumps(keep))
    if after or before:
        lo = local_day_start_epoch(after) if after else float("-inf")
        hi = local_day_start_epoch(before) if before else float("inf")
        # Pre-v6 rows may lack date_epoch: parse their ISO string.
        legacy = "CAST(strftime('%s', date_received) AS REAL)"
        subqueries.append(
            "SELECT rowid FROM emails WHERE date_epoch >= ? "
            "AND date_epoch < ?{only} "
            "UNION ALL SELECT rowid FROM emails WHERE date_epoch IS NULL "
            f"AND {legacy} >= ? AND {legacy} < ?" + "{only}"
        )
        params += [lo, hi, lo, hi]
    return subqueries, params


# Below this many matches, probing each against the filters beats building
# the filters' full rowid sets.
_FEW_MATCHES = 200


def _rank_matches(
    conn: sqlite3.Connection, match: str, limit: int, offset: int, **filters
) -> list[tuple[int, float]]:
    """One page of (rowid, bm25), best first. Touches no message rows."""
    probe = "SELECT rowid FROM emails_fts WHERE emails_fts MATCH ? LIMIT ?"
    scope = _scope_filters(conn, **filters)
    if scope is None:
        conn.execute(probe, (match, 1)).fetchone()  # surface syntax errors
        return []
    subqueries, params = scope
    sql = (
        "SELECT rowid, bm25(emails_fts, 1.0, 0.5, 2.0) AS r "
        "FROM emails_fts WHERE emails_fts MATCH ?"
    )
    only = ""
    if subqueries:
        few = [str(r[0]) for r in conn.execute(probe, (match, _FEW_MATCHES))]
        if len(few) < _FEW_MATCHES:
            only = f" AND rowid IN ({', '.join(few)})"
    for q in subqueries:
        # Unary ``+`` is load-bearing: without it SQLite hands the rowid
        # list to FTS5, which re-runs the MATCH once per rowid.
        sql += f" AND +rowid IN ({q.format(only=only)})"
    sql += " ORDER BY r, rowid LIMIT ? OFFSET ?"
    return [
        (row[0], row[1])
        for row in conn.execute(sql, [match, *params, limit, offset])
    ]


@dataclass
class SearchResult:
    id: int
    account: str
    mailbox: str
    subject: str
    sender: str
    content_snippet: str
    date_received: str
    score: float


def _extract_snippet(content: str, max_length: int = 150) -> str:
    text = " ".join((content or "").split())
    if len(text) <= max_length:
        return text
    return text[:max_length].rsplit(" ", 1)[0] + "..."


_PAGE_SQL = """
    SELECT rowid, message_id, account, mailbox, subject, sender,
           substr(content, 1, 600) AS snippet, date_received
    FROM emails WHERE rowid IN (SELECT value FROM json_each(?1))
"""
# highlight()/snippet() re-tokenize each row they see, before LIMIT prunes:
# only ever run them on the ranked page. Unary ``+`` as in _rank_matches.
_PAGE_HIGHLIGHT_SQL = """
    SELECT e.rowid AS rowid, e.message_id, e.account, e.mailbox,
           highlight(emails_fts, 0, '**', '**') AS subject, e.sender,
           snippet(emails_fts, 2, '**', '**', '...', 32) AS snippet,
           e.date_received
    FROM emails_fts JOIN emails e ON emails_fts.rowid = e.rowid
    WHERE emails_fts MATCH ?2
      AND +emails_fts.rowid IN (SELECT value FROM json_each(?1))
"""


def search_fts(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 20,
    offset: int = 0,
    *,
    column: str | None = None,
    highlight: bool = False,
    **filters,
) -> list[SearchResult]:
    """BM25-ranked search. ``filters``: see :func:`_scope_filters`.

    A query FTS5 still rejects after sanitizing is retried with every term
    quoted. ``highlight`` wraps matches in ``**``.
    """
    error: sqlite3.OperationalError | None = None
    for match in (sanitize_fts_query(query), _escape_all_special(query)):
        if not match:
            return []
        if column in _COLUMNS:
            # Parens scope ALL terms; "subject:a b" scopes only the first.
            match = f"{column}:({match})"
        try:
            page = _rank_matches(conn, match, limit, offset, **filters)
            ids = json.dumps([rowid for rowid, _ in page])
            if highlight:
                cur = conn.execute(_PAGE_HIGHLIGHT_SQL, (ids, match))
            else:
                cur = conn.execute(_PAGE_SQL, (ids,))
            rows = {row["rowid"]: row for row in cur}
        except sqlite3.OperationalError as e:
            if not _is_fts_syntax_error(e):
                raise
            error = e
            continue
        return [
            SearchResult(
                id=row["message_id"],
                account=row["account"],
                mailbox=row["mailbox"],
                subject=row["subject"] or "",
                sender=row["sender"] or "",
                content_snippet=(row["snippet"] or "")
                if highlight
                else _extract_snippet(row["snippet"]),
                date_received=row["date_received"] or "",
                score=round(-rank, 3),  # bm25 is negative-is-better
            )
            for rowid, rank in page
            if (row := rows.get(rowid))  # deleted between the queries
        ]
    raise QuerySyntaxError(
        f"Could not parse search query {query!r}. Use plain words, "
        '"quoted phrases", prefix* terms, and OR/AND/NOT between terms.'
    ) from error


def _is_fts_syntax_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        s in msg
        for s in ("fts5: syntax error", "unknown special query", "no such col")
    )


def search_attachments(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 20,
    offset: int = 0,
    **filters,
) -> list[dict]:
    """Filename substring match, newest first."""
    scope = _scope_filters(conn, **filters)
    if scope is None:
        return []
    subqueries, params = scope
    where = "".join(
        f" AND a.email_rowid IN ({q.format(only='')})" for q in subqueries
    )
    # Escaped: "budget_2026" must not match "budgetX2026".
    return [
        dict(row)
        for row in conn.execute(
            "SELECT e.message_id, e.account, e.mailbox, e.subject, e.sender, "
            "e.date_received, a.filename "
            "FROM attachments a JOIN emails e ON a.email_rowid = e.rowid "
            f"WHERE a.filename LIKE ? ESCAPE '\\'{where} "
            "ORDER BY e.date_received DESC LIMIT ? OFFSET ?",
            [f"%{_like_escape(query)}%", *params, limit, offset],
        )
    ]


def detect_matched_columns(query: str, result: SearchResult) -> str:
    """Cheap substring guess; body is always listed."""
    terms = re.findall(r"[a-zA-Z0-9]+", query.lower())
    matched = [
        name
        for name in ("subject", "sender")
        if any(t in getattr(result, name).lower() for t in terms)
    ]
    return ", ".join([*matched, "body"])
