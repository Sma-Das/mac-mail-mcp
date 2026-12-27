"""Classic Outlook for Windows via its COM object model.

Reads whatever the profile has open (primary, shared, delegate, Online Archive,
IMAP/POP, PST); no app registration or tenant consent. The new (WebView)
Outlook has no COM API: use Graph.

* ``Folder.GetTable()`` = columns without MailItems: ~10x fewer cross-process
  calls than ``Folder.Items``.
* Content-indexed DASL (``ci_*``) if the store has Instant Search, else
  ``like '%term%'`` scans.
* Dates are filtered in Python on newest-first rows: scans stop early and no
  locale-formatted date enters a filter.
* COM objects belong to the STA that made them: every call runs on one worker
  thread.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from operator import attrgetter
from pathlib import Path
from typing import Any, TypeVar

from ..config import Config
from ..models import (
    Account,
    AttachmentSummary,
    EmailFilter,
    EmailFull,
    EmailSummary,
    Mailbox,
    Recipient,
    SearchScope,
)
from ..text import Term, html_to_text, parse_query
from .base import (
    WELL_KNOWN_FOLDERS,
    Backend,
    DateWindow,
    Hit,
    NotFoundError,
    OutlookError,
    RawAttachment,
    SearchOutcome,
    filter_window,
    find_attachment,
    iso,
    only_folder,
    search_page,
    summary_matches_mailbox,
)

T = TypeVar("T")

_PT = "http://schemas.microsoft.com/mapi/proptag/"
PR_SENDER_SMTP = _PT + "0x5D01001F"
PR_SENT_REPRESENTING_SMTP = _PT + "0x5D02001F"
PR_SMTP_ADDRESS = _PT + "0x39FE001F"
PR_FLAG_STATUS = _PT + "0x10900003"
# "UnRead" is blocked as a Table column; MSGFLAG_READ (bit 0) is not.
PR_MESSAGE_FLAGS = _PT + "0x0E070003"
MSGFLAG_READ = 0x1
PR_HASATTACH = _PT + "0x0E1B000B"
PR_INTERNET_MESSAGE_ID = _PT + "0x1035001F"
PR_MESSAGE_DELIVERY_TIME = _PT + "0x0E060040"
PR_CLIENT_SUBMIT_TIME = _PT + "0x00390040"
PR_ATTACH_MIME_TAG = _PT + "0x370E001F"
PR_ATTACH_CONTENT_ID = _PT + "0x3712001F"
PR_ATTACHMENT_HIDDEN = _PT + "0x7FFE000B"
PR_MAILBOX_OWNER_ENTRYID = _PT + "0x661B0102"
PR_MAILBOX_OWNER_NAME = _PT + "0x661C001F"

DASL_SUBJECT = "urn:schemas:httpmail:subject"
DASL_FROM_NAME = "urn:schemas:httpmail:fromname"
DASL_FROM_EMAIL = "urn:schemas:httpmail:fromemail"
DASL_BODY = "urn:schemas:httpmail:textdescription"
DASL_READ = "urn:schemas:httpmail:read"
# Namespaced date columns are UTC; built-in ones ("ReceivedTime") are local.
DASL_DATE_RECEIVED = "urn:schemas:httpmail:datereceived"

OL_MAIL_ITEM = 0
OL_USER_ITEMS = 0
OL_FLAG_MARKED = 2
OL_FORMAT_HTML = 2
OL_BY_REFERENCE = 4  # cloud ("modern") attachment: a link, not a file

# Store.ExchangeStoreType
_STORE_TYPES = {
    0: "exchange-primary",
    1: "exchange-delegate",
    3: "local",
    4: "exchange-additional",
}
_PUBLIC_FOLDERS = 2
_OTHER_EXCHANGE = {1, 4}  # mailboxes other than the user's own
# Account.AccountType
_ACCOUNT_TYPES = {
    0: "exchange",
    1: "imap",
    2: "pop3",
    3: "http",
    4: "eas",
    5: "other",
}
_IMPORTANCE = {0: "low", 1: "normal", 2: "high"}

# OlDefaultFolders: GetDefaultFolder() works in any mailbox language.
_DEFAULT_FOLDERS = {
    "inbox": 6,
    "sentitems": 5,
    "drafts": 16,
    "deleteditems": 3,
    "junkemail": 23,
    "outbox": 4,
}

TABLE_COLUMNS = [
    "EntryID",
    "Subject",
    "SenderName",
    PR_SENDER_SMTP,
    "SenderEmailAddress",
    DASL_DATE_RECEIVED,
    PR_MESSAGE_FLAGS,
    PR_FLAG_STATUS,
    PR_HASATTACH,
]

_ENTRY_ID = re.compile(r"[0-9A-Fa-f]{16,2048}")
_SMTP = re.compile(r"[\w.+'-]+@[\w-]+(\.[\w-]+)+")
_ATTACHMENT_SCAN_LIMIT = 2000  # opened messages per attachment search

# HRESULTs, as pywin32's signed 32-bit ints.
_HR_CLASS_NOT_REGISTERED = {
    -2147221005,  # CO_E_CLASSSTRING
    -2147221164,  # REGDB_E_CLASSNOTREG
}
_HR_SERVER_EXEC_FAILURE = -2146959355  # CO_E_SERVER_EXEC_FAILURE
_HR_DISCONNECTED = {
    -2147023174,  # RPC_S_SERVER_UNAVAILABLE
    -2147417848,  # RPC_E_DISCONNECTED
    -2147023170,  # RPC_S_CALL_FAILED
    -2147418111,  # RPC_E_CALL_REJECTED (Outlook busy / shutting down)
}


def hresult(exc: BaseException) -> int | None:
    for code in (getattr(exc, "hresult", None), *exc.args[:1]):
        if isinstance(code, int):
            return code
    return None


def describe_com_error(exc: BaseException) -> str:
    """com_error(hresult, strerror, excepinfo, argerror): excepinfo[2] is
    Outlook's own, usually actionable, text.
    """
    args = exc.args
    if len(args) >= 3 and isinstance(args[2], tuple) and len(args[2]) > 2:
        if args[2][2]:
            return str(args[2][2])
    if len(args) >= 2 and args[1]:
        return str(args[1])
    return str(exc)


def com_utc(value: Any) -> datetime | None:
    """A COM date holding UTC. pywin32 labels every VT_DATE UTC, true or not;
    Outlook's "no date" is 4501-01-01.
    """
    if not isinstance(value, datetime) or value.year >= 4500:
        return None
    return value.replace(tzinfo=UTC)


def com_local(value: Any) -> datetime | None:
    """A COM date holding local wall-clock time."""
    utc = com_utc(value)
    return utc and utc.replace(tzinfo=None).astimezone(UTC)


def _try(fn: Callable[[], Any], default: Any = None) -> Any:
    """``fn()``, or ``default`` on failure / None. Item types lack each
    other's properties and Outlook raises for those. A dead connection isn't a
    missing property: re-raised for run() to reconnect.
    """
    try:
        value = fn()
    except Exception as exc:
        if hresult(exc) in _HR_DISCONNECTED:
            raise
        return default
    return default if value is None else value


def _get(obj: Any, path: str, default: Any = None) -> Any:
    """Dotted attribute path."""
    return _try(lambda: attrgetter(path)(obj), default)


def _str(obj: Any, path: str) -> str:
    return str(_get(obj, path, ""))


def _prop(obj: Any, schema: str, default: Any = None) -> Any:
    value = _try(lambda: obj.PropertyAccessor.GetProperty(schema))
    return default if value in (None, "") else value


def _items(collection: Any) -> Iterator[Any]:
    """1-based, by index: dynamic dispatch has no reliable iterator."""
    for i in range(1, int(collection.Count) + 1):
        yield collection.Item(i)


def _list(obj: Any, path: str) -> list[Any]:
    """A child collection, up to its first unreadable item."""
    out: list[Any] = []
    _try(lambda: out.extend(_items(attrgetter(path)(obj))))
    return out


def _exchange_smtp(entry: Any) -> str:
    return str(_try(lambda: entry.GetExchangeUser().PrimarySmtpAddress, ""))


def _smtp_in(text: str) -> str:
    """SMTP address inside a store name, e.g. "Archive - a@b.c"."""
    match = _SMTP.search(text or "")
    return match.group(0) if match else ""


def _attachment_name(att: Any) -> str:
    return _str(att, "FileName") or _str(att, "DisplayName")


def build_dasl(terms: list[Term], scope: SearchScope, indexed: bool) -> str:
    """AND over ``terms``, OR over the scope's fields. Address columns are
    never content-indexed: always ``like``.
    """
    by_scope = {
        "subject": [DASL_SUBJECT],
        "sender": [DASL_FROM_NAME, DASL_FROM_EMAIL, PR_SENDER_SMTP],
        "body": [DASL_BODY],
    }
    fields = by_scope.get(scope) or [f for fs in by_scope.values() for f in fs]

    def clause(field: str, term: Term) -> str:
        value = term.text.replace("'", "''")
        if indexed and field not in (DASL_FROM_EMAIL, PR_SENDER_SMTP):
            op = "ci_startswith" if term.prefix else "ci_phrasematch"
            return f"\"{field}\" {op} '{value}'"
        return f"\"{field}\" like '%{value.replace('%', '')}%'"

    return "@SQL=" + " AND ".join(
        "(" + " OR ".join(clause(f, term) for f in fields) + ")"
        for term in terms
    )


@dataclass
class _Store:
    obj: Any
    name: str
    id: str
    email: str
    type: str
    # Every name the mailbox goes by; excluding any of them hides it.
    aliases: tuple[str, ...]
    # Exchange store with unknown owner: hidden if exclusions are configured
    # (fail closed).
    unresolved: bool
    root_path: str = ""


def _co_initialize() -> None:
    import pythoncom  # type: ignore[import-not-found]

    pythoncom.CoInitialize()


def _connect_outlook() -> Any:
    """Attach to the running Outlook, else start the default profile."""
    import pywintypes  # type: ignore[import-not-found]
    import win32com.client  # type: ignore[import-not-found]

    try:
        return win32com.client.GetActiveObject("Outlook.Application")
    except pywintypes.com_error:
        pass
    try:
        return win32com.client.dynamic.Dispatch("Outlook.Application")
    except pywintypes.com_error as exc:
        code = hresult(exc)
        if code in _HR_CLASS_NOT_REGISTERED:
            raise OutlookError(
                "Classic Outlook is not installed (Outlook.Application is "
                "not registered). The new Outlook for Windows has no COM "
                "API: set OUTLOOK_MCP_BACKEND=graph to use Microsoft Graph."
            ) from exc
        if code == _HR_SERVER_EXEC_FAILURE:
            raise OutlookError(
                "Could not start or attach to Outlook. This usually means "
                "Outlook and the MCP host run at different privilege "
                "levels (one 'as administrator'). Run both unelevated."
            ) from exc
        raise OutlookError(
            f"Could not connect to Outlook: {describe_com_error(exc)}"
        ) from exc


class ComBackend(Backend):
    name = "com"

    def __init__(
        self,
        config: Config,
        app_factory: Callable[[], Any] | None = None,
        thread_initializer: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(config)
        if app_factory is None:
            if sys.platform != "win32":
                raise OutlookError(
                    "The COM backend needs Windows with classic Outlook. "
                    "Use OUTLOOK_MCP_BACKEND=graph on other platforms."
                )
            app_factory = _connect_outlook
            thread_initializer = thread_initializer or _co_initialize
        self._app_factory = app_factory
        self._sta = ThreadPoolExecutor(1, "outlook-com", thread_initializer)
        self._reset()

    # ── Plumbing ────────────────────────────────────────────────────────

    async def run(self, fn: Callable[..., T], *args: Any) -> T:
        def call() -> T:
            try:
                return fn(*args)
            except Exception as exc:
                if hresult(exc) not in _HR_DISCONNECTED:
                    raise
                # Outlook closed or restarted under us: reconnect once.
                self._reset()
                return fn(*args)

        timeout = self.config.timeout_seconds
        future = asyncio.get_running_loop().run_in_executor(self._sta, call)
        try:
            return await asyncio.wait_for(future, timeout)
        except TimeoutError as exc:
            raise OutlookError(
                f"Outlook did not answer within {timeout:.0f}s. If Outlook "
                "shows a 'program is trying to access e-mail address "
                "information' prompt, answer it, or ask IT to allow "
                "programmatic access (Trust Center > Programmatic Access). "
                "Large searches can also take this long; narrow them with "
                "account= or mailbox=."
            ) from exc

    def close(self) -> None:
        self._sta.shutdown(wait=False, cancel_futures=True)

    def _reset(self) -> None:
        self._ns: Any = None
        self._stores: list[_Store] | None = None
        self._stores_at = 0.0
        self._indexed: dict[str, bool] = {}

    @property
    def ns(self) -> Any:
        if self._ns is None:
            ns = self._app_factory().GetNamespace("MAPI")
            # No-op if signed in, else the default profile; never a dialog.
            _try(lambda: ns.Logon("", "", False, False))
            self._ns = ns
        return self._ns

    # ── Accounts ────────────────────────────────────────────────────────

    def _all_stores(self) -> list[_Store]:
        # Re-read once a minute: a new shared mailbox needs no restart.
        if self._stores is not None and time.monotonic() - self._stores_at < 60:
            return self._stores
        by_store = {
            _get(acct, "DeliveryStore.StoreID"): (
                _str(acct, "SmtpAddress"),
                _ACCOUNT_TYPES.get(_get(acct, "AccountType", 5), "other"),
            )
            for acct in _list(self.ns, "Accounts")
        }
        stores: list[_Store] = []
        for store in _items(self.ns.Stores):
            sid = _get(store, "StoreID")
            name = _get(store, "DisplayName")
            est = _get(store, "ExchangeStoreType", 3)
            # None: a disconnected PST or an unreachable mailbox.
            if sid is None or name is None or est == _PUBLIC_FOLDERS:
                continue
            email, acct_type = by_store.get(sid, ("", ""))
            kind = _STORE_TYPES.get(est, "local")
            if kind == "local":
                is_pst = _str(store, "FilePath").lower().endswith(".pst")
                kind = "pst" if is_pst else acct_type or "local"
            owner_name, owner_smtp = self._store_owner(store)
            email = email or owner_smtp or _smtp_in(name)
            names = (name, email, owner_name, owner_smtp)
            stores.append(
                _Store(
                    store,
                    name,
                    sid,
                    email,
                    kind,
                    aliases=tuple(n for n in names if n),
                    unresolved=est in _OTHER_EXCHANGE and not email,
                )
            )
        self._stores = stores
        self._stores_at = time.monotonic()
        return stores

    def _store_owner(self, store: Any) -> tuple[str, str]:
        """(name, SMTP). Shared and archive stores get names like "Support";
        the owner is the stable identity to match exclusions against.
        """

        def entry() -> Any:
            accessor = store.PropertyAccessor
            return self.ns.GetAddressEntryFromID(
                accessor.BinaryToString(
                    accessor.GetProperty(PR_MAILBOX_OWNER_ENTRYID)
                )
            )

        owner = _try(entry)
        name = str(_prop(store, PR_MAILBOX_OWNER_NAME, "")) or _str(
            owner, "Name"
        )
        return name, _exchange_smtp(owner) or _smtp_in(name)

    def _hidden(self, store: _Store) -> bool:
        return bool(self.config.exclude_accounts) and (
            store.unresolved or self.config.is_hidden(*store.aliases)
        )

    def _visible_stores(self) -> list[_Store]:
        return [s for s in self._all_stores() if not self._hidden(s)]

    def _store(self, account: str | None) -> _Store:
        visible = self._visible_stores()
        picked = self._pick_account(
            account, visible, lambda s: (s.name, s.id, *s.aliases)
        )
        if picked:
            return picked
        default_id = _get(self.ns, "DefaultStore.StoreID")
        return next((s for s in visible if s.id == default_id), visible[0])

    def _targets(self, account: str | None) -> list[_Store]:
        return [self._store(account)] if account else self._visible_stores()

    def list_accounts(self) -> list[Account]:
        return [
            {"name": s.name, "id": s.id, "email": s.email, "type": s.type}
            for s in self._visible_stores()
        ]

    # ── Folders ─────────────────────────────────────────────────────────

    def _root(self, store: _Store) -> Any:
        root = store.obj.GetRootFolder()
        store.root_path = store.root_path or _str(root, "FolderPath")
        return root

    def _folder_name(self, store: _Store, folder: Any) -> str:
        if not store.root_path:
            self._root(store)
        path = _str(folder, "FolderPath").removeprefix(store.root_path)
        name = "/".join(p for p in path.split("\\") if p)
        return name or _str(folder, "Name")

    def _walk(self, store: _Store) -> Iterator[Any]:
        """Mail folders, depth first; other item types prune their subtree."""
        stack = _list(self._root(store), "Folders")[::-1]
        while stack:
            folder = stack.pop()
            if _get(folder, "DefaultItemType", OL_MAIL_ITEM) == OL_MAIL_ITEM:
                yield folder
                stack.extend(reversed(_list(folder, "Folders")))

    def _folder(self, store: _Store, mailbox: str | None) -> Any:
        name = (mailbox or self.config.default_mailbox).strip()
        parts = [p for p in re.split(r"[/\\]", name) if p]
        if not parts:
            raise ValueError("mailbox must not be empty")
        # Outlook's own FolderPath starts with the store name.
        if len(parts) > 1 and parts[0].casefold() in (
            store.name.casefold(),
            store.email.casefold(),
        ):
            parts = parts[1:]
        folder = None
        kind = _DEFAULT_FOLDERS.get(
            WELL_KNOWN_FOLDERS.get(parts[0].casefold(), "")
        )
        if kind is not None:
            # None if the store has no such folder (common for PSTs).
            folder = _try(lambda: store.obj.GetDefaultFolder(kind))
        by_leaf = folder is None and len(parts) == 1
        if folder is None:
            folder = self._root(store)
        else:
            parts = parts[1:]

        def named(folders: Iterator[Any], leaf: str) -> Iterator[Any]:
            leaf = leaf.casefold()
            return (f for f in folders if _str(f, "Name").casefold() == leaf)

        for part in parts:
            folder = next(named(_items(folder.Folders), part), None)
            if folder is None:
                return only_folder(
                    name,
                    list(named(self._walk(store), part)) if by_leaf else [],
                    lambda f: self._folder_name(store, f),
                    f" in {store.name}",
                )
        return folder

    def list_mailboxes(self, account: str | None) -> list[Mailbox]:
        store = self._store(account)
        out: list[Mailbox] = []
        for folder in self._walk(store):
            if len(out) >= self.config.search_max_folders:
                break
            out.append(
                {
                    "name": self._folder_name(store, folder),
                    "unread_count": int(_get(folder, "UnReadItemCount", 0)),
                    "total_count": int(_get(folder, "Items.Count", 0)),
                }
            )
        return out

    # ── Tables ──────────────────────────────────────────────────────────

    def _rows(self, folder: Any, restriction: str) -> Iterator[tuple]:
        """TABLE_COLUMNS, newest first."""
        table = folder.GetTable(restriction, OL_USER_ITEMS)
        columns = table.Columns
        columns.RemoveAll()
        for col in TABLE_COLUMNS:
            columns.Add(col)
        table.Sort("[ReceivedTime]", True)
        while not table.EndOfTable:
            row = table.GetNextRow()
            if row is None:
                break
            yield tuple(row.GetValues())

    @staticmethod
    def _summary(values: tuple, store: _Store, mailbox: str) -> Hit:
        (
            entry_id,
            subject,
            sender_name,
            sender_smtp,
            sender_addr,
            received,
            msg_flags,
            flag,
            has_att,
        ) = values
        when = com_utc(received)
        # Else an Exchange X.500 DN.
        address = sender_addr if "@" in str(sender_addr or "") else ""
        return {
            "id": str(entry_id),
            "subject": str(subject or ""),
            "sender": str(sender_smtp or address or sender_name or ""),
            "sender_name": str(sender_name or ""),
            "date_received": iso(when),
            "read": bool(int(msg_flags or 0) & MSGFLAG_READ),
            "flagged": flag == OL_FLAG_MARKED,
            "has_attachments": bool(has_att),
            "account": store.name,
            "account_id": store.id,
            "mailbox": mailbox,
        }, when

    def _scan(
        self,
        folder: Any,
        store: _Store,
        restriction: str,
        window: DateWindow,
        want: int,
        accept: Callable[[EmailSummary], bool] = lambda _: True,
    ) -> list[Hit]:
        mailbox = self._folder_name(store, folder)
        out: list[Hit] = []
        for values in self._rows(folder, restriction):
            summary, when = self._summary(values, store, mailbox)
            if window.after and (when is None or when < window.after):
                break  # newest first: nothing older can match
            if window.contains(when) and accept(summary):
                out.append((summary, when))
                if len(out) >= want:
                    break
        return out

    def get_emails(
        self,
        account: str | None,
        mailbox: str | None,
        filter: EmailFilter,
        limit: int,
        offset: int,
    ) -> list[EmailSummary]:
        store = self._store(account)
        restriction = {
            "unread": f'@SQL="{DASL_READ}" = 0',
            "flagged": f'@SQL="{PR_FLAG_STATUS}" = {OL_FLAG_MARKED}',
        }.get(filter, "")
        rows = self._scan(
            self._folder(store, mailbox),
            store,
            restriction,
            filter_window(filter),
            offset + limit,
        )
        return [summary for summary, _ in rows[offset:]]

    # ── Search ──────────────────────────────────────────────────────────

    def search(
        self,
        query: str,
        account: str | None,
        mailbox: str | None,
        scope: SearchScope,
        limit: int,
        offset: int,
        window: DateWindow,
        exclude_mailboxes: set[str],
    ) -> SearchOutcome:
        terms = parse_query(query)
        if not terms:
            raise ValueError("query has no search terms")
        budget = self.config.timeout_seconds * 0.75
        deadline = time.monotonic() + budget
        max_folders = self.config.search_max_folders
        partial: str | None = None

        targets: list[tuple[_Store, Any]] = []
        for store in self._targets(account):
            if mailbox:
                try:
                    targets.append((store, self._folder(store, mailbox)))
                except NotFoundError:
                    if account:
                        raise
                continue
            targets.extend(
                (store, folder)
                for folder in self._walk(store)
                if not summary_matches_mailbox(
                    self._folder_name(store, folder), exclude_mailboxes
                )
            )
        if mailbox and not targets:
            raise NotFoundError(f"No folder {mailbox!r} in any account.")
        if len(targets) > max_folders:
            partial = (
                f"Searched the first {max_folders} of {len(targets)} folders "
                "(search.max_folders). Pass account= or mailbox= to search "
                "the rest."
            )

        opened = 0
        needles = [t.text.casefold() for t in terms]

        def attachment_matches(summary: EmailSummary) -> bool:
            nonlocal opened
            if opened >= _ATTACHMENT_SCAN_LIMIT:
                return False
            opened += 1
            item = self._open(summary)
            names = [
                _attachment_name(a).casefold()
                for a in _list(item, "Attachments")
            ]
            return all(any(n in name for name in names) for n in needles)

        hits: list[Hit] = []
        for store, folder in targets[:max_folders]:
            if time.monotonic() > deadline:
                partial = (
                    f"Stopped after {budget:.0f}s; results cover the folders "
                    "searched so far. Pass account= or mailbox= to narrow."
                )
                break
            if scope == "attachments":
                hits += self._scan(
                    folder,
                    store,
                    # Not httpmail:hasattachment: it misses inline parts.
                    f'@SQL="{PR_HASATTACH}" = 1',
                    window,
                    offset + limit,
                    attachment_matches,
                )
            else:
                hits += self._scan_terms(
                    folder, store, terms, scope, window, offset + limit
                )
        if opened >= _ATTACHMENT_SCAN_LIMIT and not partial:
            partial = (
                f"Checked attachment names on the {_ATTACHMENT_SCAN_LIMIT} "
                "newest messages with attachments; narrow with account=, "
                "mailbox= or after=."
            )

        def body(summary: EmailSummary) -> str:
            if scope not in ("all", "body") or time.monotonic() >= deadline:
                return ""
            item = self._open(summary)
            return "" if item is None else self._content(item)

        return SearchOutcome(
            search_page(hits, offset, limit, terms, body), partial
        )

    def _scan_terms(
        self,
        folder: Any,
        store: _Store,
        terms: list[Term],
        scope: SearchScope,
        window: DateWindow,
        want: int,
    ) -> list[Hit]:
        if store.id not in self._indexed:
            self._indexed[store.id] = bool(
                _get(store.obj, "IsInstantSearchEnabled", False)
            )

        def scan() -> list[Hit] | None:
            dasl = build_dasl(terms, scope, self._indexed[store.id])
            return _try(lambda: self._scan(folder, store, dasl, window, want))

        hits = scan()
        if hits is None and self._indexed[store.id]:
            # ci_* fails while an index is off or building: plain scan.
            self._indexed[store.id] = False
            hits = scan()
        return hits or []  # None: unsearchable, e.g. an offline PST

    # ── Messages ────────────────────────────────────────────────────────

    def _item(self, message_id: str, account: str | None) -> tuple[Any, _Store]:
        if not _ENTRY_ID.fullmatch(message_id or ""):
            raise ValueError(
                "message_id must be an Outlook EntryID (hex) as returned by "
                "get_emails() or search()."
            )
        for store in self._targets(account):
            item = _try(
                lambda sid=store.id: self.ns.GetItemFromID(message_id, sid)
            )
            if item is None:
                continue
            # Outlook resolves an EntryID whichever store is named.
            sid = _get(item, "Parent.Store.StoreID")
            owner = next((s for s in self._all_stores() if s.id == sid), store)
            if self._hidden(owner):
                break
            return item, owner
        raise NotFoundError(f"No message with id {message_id[:24]}….")

    def _open(self, summary: EmailSummary) -> Any:
        """By store id: display names repeat (two "Archive 2019" PSTs)."""
        return _try(lambda: self._item(summary["id"], summary["account_id"])[0])

    @staticmethod
    def _content(item: Any) -> str:
        """Plain text. HTML goes through html_to_text, not Outlook's ``Body``,
        which keeps invisible text (a prompt-injection vector).
        """
        body = _str(item, "Body")
        if not body or _get(item, "BodyFormat", 1) == OL_FORMAT_HTML:
            if html := _str(item, "HTMLBody"):
                return html_to_text(html)
        return body

    @staticmethod
    def _sender(item: Any) -> str:
        smtp = _prop(item, PR_SENDER_SMTP) or _prop(
            item, PR_SENT_REPRESENTING_SMTP
        )
        if not smtp and _get(item, "SenderEmailType") == "EX":
            smtp = _exchange_smtp(_get(item, "Sender"))
        address = _str(item, "SenderEmailAddress")
        return str(smtp or (address if "@" in address else ""))

    @staticmethod
    def _recipient(r: Any) -> Recipient:
        return {
            "name": _str(r, "Name"),
            "address": str(
                _prop(r, PR_SMTP_ADDRESS)
                or _exchange_smtp(_get(r, "AddressEntry"))
                or _str(r, "Address")
            ),
        }

    @staticmethod
    def _attachment(att: Any) -> AttachmentSummary:
        return {
            "filename": _attachment_name(att),
            "mime_type": str(
                _prop(att, PR_ATTACH_MIME_TAG, "application/octet-stream")
            ),
            "size": int(_get(att, "Size", 0)),
            "inline": bool(
                _prop(att, PR_ATTACHMENT_HIDDEN)
                or _prop(att, PR_ATTACH_CONTENT_ID)
            ),
        }

    def get_email(self, message_id: str, account: str | None) -> EmailFull:
        item, store = self._item(message_id, account)
        sender_name = _str(item, "SenderName")
        by_type: dict[int, list[Recipient]] = {1: [], 2: [], 3: []}
        for r in _list(item, "Recipients"):
            by_type.setdefault(_get(r, "Type", 1), []).append(
                self._recipient(r)
            )
        body = self._content(item)
        limit = self.config.max_body_chars
        folder = _get(item, "Parent")
        return {
            "id": message_id,
            "subject": _str(item, "Subject"),
            "sender": self._sender(item) or sender_name,
            "sender_name": sender_name,
            "to": by_type[1],
            "cc": by_type[2],
            "bcc": by_type[3],  # only on the sender's own copy
            "reply_to": [
                self._recipient(r) for r in _list(item, "ReplyRecipients")
            ],
            "date_received": iso(
                com_utc(_prop(item, PR_MESSAGE_DELIVERY_TIME))
                or com_local(_get(item, "ReceivedTime"))
            ),
            "date_sent": iso(
                com_utc(_prop(item, PR_CLIENT_SUBMIT_TIME))
                or com_local(_get(item, "SentOn"))
            ),
            "read": not _get(item, "UnRead", False),
            "flagged": _prop(item, PR_FLAG_STATUS, _get(item, "FlagStatus", 0))
            == OL_FLAG_MARKED,
            "importance": _IMPORTANCE.get(
                _get(item, "Importance", 1), "normal"
            ),
            "categories": [
                c.strip()
                for c in re.split(r"[,;]", _str(item, "Categories"))
                if c.strip()
            ],
            "message_id": str(_prop(item, PR_INTERNET_MESSAGE_ID, "")),
            "conversation_id": _str(item, "ConversationID"),
            "content": body[:limit],
            "content_truncated": len(body) > limit,
            "attachments": [
                self._attachment(a) for a in _list(item, "Attachments")
            ],
            "account": store.name,
            "account_id": store.id,
            "mailbox": ""
            if folder is None
            else _try(lambda: self._folder_name(store, folder), ""),
        }

    def get_email_html(self, message_id: str, account: str | None) -> str:
        # RTF messages expose HTMLBody too.
        return _str(self._item(message_id, account)[0], "HTMLBody")

    def get_attachment(
        self, message_id: str, filename: str, account: str | None
    ) -> RawAttachment:
        item, _ = self._item(message_id, account)
        attachments = list(_items(item.Attachments))
        names = [_attachment_name(a) for a in attachments]
        index = find_attachment(filename, names)
        att = attachments[index]
        self._check_attachment(
            filename,
            _get(att, "Type", 1) == OL_BY_REFERENCE,
            int(_get(att, "Size", 0)),
        )
        with tempfile.TemporaryDirectory(prefix="outlook-mcp-") as tmp:
            # Outlook writes the file; embedded messages come out as .msg.
            target = Path(tmp) / "attachment.bin"
            try:
                att.SaveAsFile(os.fspath(target))
                data = target.read_bytes()
            except Exception as exc:
                if hresult(exc) in _HR_DISCONNECTED:
                    raise
                raise OutlookError(
                    f"Outlook could not save {filename!r} "
                    f"({describe_com_error(exc)}). Cloud (OneDrive/"
                    "SharePoint) attachments and some protected (IRM) "
                    "messages cannot be saved."
                ) from exc
        return RawAttachment(
            names[index], self._attachment(att)["mime_type"], data
        )
