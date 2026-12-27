"""Agent ↔ backend payloads (protocol v1). Times are UTC epoch seconds."""

from __future__ import annotations

import hashlib
import json
from typing import Any

MAX_CONTENT_CHARS = 200_000  # Postgres caps tsvector input at 1 MB
MESSAGE_BATCH = 200
LIVE_BATCH = 2_000

MESSAGE_KEY = ("account", "mailbox", "message_id")
MESSAGE_FIELDS = (
    *MESSAGE_KEY,
    "subject",
    "sender",
    "sender_name",
    "sender_address",
    "recipients",
    "content",
    "date_received",
    "date_epoch",
    "message_id_header",
    "in_reply_to",
    "thread_key",
    "is_bulk",
    "attachment_count",
    "attachments",
    "fingerprint",
)
LIVE_FIELDS = (
    "rowid",
    "account",
    "mailbox",
    "mailbox_paths",
    "subject",
    "sender",
    "sender_name",
    "date_epoch",
    "read",
    "flagged",
    "conversation_id",
)


def message_payload(row: dict, attachments: list[dict]) -> dict[str, Any]:
    """MESSAGE_FIELDS from an index row; NULL text → ''."""
    return {
        **{
            f: row.get(f) or ""
            for f in MESSAGE_FIELDS
            if f not in ("attachments", "fingerprint")
        },
        "content": (row.get("content") or "")[:MAX_CONTENT_CHARS],
        "date_epoch": row.get("date_epoch"),
        "is_bulk": bool(row.get("is_bulk")),
        "attachment_count": int(row.get("attachment_count") or 0),
        "attachments": attachments,
        "fingerprint": f"{row.get('file_size')}:{row.get('file_mtime')}",
    }


def live_hash(item: dict) -> str:
    blob = json.dumps([item.get(k) for k in LIVE_FIELDS], default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:32]
