"""Response shapes shared by both backends. Class docstrings and fields are
the tools' output schemas.
"""

from __future__ import annotations

import sys
from typing import Literal

# pydantic rejects typing.TypedDict on Python < 3.12.
if sys.version_info >= (3, 12):
    from typing import NotRequired, TypedDict
else:
    from typing import NotRequired

    from typing_extensions import TypedDict

EmailFilter = Literal["all", "unread", "flagged", "today", "last_7_days"]
SearchScope = Literal["all", "subject", "sender", "body", "attachments"]


class Account(TypedDict):
    """A mailbox Outlook can open: primary, shared, delegate, archive, PST."""

    name: str
    id: str
    email: str
    type: str


class Mailbox(TypedDict):
    """A mail folder, named by its path from the account root."""

    name: str
    unread_count: int
    total_count: int


class Recipient(TypedDict):
    name: str
    address: str


class EmailSummary(TypedDict):
    id: str
    subject: str
    sender: str
    sender_name: str
    date_received: str | None
    read: bool
    flagged: bool
    has_attachments: bool
    account: str
    # COM StoreID / Graph address: disambiguates equal display names.
    account_id: str
    mailbox: str


class SearchResult(EmailSummary):
    content_snippet: NotRequired[str]


class AttachmentSummary(TypedDict):
    filename: str
    mime_type: str
    size: int
    inline: bool


class EmailFull(TypedDict):
    id: str
    subject: str
    sender: str
    sender_name: str
    to: list[Recipient]
    cc: list[Recipient]
    bcc: list[Recipient]
    reply_to: list[Recipient]
    date_received: str | None
    date_sent: str | None
    read: bool
    flagged: bool
    importance: str
    categories: list[str]
    message_id: str
    conversation_id: str
    content: str
    content_truncated: bool
    attachments: list[AttachmentSummary]
    account: str
    account_id: str
    mailbox: str


class Link(TypedDict):
    url: str
    text: str
    wrapped_url: NotRequired[str]


class AttachmentContent(TypedDict):
    filename: str
    mime_type: str
    size: int
    file_path: str
