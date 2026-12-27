"""A small in-memory stand-in for the Outlook COM object model.

It implements only what the COM backend touches, with the same
property and method names, so the backend runs unchanged against it.
Restrictions are evaluated for the DASL shapes the backend generates.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from outlook_mcp.backends import com as C


class FakeComError(Exception):
    def __init__(self, hresult: int, text: str = "COM error") -> None:
        super().__init__(hresult, text, (0, "Outlook", text, None, 0, hresult))
        self.hresult = hresult


class Coll:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    @property
    def Count(self) -> int:
        return len(self._items)

    def Item(self, i: int) -> Any:
        return self._items[i - 1]


class Accessor:
    def __init__(self, props: dict[str, Any]) -> None:
        self.props = props

    def GetProperty(self, schema: str) -> Any:
        if schema not in self.props:
            raise FakeComError(-2147221233, "property not found")
        return self.props[schema]


@dataclass
class FakeAttachment:
    FileName: str
    data: bytes = b"data"
    Type: int = 1
    mime: str = "application/pdf"
    hidden: bool = False
    size: int | None = None

    @property
    def Size(self) -> int:
        return self.size if self.size is not None else len(self.data)

    @property
    def PropertyAccessor(self) -> Accessor:
        return Accessor(
            {
                C.PR_ATTACH_MIME_TAG: self.mime,
                C.PR_ATTACHMENT_HIDDEN: self.hidden,
            }
        )

    def SaveAsFile(self, path: str) -> None:
        with open(path, "wb") as fh:
            fh.write(self.data)


@dataclass
class FakeRecipient:
    Name: str
    Address: str
    Type: int = 1
    smtp: str | None = None

    @property
    def PropertyAccessor(self) -> Accessor:
        return Accessor({C.PR_SMTP_ADDRESS: self.smtp} if self.smtp else {})


@dataclass
class FakeItem:
    EntryID: str
    Subject: str = ""
    SenderName: str = ""
    SenderEmailAddress: str = ""
    SenderEmailType: str = "SMTP"
    smtp: str | None = None
    Body: str = ""
    HTMLBody: str = ""
    BodyFormat: int = 1
    received: datetime = field(
        default_factory=lambda: datetime(2026, 1, 1, tzinfo=UTC)
    )
    UnRead: bool = False
    flag: int = 0
    Importance: int = 1
    Categories: str = ""
    ConversationID: str = "conv"
    recipients: list[FakeRecipient] = field(default_factory=list)
    attachments: list[FakeAttachment] = field(default_factory=list)
    message_id: str = "<m@x>"
    Parent: Any = None

    @property
    def Recipients(self) -> Coll:
        return Coll(self.recipients)

    @property
    def ReplyRecipients(self) -> Coll:
        return Coll([])

    @property
    def Attachments(self) -> Coll:
        return Coll(self.attachments)

    @property
    def PropertyAccessor(self) -> Accessor:
        props = {
            C.PR_MESSAGE_DELIVERY_TIME: self.received,
            C.PR_FLAG_STATUS: self.flag,
            C.PR_INTERNET_MESSAGE_ID: self.message_id,
        }
        if self.smtp:
            props[C.PR_SENDER_SMTP] = self.smtp
        return Accessor(props)

    def field_value(self, name: str) -> Any:
        return {
            C.DASL_SUBJECT: self.Subject,
            C.DASL_FROM_NAME: self.SenderName,
            C.DASL_FROM_EMAIL: self.SenderEmailAddress,
            C.PR_SENDER_SMTP: self.smtp or "",
            C.DASL_BODY: self.Body,
            C.DASL_READ: 0 if self.UnRead else 1,
            C.PR_FLAG_STATUS: self.flag,
            C.PR_HASATTACH: 1 if self.attachments else 0,
        }[name]

    def column(self, name: str) -> Any:
        """A Table column value, as Outlook would return it."""
        return {
            "EntryID": self.EntryID,
            "Subject": self.Subject,
            "SenderName": self.SenderName,
            "SenderEmailAddress": self.SenderEmailAddress,
            C.PR_SENDER_SMTP: self.smtp or "",
            # pywin32 labels every date UTC; namespace columns really are.
            C.DASL_DATE_RECEIVED: self.received,
            C.PR_MESSAGE_FLAGS: 0 if self.UnRead else C.MSGFLAG_READ,
            C.PR_FLAG_STATUS: self.flag,
            C.PR_HASATTACH: bool(self.attachments),
        }[name]


_CLAUSE = re.compile(
    r"\"(?P<f>[^\"]+)\" (?P<op>ci_phrasematch|ci_startswith|like|=) "
    r"(?:'(?P<s>(?:[^']|'')*)'|(?P<n>\d+))"
)


def matches(item: FakeItem, restriction: str) -> bool:
    if not restriction:
        return True
    body = restriction.removeprefix("@SQL=")
    groups = re.findall(r"\(([^()]*)\)", body) or [body]
    for group in groups:
        ok = False
        for m in _CLAUSE.finditer(group):
            value = item.field_value(m["f"])
            op = m["op"]
            if op == "=":
                ok = ok or int(value) == int(m["n"])
                continue
            needle = m["s"].replace("''", "'").strip("%").casefold()
            hay = str(value).casefold()
            if op == "ci_startswith":
                ok = ok or any(w.startswith(needle) for w in hay.split())
            else:
                ok = ok or needle in hay
        if not ok:
            return False
    return True


class FakeRow:
    def __init__(self, values: tuple) -> None:
        self._values = values

    def GetValues(self) -> tuple:
        return self._values


# From Microsoft's "Unsupported properties in a Table object" list.
BLOCKED_COLUMNS = {
    "autoresolvedwinner",
    "bodyformat",
    "class",
    "contactnames",
    "companies",
    "dlname",
    "downloadstate",
    "flagicon",
    "htmlbody",
    "internetcodepage",
    "isconflict",
    "ismarkedastask",
    "meetingworkspaceurl",
    "membercount",
    "permission",
    "permissionservice",
    "recurrencestate",
    "responsestate",
    "saved",
    "sent",
    "submitted",
    "tasksubject",
    "unread",
    "votingoptions",
}
KNOWN_COLUMNS = {
    "EntryID",
    "Subject",
    "SenderName",
    "SenderEmailAddress",
    C.PR_SENDER_SMTP,
    C.DASL_DATE_RECEIVED,
    C.PR_MESSAGE_FLAGS,
    C.PR_FLAG_STATUS,
    C.PR_HASATTACH,
}


class FakeTable:
    def __init__(self, items: list[FakeItem]) -> None:
        self._items = items
        self._pos = 0
        self.Columns = self
        self.columns: list[str] = []

    def RemoveAll(self) -> None:
        self.columns.clear()

    def Add(self, name: str) -> None:
        # Outlook refuses computed properties (IDS_ERR_BLOCKED_PROPERTY);
        # the fake also refuses any column it cannot produce, so a
        # misnamed column fails here instead of passing silently.
        if name.casefold() in BLOCKED_COLUMNS or name not in KNOWN_COLUMNS:
            raise FakeComError(-2147352567, f"cannot add column {name}")
        self.columns.append(name)

    def Sort(self, column: str, descending: bool) -> None:
        assert column == "[ReceivedTime]"
        self._items.sort(key=lambda i: i.received, reverse=descending)

    @property
    def EndOfTable(self) -> bool:
        return self._pos >= len(self._items)

    def GetNextRow(self) -> FakeRow:
        item = self._items[self._pos]
        self._pos += 1
        return FakeRow(tuple(item.column(c) for c in self.columns))


class FakeFolder:
    def __init__(
        self,
        name: str,
        items: list[FakeItem] | None = None,
        children: list[FakeFolder] | None = None,
        item_type: int = 0,
    ) -> None:
        self.Name = name
        self.items = items or []
        self.children = children or []
        self.DefaultItemType = item_type
        self.FolderPath = ""
        self.Store: Any = None
        self.restrictions: list[str] = []
        self.fail_ci = False
        for item in self.items:
            item.Parent = self

    @property
    def Folders(self) -> Coll:
        return Coll(self.children)

    @property
    def Items(self) -> Coll:
        return Coll(self.items)

    @property
    def UnReadItemCount(self) -> int:
        return sum(1 for i in self.items if i.UnRead)

    def GetTable(self, restriction: str, kind: int) -> FakeTable:
        self.restrictions.append(restriction)
        if self.fail_ci and "ci_" in restriction:
            raise FakeComError(-2147352567, "ci not supported")
        return FakeTable([i for i in self.items if matches(i, restriction)])

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()


class FakeAddressEntry:
    def __init__(self, name: str, smtp: str) -> None:
        self.Name = name
        self._smtp = smtp

    def GetExchangeUser(self) -> Any:
        return type("ExchangeUser", (), {"PrimarySmtpAddress": self._smtp})()


class StoreAccessor:
    def __init__(self, store: FakeStore) -> None:
        self.store = store

    def GetProperty(self, schema: str) -> Any:
        if self.store.owner and schema == C.PR_MAILBOX_OWNER_ENTRYID:
            return b"owner-binary"
        if self.store.owner and schema == C.PR_MAILBOX_OWNER_NAME:
            return self.store.owner[0]
        raise FakeComError(-2147221233, "property not found")

    def BinaryToString(self, value: bytes) -> str:
        assert self.store.owner
        return f"OWNER-{self.store.owner[1]}"


class FakeStore:
    def __init__(
        self,
        name: str,
        root_children: list[FakeFolder],
        store_type: int = 0,
        indexed: bool = True,
        file_path: str = "",
        defaults: dict[int, str] | None = None,
        owner: tuple[str, str] | None = None,
    ) -> None:
        self.DisplayName = name
        self.owner = owner  # (name, smtp) of the mailbox owner
        self.StoreID = f"STORE-{name}"
        self.ExchangeStoreType = store_type
        self.IsInstantSearchEnabled = indexed
        self.FilePath = file_path
        self.root = FakeFolder(name, children=root_children)
        self._defaults = defaults or {
            6: "Inbox",
            5: "Sent Items",
            3: "Deleted Items",
        }
        self._assign(self.root, f"\\\\{name}")

    def _assign(self, folder: FakeFolder, path: str) -> None:
        folder.FolderPath = path
        folder.Store = self
        for child in folder.children:
            self._assign(child, f"{path}\\{child.Name}")

    @property
    def PropertyAccessor(self) -> StoreAccessor:
        return StoreAccessor(self)

    def GetRootFolder(self) -> FakeFolder:
        return self.root

    def GetDefaultFolder(self, kind: int) -> FakeFolder:
        name = self._defaults.get(kind)
        for child in self.root.children:
            if child.Name == name:
                return child
        raise FakeComError(-2147221233, "no default folder")


@dataclass
class FakeAccount:
    SmtpAddress: str
    AccountType: int
    DeliveryStore: FakeStore


class FakeNamespace:
    def __init__(
        self, stores: list[FakeStore], accounts: list[FakeAccount]
    ) -> None:
        self.stores = stores
        self.accounts = accounts
        self.DefaultStore = stores[0]
        self.lookups = 0

    @property
    def Stores(self) -> Coll:
        return Coll(self.stores)

    @property
    def Accounts(self) -> Coll:
        return Coll(self.accounts)

    def Logon(self, *args: Any) -> None:
        pass

    def GetAddressEntryFromID(self, entry_id: str) -> Any:
        for store in self.stores:
            if store.owner and entry_id == f"OWNER-{store.owner[1]}":
                return FakeAddressEntry(*store.owner)
        raise FakeComError(-2147221233, "unknown address entry")

    def GetItemFromID(self, entry_id: str, store_id: str | None = None) -> Any:
        self.lookups += 1
        for store in self.stores:
            if store_id and store.StoreID != store_id:
                continue
            for folder in store.root.walk():
                for item in folder.items:
                    if item.EntryID == entry_id:
                        return item
        raise FakeComError(-2147221233, "not found")


class FakeApp:
    def __init__(self, ns: FakeNamespace) -> None:
        self.ns = ns

    def GetNamespace(self, name: str) -> FakeNamespace:
        assert name == "MAPI"
        return self.ns
