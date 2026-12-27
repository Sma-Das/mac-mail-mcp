"""Microsoft 365 / Exchange Online via Microsoft Graph: the signed-in user's
mailbox plus ``graph.shared_mailboxes``.

* Folder names never enter OData filters: the tree is matched in Python.
* Unknown folder / failed search = error, never a silent fallback.
* ``@odata.nextLink`` is followed only on the configured host (token leak).
* Ids are immutable: they survive folder moves.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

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
from .graph_auth import GraphAuth

SUMMARY_FIELDS = (
    "id,subject,from,sender,receivedDateTime,isRead,flag,hasAttachments,"
    "parentFolderId,bodyPreview"
)
DETAIL_FIELDS = (
    SUMMARY_FIELDS + ",sentDateTime,toRecipients,ccRecipients,replyTo,"
    "importance,categories,internetMessageId,conversationId,body,"
    "bccRecipients"
)
FOLDER_FIELDS = (
    "id,displayName,parentFolderId,childFolderCount,unreadItemCount,"
    "totalItemCount"
)
PROFILE_FIELDS = "displayName,mail,userPrincipalName"

_MAX_RETRIES = 3
_MAX_RETRY_WAIT = 30.0
_FOLDER_TTL = 300.0
# $search caps at 1,000 results, sent-time ordered. Read them all, re-sort by
# received time: late deliveries must not fall off the requested page.
_SEARCH_PAGE = 250
_SEARCH_MAX_PAGES = 4
_LIST_MAX_PAGES = 20
# Leading "-"/"+" is KQL exclusion/inclusion syntax.
_PLAIN_TOKEN = re.compile(r"[\w.@][\w.@+-]*")
_KQL_OPERATORS = {"AND", "OR", "NOT", "NEAR", "ONEAR"}
_KQL_PROPERTY = {
    "all": "",
    "subject": "subject:",
    "sender": "from:",
    "body": "body:",
    "attachments": "attachment:",
}
# base64url-ish. "/" or a dot segment could change the request path.
_MESSAGE_ID = re.compile(r"(?!\.+$)[A-Za-z0-9_=+\-.]{1,1024}")


def needs_profile_scope(config: Config) -> bool:
    """Exclusions must match shared mailboxes by display name too."""
    return bool(config.exclude_accounts and config.graph.shared_mailboxes)


def build_kql(terms: list[Term], scope: SearchScope) -> str:
    """AND of plain tokens / quoted phrases: input can't inject KQL or leave
    the ``$search="..."`` wrapper.
    """
    parts = []
    for term in terms:
        text = re.sub(r'["\\]', " ", term.text).strip()
        if not text:
            continue
        plain = _PLAIN_TOKEN.fullmatch(text) and text not in _KQL_OPERATORS
        token = text + "*" * term.prefix
        parts.append(
            _KQL_PROPERTY[scope] + (token if plain else f'\\"{token}\\"')
        )
    return " AND ".join(parts)


def _parse_dt(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(value or "")
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _recipient(entry: dict | None) -> Recipient:
    addr = (entry or {}).get("emailAddress") or {}
    return {
        "name": addr.get("name") or "",
        "address": addr.get("address") or "",
    }


def _message_url(root: str, message_id: str) -> str:
    return f"{root}/messages/{quote(message_id, safe='')}"


@dataclass
class _Mailbox:
    email: str  # doubles as name and id
    root: str  # URL prefix
    type: str


@dataclass
class _Folder:
    id: str
    name: str
    path: str
    total: int
    unread: int


class GraphBackend(Backend):
    name = "graph"

    def __init__(
        self,
        config: Config,
        auth: GraphAuth | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Any = time.sleep,
    ) -> None:
        super().__init__(config)
        self.graph = config.graph
        self.auth = auth or GraphAuth(
            config.graph, read_profiles=needs_profile_scope(config)
        )
        self._host = urlsplit(self.graph.endpoint).netloc
        self._http = httpx.Client(
            timeout=httpx.Timeout(30.0, connect=10.0), transport=transport
        )
        self._sleep = sleep
        self._identity: str | None = None  # whom the caches belong to
        self._clear_caches()

    def _clear_caches(self) -> None:
        self._me: dict | None = None
        self._shared_names: dict[str, tuple[str | None, ...]] = {}
        self._folders: dict[str, tuple[float, list[_Folder]]] = {}
        self._well_known: dict[tuple[str, str], str] = {}

    def close(self) -> None:
        self._http.close()

    # ── HTTP ────────────────────────────────────────────────────────────

    def _request(
        self,
        path_or_url: str,
        params: dict[str, Any] | None = None,
        *,
        text_body: bool = True,
        raw: bool = False,
    ) -> Any:
        url = path_or_url
        if not url.startswith("https://"):
            url = f"{self.graph.endpoint}/{url}"
        elif urlsplit(url).netloc != self._host:
            raise OutlookError("Graph returned a link to another host.")
        prefer = 'IdType="ImmutableId"'
        if text_body:
            prefer += ', outlook.body-content-type="text"'
        refreshed = False
        for attempt in range(_MAX_RETRIES + 1):
            token = self.auth.token(refreshed)
            if self._account_changed():
                raise OutlookError(
                    "The signed-in Microsoft 365 account changed during this "
                    "request; retry."
                )
            headers = {"Authorization": f"Bearer {token}", "Prefer": prefer}
            try:
                resp = self._http.get(url, params=params, headers=headers)
            except httpx.TransportError as exc:
                if attempt < _MAX_RETRIES:
                    self._sleep(2**attempt)
                    continue
                raise OutlookError(
                    f"Could not reach Microsoft Graph: {exc}"
                ) from exc
            if resp.status_code == 401 and not refreshed:
                refreshed = True
                continue
            if resp.status_code in (429, 503, 504) and attempt < _MAX_RETRIES:
                try:
                    wait = float(resp.headers.get("Retry-After", 2**attempt))
                except ValueError:
                    wait = 2.0**attempt
                if wait > _MAX_RETRY_WAIT:
                    # Retrying early only extends the throttle.
                    raise OutlookError(
                        f"Microsoft Graph is throttling this mailbox; retry "
                        f"in {wait:.0f} seconds."
                    )
                self._sleep(max(wait, 0.5))
                continue
            if resp.status_code < 400:
                return resp.content if raw else resp.json()
            self._raise_for(resp)
        raise OutlookError("Microsoft Graph kept throttling; try again later.")

    @staticmethod
    def _raise_for(resp: httpx.Response) -> None:
        try:
            err = resp.json().get("error", {})
        except ValueError:
            err = {}
        code = err.get("code", str(resp.status_code))
        message = err.get("message", resp.reason_phrase)
        if resp.status_code == 404 or code in (
            "ErrorItemNotFound",
            "ResourceNotFound",
        ):
            raise NotFoundError(f"Not found ({code}).")
        if resp.status_code == 401:
            raise OutlookError(
                "Microsoft Graph rejected the token. Run `outlook-mcp auth "
                "login` again."
            )
        if resp.status_code == 403:
            raise OutlookError(
                f"Access denied ({code}: {message}). Your tenant may need an "
                "administrator to consent to Mail.Read (and Mail.Read.Shared "
                "for shared mailboxes), or you lack access to that mailbox."
            )
        raise OutlookError(f"Microsoft Graph error {code}: {message}")

    def _pages(
        self,
        path: str,
        params: dict[str, Any],
        max_pages: int = _LIST_MAX_PAGES,
        cut: list[str] | None = None,
    ) -> Iterator[dict]:
        """Items of every page; ``cut`` collects paths with pages left over."""
        data = self._request(path, params)
        for _ in range(max_pages - 1):
            yield from data.get("value", [])
            link = data.get("@odata.nextLink")
            if not link:
                return
            data = self._request(link)
        yield from data.get("value", [])
        if data.get("@odata.nextLink") and cut is not None:
            cut.append(path)

    # ── Accounts ────────────────────────────────────────────────────────

    def _account_changed(self) -> bool:
        """`auth login` in another process can switch the user under a running
        server: the old one's caches must not decide what the new one sees.
        """
        key = self.auth.account_key()
        if key == self._identity:
            return False
        first = self._identity is None
        self._identity = key
        self._clear_caches()
        return not first

    def _shared_identity(self, address: str) -> tuple[str | None, ...] | None:
        """Names to match exclusions against (needs User.ReadBasic.All). None:
        lookup failed, treat as hidden; not cached, so consent fixes it live.
        """
        if not self.config.exclude_accounts:
            return (address,)
        if address not in self._shared_names:
            try:
                data = self._request(
                    f"users/{quote(address, safe='@')}",
                    {"$select": PROFILE_FIELDS},
                )
            except OutlookError:
                return None
            self._shared_names[address] = (
                address,
                *(data.get(f) for f in PROFILE_FIELDS.split(",")),
            )
        return self._shared_names[address]

    def _accounts(self) -> list[_Mailbox]:
        self._account_changed()
        me = self._me = self._me or self._request(
            "me", {"$select": PROFILE_FIELDS}
        )
        out = []
        if not self.config.is_hidden(
            *(me.get(f) for f in PROFILE_FIELDS.split(","))
        ):
            email = me.get("mail") or me.get("userPrincipalName") or ""
            out.append(_Mailbox(email, "me", "graph-primary"))
        for shared in self.graph.shared_mailboxes:
            names = self._shared_identity(shared)
            if names is not None and not self.config.is_hidden(*names):
                root = f"users/{quote(shared, safe='@')}"
                out.append(_Mailbox(shared, root, "graph-shared"))
        return out

    def _account(self, account: str | None) -> _Mailbox:
        accounts = self._accounts()
        return (
            self._pick_account(account, accounts, lambda a: (a.email, a.root))
            or accounts[0]
        )

    def _targets(self, account: str | None) -> list[_Mailbox]:
        return [self._account(account)] if account else self._accounts()

    def list_accounts(self) -> list[Account]:
        return [
            {"name": a.email, "id": a.email, "email": a.email, "type": a.type}
            for a in self._accounts()
        ]

    # ── Folders ─────────────────────────────────────────────────────────

    def _tree(self, root: str) -> list[_Folder]:
        """Breadth first, up to ``search_max_folders``."""
        cached = self._folders.get(root)
        if cached and time.monotonic() - cached[0] < _FOLDER_TTL:
            return cached[1]
        limit = self.config.search_max_folders
        out: list[_Folder] = []
        queue = [(f"{root}/mailFolders", "")]
        while queue and len(out) < limit:
            url, parent = queue.pop(0)
            for raw in self._pages(
                url, {"$top": 100, "$select": FOLDER_FIELDS}
            ):
                name = raw.get("displayName") or ""
                folder = _Folder(
                    raw["id"],
                    name,
                    f"{parent}/{name}" if parent else name,
                    int(raw.get("totalItemCount") or 0),
                    int(raw.get("unreadItemCount") or 0),
                )
                out.append(folder)
                if len(out) >= limit:
                    break
                if raw.get("childFolderCount"):
                    child = f"{self._folder_url(root, folder)}/childFolders"
                    queue.append((child, folder.path))
        self._folders[root] = (time.monotonic(), out)
        return out

    @staticmethod
    def _folder_url(root: str, folder: _Folder) -> str:
        return f"{root}/mailFolders/{quote(folder.id, safe='')}"

    def _well_known_id(self, root: str, name: str) -> str | None:
        key = (root, name)
        if key not in self._well_known:
            try:
                data = self._request(
                    f"{root}/mailFolders/{name}", {"$select": "id"}
                )
            except NotFoundError:
                return None
            self._well_known[key] = data["id"]
        return self._well_known[key]

    def _folder(self, root: str, mailbox: str | None) -> _Folder:
        name = (mailbox or self.config.default_mailbox).strip()
        parts = [p for p in re.split(r"[/\\]", name) if p]
        if not parts:
            raise ValueError("mailbox must not be empty")
        tree = self._tree(root)
        if well_known := WELL_KNOWN_FOLDERS.get(parts[0].casefold()):
            wk_id = self._well_known_id(root, well_known)
            parts[0] = next((f.path for f in tree if f.id == wk_id), parts[0])
        target = "/".join(parts).casefold()
        for f in tree:
            if f.path.casefold() == target:
                return f
        return only_folder(
            name,
            # A bare name may be any one nested folder.
            [f for f in tree if f.name.casefold() == target]
            if len(parts) == 1
            else [],
            lambda f: f.path,
        )

    def list_mailboxes(self, account: str | None) -> list[Mailbox]:
        return [
            {"name": f.path, "unread_count": f.unread, "total_count": f.total}
            for f in self._tree(self._account(account).root)
        ]

    # ── Messages ────────────────────────────────────────────────────────

    def _summary(
        self, raw: dict, box: _Mailbox, mailbox: str | None = None
    ) -> Hit:
        sender = _recipient(raw.get("from") or raw.get("sender"))
        when = _parse_dt(raw.get("receivedDateTime"))
        if mailbox is None:
            folder_id = raw.get("parentFolderId")
            mailbox = next(
                (f.path for f in self._tree(box.root) if f.id == folder_id), ""
            )
        return {
            "id": raw["id"],
            "subject": raw.get("subject") or "",
            "sender": sender["address"] or sender["name"],
            "sender_name": sender["name"],
            "date_received": iso(when),
            "read": bool(raw.get("isRead")),
            "flagged": (raw.get("flag") or {}).get("flagStatus") == "flagged",
            "has_attachments": bool(raw.get("hasAttachments")),
            "account": box.email,
            "account_id": box.email,
            "mailbox": mailbox,
        }, when

    def get_emails(
        self,
        account: str | None,
        mailbox: str | None,
        filter: EmailFilter,
        limit: int,
        offset: int,
    ) -> list[EmailSummary]:
        box = self._account(account)
        folder = self._folder(box.root, mailbox)
        after = filter_window(filter).after or datetime(1900, 1, 1, tzinfo=UTC)
        # The $orderby property must lead $filter, or Graph rejects the query
        # as "too complex".
        where = f"receivedDateTime ge {after:%Y-%m-%dT%H:%M:%SZ}" + {
            "unread": " and isRead eq false",
            "flagged": " and flag/flagStatus eq 'flagged'",
        }.get(filter, "")
        # A short page can still carry a nextLink: follow it, not our $skip.
        rows = self._pages(
            f"{self._folder_url(box.root, folder)}/messages",
            {
                "$select": SUMMARY_FIELDS,
                "$top": limit,
                "$skip": offset,
                "$orderby": "receivedDateTime desc",
                "$filter": where,
            },
        )
        out: list[EmailSummary] = []
        for raw in rows:
            out.append(self._summary(raw, box, folder.path)[0])
            if len(out) >= limit:
                break  # before the generator fetches another page
        return out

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
        kql = build_kql(terms, scope)
        if not kql:
            raise ValueError("query has no search terms")
        # KQL dates (MM/DD/YYYY) are whole days in the server's zone: widen by
        # one, filter exactly below.
        day = timedelta(days=1)
        if window.after:
            kql += f" AND received>={window.after - day:%m/%d/%Y}"
        if window.before:
            kql += f" AND received<={window.before + day:%m/%d/%Y}"

        hits: list[Hit] = []
        previews: dict[str, str] = {}
        cut: list[str] = []
        for box in self._targets(account):
            url = box.root
            if mailbox:
                try:
                    folder = self._folder(box.root, mailbox)
                except NotFoundError:
                    if account:
                        raise
                    continue
                url = self._folder_url(box.root, folder)
            for raw in self._pages(
                f"{url}/messages",
                {
                    "$search": f'"{kql}"',
                    "$select": SUMMARY_FIELDS,
                    "$top": _SEARCH_PAGE,
                },
                _SEARCH_MAX_PAGES,
                cut,
            ):
                summary, when = self._summary(raw, box)
                if window.contains(when) and (
                    mailbox
                    or not summary_matches_mailbox(
                        summary["mailbox"], exclude_mailboxes
                    )
                ):
                    hits.append((summary, when))
                    previews[summary["id"]] = raw.get("bodyPreview") or ""
        partial = (
            "Graph search returns at most "
            f"{_SEARCH_MAX_PAGES * _SEARCH_PAGE} matches and this query has "
            "more, so the newest may be missing; narrow the query, mailbox "
            "or dates."
        )
        page = search_page(
            hits, offset, limit, terms, lambda s: previews[s["id"]]
        )
        return SearchOutcome(page, partial if cut else None)

    def _find(
        self,
        message_id: str,
        account: str | None,
        fields: str,
        text_body: bool = False,
    ) -> tuple[dict, _Mailbox]:
        if not _MESSAGE_ID.fullmatch(message_id or ""):
            raise ValueError("message_id must be an id from get_emails/search")
        for box in self._targets(account):
            try:
                raw = self._request(
                    _message_url(box.root, message_id),
                    {"$select": fields},
                    text_body=text_body,
                )
            except NotFoundError:
                continue
            return raw, box
        raise NotFoundError(f"No message with id {message_id[:24]}….")

    def get_email(self, message_id: str, account: str | None) -> EmailFull:
        raw, box = self._find(message_id, account, DETAIL_FIELDS)
        summary, _ = self._summary(raw, box)
        # HTML, converted here: hidden text is dropped as in the COM backend.
        body = (raw.get("body") or {}).get("content") or ""
        if (raw.get("body") or {}).get("contentType") == "html":
            body = html_to_text(body)
        limit = self.config.max_body_chars
        attachments: list[AttachmentSummary] = [
            {
                "filename": a.get("name") or "",
                "mime_type": a.get("contentType") or "application/octet-stream",
                "size": int(a.get("size") or 0),
                "inline": bool(a.get("isInline")),
            }
            for a in self._attachment_list(box.root, message_id)
        ]

        def people(field: str) -> list[Recipient]:
            return [_recipient(r) for r in raw.get(field) or []]

        return {
            "id": summary["id"],
            "subject": summary["subject"],
            "sender": summary["sender"],
            "sender_name": summary["sender_name"],
            "to": people("toRecipients"),
            "cc": people("ccRecipients"),
            "bcc": people("bccRecipients"),
            "reply_to": people("replyTo"),
            "date_received": summary["date_received"],
            "date_sent": iso(_parse_dt(raw.get("sentDateTime"))),
            "read": summary["read"],
            "flagged": summary["flagged"],
            "importance": raw.get("importance") or "normal",
            "categories": list(raw.get("categories") or []),
            "message_id": raw.get("internetMessageId") or "",
            "conversation_id": raw.get("conversationId") or "",
            "content": body[:limit],
            "content_truncated": len(body) > limit,
            "attachments": attachments,
            "account": summary["account"],
            "account_id": summary["account_id"],
            "mailbox": summary["mailbox"],
        }

    def get_email_html(self, message_id: str, account: str | None) -> str:
        body = self._find(message_id, account, "body")[0].get("body") or {}
        is_html = body.get("contentType") == "html"
        return (body.get("content") or "") if is_html else ""

    def _attachment_list(self, root: str, message_id: str) -> list[dict]:
        return list(
            self._pages(
                f"{_message_url(root, message_id)}/attachments",
                {"$select": "id,name,contentType,size,isInline"},
            )
        )

    def get_attachment(
        self, message_id: str, filename: str, account: str | None
    ) -> RawAttachment:
        _, box = self._find(message_id, account, "id", text_body=True)
        listing = self._attachment_list(box.root, message_id)
        names = [a.get("name") or "" for a in listing]
        match = listing[find_attachment(filename, names)]
        self._check_attachment(
            filename,
            "referenceAttachment" in (match.get("@odata.type") or ""),
            int(match.get("size") or 0),
        )
        data = self._request(
            f"{_message_url(box.root, message_id)}/attachments/"
            f"{quote(match['id'], safe='')}/$value",
            raw=True,
        )
        return RawAttachment(
            match.get("name") or filename,
            match.get("contentType") or "application/octet-stream",
            data,
        )
