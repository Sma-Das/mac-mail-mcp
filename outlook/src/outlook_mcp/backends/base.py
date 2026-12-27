"""Backend base: errors, date windows, and the account / folder / attachment
matching shared by COM and Graph.

Backend methods block; :meth:`Backend.run` takes them off the event loop (COM
overrides it: one STA thread).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, TypeVar

from ..config import Config
from ..models import EmailFilter, EmailSummary, SearchResult
from ..text import Term, snippet

T = TypeVar("T")
Hit = tuple[EmailSummary, datetime | None]  # (row, received, for sorting)

# Lower-case alias -> Graph well-known name.
WELL_KNOWN_FOLDERS = {
    alias: name
    for name, aliases in {
        "inbox": ["inbox"],
        "sentitems": ["sent", "sent items", "sentitems"],
        "drafts": ["drafts"],
        "deleteditems": ["deleted", "deleted items", "deleteditems", "trash"],
        "junkemail": [
            "junk",
            "junk email",
            "junk e-mail",
            "junkemail",
            "spam",
        ],
        "outbox": ["outbox"],
        "archive": ["archive"],
    }.items()
    for alias in aliases
}


class OutlookError(RuntimeError):
    """A failure the user can act on; the message says how."""


class NotFoundError(OutlookError, LookupError):
    """No such account, folder, message or attachment."""


class AuthRequiredError(OutlookError):
    """No usable Graph token; ``outlook-mcp auth login`` fixes it."""


@dataclass
class SearchOutcome:
    results: list[SearchResult]
    partial_reason: str | None = None


@dataclass
class RawAttachment:
    filename: str
    mime_type: str
    data: bytes


@dataclass(frozen=True)
class DateWindow:
    """[after, before), tz-aware."""

    after: datetime | None = None
    before: datetime | None = None

    def contains(self, when: datetime | None) -> bool:
        if when is None:
            return self.after is None and self.before is None
        return (self.after is None or when >= self.after) and (
            self.before is None or when < self.before
        )


def local_midnight_utc(day: date) -> datetime:
    return datetime.combine(day, time()).astimezone(UTC)


def filter_window(kind: EmailFilter, now: datetime | None = None) -> DateWindow:
    days = {"today": 0, "last_7_days": 7}.get(kind)
    if days is None:
        return DateWindow()
    today = (now or datetime.now()).date()
    return DateWindow(after=local_midnight_utc(today - timedelta(days=days)))


def search_window(after: str | None, before: str | None) -> DateWindow:
    """From ``YYYY-MM-DD`` local days."""

    def parse(value: str | None, name: str) -> datetime | None:
        try:
            return (
                local_midnight_utc(date.fromisoformat(value)) if value else None
            )
        except ValueError as exc:
            raise ValueError(
                f"{name} must be YYYY-MM-DD, got {value!r}"
            ) from exc

    window = DateWindow(parse(after, "after"), parse(before, "before"))
    if window.after and window.before and window.after >= window.before:
        raise ValueError("after must be earlier than before")
    return window


def iso(when: datetime | None) -> str | None:
    return when.astimezone(UTC).isoformat() if when else None


def summary_matches_mailbox(name: str, excluded: set[str]) -> bool:
    """Full path or leaf is in ``excluded`` (casefolded)."""
    name = name.casefold()
    return name in excluded or name.rsplit("/", 1)[-1] in excluded


def only_folder(
    name: str, matches: Sequence[T], path: Callable[[T], str], where: str = ""
) -> T:
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise NotFoundError(
            f"No folder {name!r}{where}. Use list_mailboxes() to see folder "
            "paths."
        )
    raise ValueError(
        f"{name!r} matches several folders{where}: "
        f"{', '.join(path(f) for f in matches[:10])}. Pass the full path."
    )


def find_attachment(filename: str, names: Sequence[str]) -> int:
    """Index of ``filename``: exact, else case-insensitive."""
    if filename in names:
        return names.index(filename)
    folded = [n.casefold() for n in names]
    if filename.casefold() in folded:
        return folded.index(filename.casefold())
    listed = ", ".join(n for n in names if n) or "none"
    raise NotFoundError(f"No attachment {filename!r}. Attachments: {listed}")


def search_page(
    hits: list[Hit],
    offset: int,
    limit: int,
    terms: list[Term],
    text: Callable[[EmailSummary], str],
) -> list[SearchResult]:
    """Newest first; ``text`` supplies what to cut each row's snippet from."""
    hits.sort(
        key=lambda h: h[1] or datetime.min.replace(tzinfo=UTC), reverse=True
    )
    page: list[SearchResult] = []
    for summary, _ in hits[offset : offset + limit]:
        result: SearchResult = {**summary}  # type: ignore[typeddict-item]
        if body := text(summary):
            result["content_snippet"] = snippet(body, terms)
        page.append(result)
    return page


class Backend:
    """Subclasses add list_accounts, list_mailboxes, get_emails, get_email,
    get_email_html ("" = plain text), search and get_attachment.
    """

    name: str

    def __init__(self, config: Config) -> None:
        self.config = config

    async def run(self, fn: Callable[..., T], *args: Any) -> T:
        return await asyncio.wait_for(
            asyncio.to_thread(fn, *args), self.config.timeout_seconds
        )

    def close(self) -> None:
        """Idempotent."""

    def _pick_account(
        self,
        account: str | None,
        visible: Sequence[T],
        names: Callable[[T], Iterable[str]],
    ) -> T | None:
        """The account called ``account``, else the configured default. None =
        caller's own default: a stale default_account mustn't break every call.
        ``names`` yields the display name first.
        """
        if not visible:
            raise NotFoundError("No visible mailboxes.")
        wanted = (account or self.config.default_account or "").casefold()
        for candidate in visible:
            if wanted and wanted in (n.casefold() for n in names(candidate)):
                return candidate
        if account:
            listed = ", ".join(next(iter(names(c))) for c in visible)
            raise NotFoundError(
                f"No account named {account!r}. Available: {listed}"
            )
        return None

    def _check_attachment(self, filename: str, cloud: bool, size: int) -> None:
        if cloud:
            raise OutlookError(
                f"{filename!r} is a cloud attachment (a OneDrive/SharePoint "
                "link), not a file in the message."
            )
        if size > self.config.max_attachment_bytes:
            raise OutlookError(
                f"{filename!r} is {size // (1024 * 1024)} MB, over the "
                "server.max_attachment_mb limit."
            )
