"""Views of the store and the index that only tests need."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from apple_mail_mcp.index import disk
from apple_mail_mcp.index.schema import EMAIL_COLUMNS, _upsert_sql

# The nine columns fixtures care about.
INSERT_EMAIL_SQL = _upsert_sql(EMAIL_COLUMNS[:9])


def disk_inventory(mail_dir, exclude_account_uuids=None) -> dict:
    """{(account, mailbox, id): path}, as sync sees the disk."""
    return {
        entry[:3]: entry[3]
        for entry in disk.iter_disk_inventory(mail_dir, exclude_account_uuids)
    }


def scan_paths(
    mail_dir, exclude_mailboxes=None, exclude_account_uuids=None
) -> list[Path]:
    """Every .emlx path a build would parse."""
    with patch(
        "apple_mail_mcp.config.get_index_exclude_mailboxes",
        return_value=set(exclude_mailboxes or ()),
    ):
        return [
            Path(e[3])
            for e in disk.iter_disk_inventory(mail_dir, exclude_account_uuids)
        ]


def account_mailbox(emlx_path: Path, mail_dir: Path) -> tuple[str, str]:
    account, *below = emlx_path.relative_to(mail_dir).parts
    return account, disk.mailbox_from_parts(below)


def db_inventory(conn) -> dict:
    return {
        tuple(row)[:3]: row[3] or ""
        for row in conn.execute(
            "SELECT account, mailbox, message_id, emlx_path FROM emails"
        )
    }
