"""Read-only access to Mail's on-disk store (needs Full Disk Access).

    ~/Library/Mail/V<N>/<account-uuid>/[Parent.mbox/]Box.mbox/
        Data/x/y/Messages/<id>[.partial].emlx
        Data/x/y/Attachments/<id>/<mime part no.>/<file>

.emlx = MIME byte count line + RFC 5322 message + XML plist footer.
All message content is attacker-controlled.
"""

from __future__ import annotations

import email
import fcntl
import ipaddress
import logging
import mimetypes
import os
import plistlib
import re
import stat
import warnings
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.header import decode_header
from email.message import Message
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

from .schema import json_safe, sqlite_text

logger = logging.getLogger(__name__)

MAX_EMLX_SIZE = 25 * 1024 * 1024  # OOM guard

_cached_mail_dir: Path | None = None


def _detect_mail_version() -> str:
    """Highest ``V<N>`` under ~/Library/Mail, default ``V10``."""
    try:
        versions = [
            int(e.name[1:])
            for e in (Path.home() / "Library" / "Mail").iterdir()
            if re.fullmatch(r"V\d+", e.name) and e.is_dir()
        ]
    except OSError:
        versions = []
    return f"V{max(versions, default=10)}"


def find_mail_directory() -> Path:
    """The live ``V<N>`` dir, cached. ``APPLE_MAIL_MAIL_DIR`` overrides
    (uncached). Raises FileNotFoundError, or PermissionError without FDA.
    """
    global _cached_mail_dir
    override = os.environ.get("APPLE_MAIL_MAIL_DIR")
    if override:
        mail_dir = Path(override).expanduser()
        if not mail_dir.is_dir():
            raise FileNotFoundError(
                f"APPLE_MAIL_MAIL_DIR not a dir: {mail_dir}"
            )
        return mail_dir
    if _cached_mail_dir is None:
        mail_dir = Path.home() / "Library" / "Mail" / _detect_mail_version()
        if not mail_dir.exists():
            raise FileNotFoundError(
                f"Mail directory not found: {mail_dir}\n"
                "Ensure Apple Mail has been used on this Mac."
            )
        try:
            next(mail_dir.iterdir(), None)
        except PermissionError as e:
            raise PermissionError(
                f"Cannot access {mail_dir}\n"
                "Grant Full Disk Access to Terminal:\n"
                "  System Settings → Privacy & Security → "
                "Full Disk Access"
            ) from e
        _cached_mail_dir = mail_dir
    return _cached_mail_dir


@dataclass
class AttachmentInfo:
    filename: str
    mime_type: str
    file_size: int
    content_id: str | None


@dataclass
class EmlxEmail:
    id: int
    subject: str
    sender: str
    content: str
    date_received: str  # UTC ISO
    emlx_path: Path
    attachments: list[AttachmentInfo] | None = None
    read: bool | None = None  # plist flags: a snapshot, not live state
    flagged: bool | None = None
    date_sent: str = ""
    reply_to: str = ""
    message_id_header: str = ""
    date_epoch: float | None = None
    sender_name: str = ""
    sender_address: str = ""  # lowercased
    to: list[dict[str, str]] = field(default_factory=list)  # {name, address}
    cc: list[dict[str, str]] = field(default_factory=list)
    recipients: str = ""  # lowercased To+Cc, comma-separated
    in_reply_to: str = ""
    thread_key: str = ""  # root Message-ID
    is_bulk: bool = False
    file_size: int | None = None
    file_mtime: float | None = None


class EmlxParseError(ValueError):
    """``kind`` goes to the DLQ: too_large | malformed | truncated |
    read_error. Truncated = Mail is likely still writing: retryable.
    """

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind

    @property
    def retryable(self) -> bool:
        return self.kind == "truncated"


# ── Safe reads ───────────────────────────────────────────────────────


def is_within(path: Path, root: Path) -> bool:
    """Resolved and component-based: /V100 is not inside /V10."""
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError, RuntimeError):
        return False


def _fd_real_path(fd: int) -> Path | None:
    get_path = getattr(fcntl, "F_GETPATH", None)  # macOS only
    if get_path is None:
        return None
    try:
        raw = fcntl.fcntl(fd, get_path, b"\0" * 1024)
    except OSError:
        return None
    return Path(raw.split(b"\0", 1)[0].decode("utf-8", "surrogateescape"))


def _has_ancestor_dir(real: Path, anchor: Path) -> bool:
    """By inode, not spelling: firmlinks give one dir several paths."""
    try:
        target = os.stat(anchor)
    except OSError:
        return False
    for parent in real.parents:
        try:
            if os.path.samestat(os.stat(parent), target):
                return True
        except OSError:
            continue
    return False


def read_mail_bytes(path: Path, anchors: tuple[Path, ...] = ()) -> bytes | None:
    """Bytes of a regular file <= MAX_EMLX_SIZE, else None.

    O_NOFOLLOW guards only the last component, so the *opened* fd's real path
    must also sit inside every anchor (TOCTOU dir→symlink swap); refused if
    unknowable. PermissionError propagates.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except PermissionError:
        raise
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_EMLX_SIZE:
            return None
        if anchors:
            real = _fd_real_path(fd)
            if real is None or not all(
                _has_ancestor_dir(real, a) for a in anchors
            ):
                logger.warning(
                    "Refusing read: %s resolved outside the Mail store", path
                )
                return None
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read(MAX_EMLX_SIZE + 1)[:MAX_EMLX_SIZE]
    finally:
        os.close(fd)


def mail_store_anchors() -> tuple[Path, ...]:
    try:
        return (find_mail_directory().resolve(),)
    except OSError:
        return ()


# ── .emlx parsing ────────────────────────────────────────────────────


def _mime_span(content: bytes) -> tuple[int, int]:
    """(start, declared end) of the MIME message."""
    if not content or content.isspace():
        raise EmlxParseError("malformed", "file is empty")
    start = content.find(b"\n") + 1
    if start == 0:
        raise EmlxParseError("malformed", "missing byte-count line")
    try:
        count = int(content[:start].strip())
    except ValueError as e:
        raise EmlxParseError("malformed", "invalid byte-count line") from e
    if count < 0:
        raise EmlxParseError("malformed", "negative byte count")
    return start, start + count


def parse_emlx(path: Path, anchors: tuple[Path, ...] = ()) -> EmlxEmail | None:
    """Lenient read-path variant; indexing uses the strict one (DLQ)."""
    try:
        return parse_emlx_strict(path, anchors)
    except EmlxParseError:
        return None


def parse_emlx_strict(path: Path, anchors: tuple[Path, ...] = ()) -> EmlxEmail:
    """Raises only EmlxParseError (whatever the parser threw), so one hostile
    message can't crash an indexing loop, or PermissionError (no FDA).
    """
    try:
        st = path.stat()
        if st.st_size > MAX_EMLX_SIZE:
            raise EmlxParseError(
                "too_large",
                f"{st.st_size} bytes exceeds the {MAX_EMLX_SIZE}-byte limit",
            )
        content = read_mail_bytes(path, anchors)
    except PermissionError:
        raise
    except OSError as e:
        raise EmlxParseError("read_error", str(e)) from e
    if content is None:
        raise EmlxParseError(
            "read_error",
            "not a regular file inside the Mail store (symlink or "
            "moved outside it)",
        )
    start, end = _mime_span(content)
    if end > len(content):
        # Mail writes non-atomically: never index a partial body.
        raise EmlxParseError(
            "truncated",
            f"declares {end - start} MIME bytes, only "
            f"{len(content) - start} present",
        )
    try:
        return json_safe(
            _build_email(path, st, content[start:end], content[end:])
        )
    except Exception as e:
        raise EmlxParseError("malformed", f"{type(e).__name__}: {e}") from e


def _build_email(
    path: Path, st: os.stat_result, mime: bytes, footer: bytes
) -> EmlxEmail:
    msg = email.message_from_bytes(mime)
    sender = decode_header_value(msg["From"])
    name, address = parseaddr(sender) if sender else ("", "")
    address = address.strip().lower()
    to, cc = _read_recipients(msg, "To"), _read_recipients(msg, "Cc")

    # Received: last hop's delivery time > Date: > plist.
    sent = _parse_rfc_date(msg["Date"])
    _, semicolon, stamp = str(msg["Received"] or "").rpartition(";")
    received = (_parse_rfc_date(stamp) if semicolon else None) or sent

    read = flagged = None
    try:
        plist = plistlib.loads(footer) if footer.strip() else None
        if plist is not None:
            flags = plist.get("flags", 0)
            read, flagged = bool(flags & 1), bool(flags & 1 << 4)
            ts = float(plist.get("date-received") or 0)
            if received is None and ts:
                # < 1e9 (Sept 2001 as Unix time) means Core Data epoch.
                received = datetime.fromtimestamp(
                    ts + 978_307_200 if ts < 1_000_000_000 else ts, tz=UTC
                )
    except Exception:
        pass  # footer is best-effort

    message_id = str(msg.get("Message-ID", "") or "").strip()
    in_reply_to = _first_msgid(msg.get("In-Reply-To"))
    return EmlxEmail(
        id=extract_message_id(path),
        subject=decode_header_value(msg["Subject"]),
        sender=sender,
        content=_extract_body_text(msg),
        date_received=_utc_iso(received),
        emlx_path=path,
        attachments=_extract_attachments(msg, emlx_path=path) or None,
        read=read,
        flagged=flagged,
        # An unparseable raw Date stays visible.
        date_sent=_utc_iso(sent) or str(msg["Date"] or ""),
        reply_to=decode_header_value(msg["Reply-To"]),
        message_id_header=message_id,
        date_epoch=received.timestamp() if received else None,
        sender_name=name.strip().strip('"'),
        sender_address=address,
        to=to,
        cc=cc,
        recipients=",".join(
            r["address"].lower() for r in (*to, *cc) if "@" in r["address"]
        ),
        in_reply_to=in_reply_to,
        thread_key=_first_msgid(msg.get("References"))
        or in_reply_to
        or _first_msgid(message_id),
        is_bulk=_is_bulk(msg, address),
        file_size=st.st_size,
        file_mtime=st.st_mtime,
    )


def extract_message_id(path: Path) -> int:
    """``12345[.partial].emlx`` → 12345; ValueError if not numeric."""
    return int(path.name.split(".")[0])


# ── Headers ──────────────────────────────────────────────────────────


def _read_recipients(msg: Message, header: str) -> list[dict[str, str]]:
    # Split before RFC 2047 decoding: an encoded comma stays in its name.
    # str(): raw 8-bit headers surface as Header objects.
    return [
        {"name": decode_header_value(name), "address": address}
        for name, address in getaddresses(
            [str(v) for v in msg.get_all(header, [])]
        )
        if address
    ]


def decode_header_value(raw) -> str:
    """RFC 2047 + raw 8-bit (RFC 6532) → text. Never raises."""
    if raw is None:
        return ""
    try:
        chunks = decode_header(raw)
    except Exception:
        return _fix_surrogates(str(raw))
    out: list[str] = []
    for chunk, charset in chunks:
        if isinstance(chunk, str):
            out.append(_fix_surrogates(chunk))
            continue
        cs = (charset or "").lower()
        try:
            out.append(
                _decode_8bit(chunk)
                if cs in ("", "unknown-8bit", "us-ascii", "ascii")
                else chunk.decode(cs, errors="replace")
            )
        except LookupError:
            out.append(_decode_8bit(chunk))
    return "".join(out).strip()


def _decode_8bit(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _fix_surrogates(text: str) -> str:
    """Undo surrogateescape; other lone surrogates become U+FFFD."""
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        pass
    try:
        return _decode_8bit(text.encode("utf-8", "surrogateescape"))
    except UnicodeEncodeError:
        return sqlite_text(text)


def _parse_rfc_date(value) -> datetime | None:
    """Naive = UTC. Bogus years are dropped (they'd poison ordering)."""
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(str(value).strip())
    except (ValueError, TypeError, IndexError):
        return None
    if not 1971 <= dt.year <= 2100:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _utc_iso(dt: datetime | None) -> str:
    return dt.astimezone(UTC).isoformat() if dt else ""


_MSGID_RE = re.compile(r"<[^<>\s]+>")


def _first_msgid(value) -> str:
    m = _MSGID_RE.search(str(value or ""))
    return m.group() if m else ""


_NOREPLY_RE = re.compile(
    r"^(no[-_.]?reply|do[-_.]?not[-_.]?reply|notifications?|mailer-daemon|"
    r"bounce[s]?|newsletter|news|marketing|updates?)([+@-]|$)"
)


def _is_bulk(msg: Message, sender_address: str) -> bool:
    """List, newsletter or machine-generated."""

    def header(name: str) -> str:
        return str(msg.get(name, "") or "").strip().lower()

    return bool(
        msg.get("List-Id")
        or msg.get("List-Unsubscribe")
        or header("Precedence") in ("bulk", "list", "junk")
        or header("Auto-Submitted") not in ("", "no")
        or _NOREPLY_RE.match(sender_address.split("@", 1)[0])
    )


# ── Body ─────────────────────────────────────────────────────────────


def _body_parts(msg: Message) -> Iterator[Message]:
    """Leaf parts of the message's own body: no attachments, no descent into
    message/rfc822 (forwarded text is not the sender's words).
    """
    if (
        msg.get_content_disposition() == "attachment"
        or msg.get_content_maintype() == "message"
    ):
        return
    if msg.is_multipart():
        for child in _children(msg):
            yield from _body_parts(child)
    else:
        yield msg


def _children(part: Message) -> list[Message]:
    payload = part.get_payload()
    if not isinstance(payload, list):
        return []
    return [c for c in payload if isinstance(c, Message)]


def _decoded_payload(part: Message) -> bytes | None:
    payload = part.get_payload(decode=True)
    return payload if isinstance(payload, bytes) and payload else None


def _decode_part(part: Message) -> str:
    payload = _decoded_payload(part) or b""
    try:
        return payload.decode(
            part.get_content_charset() or "utf-8", errors="replace"
        )
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _extract_body_text(msg: Message) -> str:
    """text/plain parts if any, else stripped text/html."""

    def texts(content_type: str) -> list[str]:
        found = (
            _decode_part(p)
            for p in _body_parts(msg)
            if p.get_content_type() == content_type
        )
        return [t for t in found if t]

    if plain := texts("text/plain"):
        return "\n".join(plain)
    if html := texts("text/html"):
        return "\n\n".join(filter(None, map(_strip_html, html)))
    if not msg.is_multipart() and msg.get_content_maintype() == "text":
        return _decode_part(msg)
    return ""


_QUOTE_HEADER_RE = re.compile(
    r"^(On .{0,300}?wrote:\s*$"
    r"|-{2,}\s*Original Message\s*-{2,}"
    r"|-{2,}\s*Forwarded message\s*-{2,}"
    r"|From: .+\n(Sent|Date): .+)",
    re.MULTILINE | re.IGNORECASE,
)


def strip_quoted_text(text: str) -> str:
    """Cut at the first reply/forward header and drop ``>`` lines; unchanged
    if that would leave nothing.
    """
    m = _QUOTE_HEADER_RE.search(text)
    head = text[: m.start()] if m else text
    out = "\n".join(
        ln for ln in head.splitlines() if not ln.lstrip().startswith(">")
    ).rstrip()
    return out or text


# Text no human sees (hidden preheaders, zero-size spans) is a classic
# prompt-injection carrier: dropped along with non-content tags.
_DROP_TAGS = "script, style, head, title"
_HIDDEN_CSS = '[hidden], [aria-hidden="true"]'
_ZERO = r"0(?![.\d]*[1-9])"
_HIDDEN_STYLE_RE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden"
    rf"|font-size\s*:\s*{_ZERO}|opacity\s*:\s*{_ZERO}"
    rf"|max-height\s*:\s*{_ZERO}",
    re.IGNORECASE,
)


def _strip_html(html: str) -> str:
    """lexbor, falling back to (~5x slower) BeautifulSoup if it raises. A
    real parser, not regex: malformed markup must not smuggle tags through.
    """
    try:
        text = _strip_html_lexbor(html)
    except Exception:
        try:
            text = _strip_html_soup(html)
        except Exception:
            return ""  # one bad email must not stop a scan
    text = re.sub(r"\n\s*\n", "\n\n", text)
    return re.sub(r" {2,}", " ", text).strip()


def _strip_html_lexbor(html: str) -> str:
    from selectolax.lexbor import LexborHTMLParser

    tree = LexborHTMLParser(html)
    for css in (_DROP_TAGS, _HIDDEN_CSS):
        for tag in tree.css(css):
            tag.decompose()
    # Newsletters repeat a few inline styles thousands of times: match each
    # distinct value once.
    hidden: dict[str, bool] = {}
    for tag in tree.css("[style]"):
        style = tag.attributes.get("style") or ""
        hide = hidden.get(style)
        if hide is None:
            hide = hidden[style] = bool(_HIDDEN_STYLE_RE.search(style))
        if hide:
            tag.decompose()
    return tree.body.text(separator="\n", strip=True) if tree.body else ""


def _soup(html: str):
    from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
        return BeautifulSoup(html, "html.parser")


def _strip_html_soup(html: str) -> str:
    soup = _soup(html)
    for tags in (
        soup.select(_DROP_TAGS),
        soup.select(_HIDDEN_CSS),
        soup.find_all(style=_HIDDEN_STYLE_RE),
    ):
        for tag in tags:
            tag.decompose()
    return soup.get_text(separator="\n", strip=True)


# ── Attachments ──────────────────────────────────────────────────────


def _estimate_attachment_size(part: Message) -> int:
    """Decoded size without decoding (no 20 MB allocations while indexing)."""
    # Attacker-controlled: out-of-range would overflow SQLite's INTEGER.
    try:
        size = int(part.get("Content-Length") or -1)
    except (ValueError, TypeError):
        size = -1
    if 0 <= size <= MAX_EMLX_SIZE:
        return size

    raw = part.get_payload(decode=False)
    if not raw or not isinstance(raw, str):
        return 0
    encoding = (part.get("Content-Transfer-Encoding") or "").lower().strip()
    if encoding != "base64":
        return len(raw)
    # str.count and an index scan, not replace()/rstrip(): zero copies (#81).
    clean_len = len(raw) - sum(map(raw.count, "\n\r "))
    if clean_len == 0:
        return 0
    end = len(raw)
    while end > 0 and raw[end - 1] in " \n\r\t":
        end -= 1
    padding = 0
    while padding < end and raw[end - 1 - padding] == "=":
        padding += 1
    return clean_len * 3 // 4 - padding


def _mime_part_numbers(msg: Message) -> dict[int, str]:
    """``id(part)`` → "2.1"-style number, Mail's Attachments/<id>/ subdirs."""
    result: dict[int, str] = {}

    def walk(part: Message, prefix: str) -> None:
        for i, child in enumerate(_children(part), 1):
            number = f"{prefix}{i}"
            if child.is_multipart():
                walk(child, number + ".")
            else:
                result[id(child)] = number

    if msg.is_multipart():
        walk(msg, "")
    else:
        result[id(msg)] = "1"
    return result


def _synthetic_inline_name(content_id: str, mime_type: str) -> str:
    """Addressable name for a cid-only inline part (#86)."""
    safe_cid = re.sub(r"[^A-Za-z0-9._-]", "_", content_id)
    if mimetypes.guess_type(safe_cid)[0] == mime_type:
        return f"inline_{safe_cid}"  # already "logo.png"
    return f"inline_{safe_cid}{mimetypes.guess_extension(mime_type) or ''}"


def _attachment_parts(
    msg: Message,
) -> Iterator[tuple[Message, str, str | None, str]]:
    """(part, mime type, content id, name). Listing and extraction share
    this, so every advertised name can be fetched back.
    """
    for part in msg.walk():
        mime_type = part.get_content_type()
        attached = (
            "attachment" in str(part.get("Content-Disposition") or "").lower()
        )
        if part.get_content_maintype() == "multipart" or (
            mime_type in ("text/plain", "text/html") and not attached
        ):
            continue
        raw_cid = part.get("Content-ID")
        cid = json_safe(str(raw_cid)).strip("<>") if raw_cid else None
        name = json_safe(decode_header_value(part.get_filename()))
        if not name:
            if cid:
                name = _synthetic_inline_name(cid, mime_type)
            elif not attached:
                continue
        yield part, mime_type, cid or None, name


def _find_external_attachment(
    emlx_path: Path, msg_id: int, part_no: str, filename: str
) -> Path | None:
    """Locate a ``.partial.emlx`` attachment under
    ``Data/…/Attachments/<msg_id>/<part_no>/``: ``filename``, else the dir's
    only file (Mail may use a generic name). Regular non-symlink files inside
    the part dir only; a name escaping it is hostile, so no fallback.
    """
    data_dir = emlx_path.parent.parent
    part_dir = data_dir / "Attachments" / str(msg_id) / str(part_no)
    # The Attachments dirs themselves must not lead elsewhere either.
    if not part_dir.is_dir() or not is_within(part_dir, data_dir):
        return None
    if not is_within(part_dir / filename, part_dir):
        return None

    def ok(candidate: Path) -> bool:
        try:
            return (
                not candidate.is_symlink()
                and candidate.is_file()
                and is_within(candidate, part_dir)
            )
        except PermissionError:
            raise
        except OSError:
            return False

    if ok(part_dir / filename):
        return part_dir / filename
    try:
        files = [
            f
            for f in part_dir.iterdir()
            if not f.name.startswith(".") and ok(f)  # .DS_Store, ._name
        ]
    except PermissionError:
        raise
    except OSError:
        return None
    return files[0] if len(files) == 1 else None


def _extract_attachments(
    msg: Message, *, emlx_path: Path | None = None
) -> list[AttachmentInfo]:
    """Metadata only. With ``emlx_path``, a 0-size part is stat'ed from
    external storage.
    """
    if not msg.is_multipart():
        return []
    try:
        msg_id = extract_message_id(emlx_path) if emlx_path else None
    except ValueError:
        msg_id = None
    part_numbers = _mime_part_numbers(msg)
    found = []
    for part, mime_type, cid, name in _attachment_parts(msg):
        size = _estimate_attachment_size(part)
        # Without a part number the lookup would hit the Attachments root.
        number = part_numbers.get(id(part))
        if size == 0 and emlx_path and msg_id is not None and number:
            ext = _find_external_attachment(emlx_path, msg_id, number, name)
            if ext is not None:
                try:
                    size = ext.stat().st_size
                except OSError:
                    pass
        found.append(AttachmentInfo(name, mime_type, size, cid))
    return found


def _load_message(path: Path, anchors: tuple[Path, ...]) -> Message | None:
    content = read_mail_bytes(path, anchors)
    if content is None:
        return None
    start, end = _mime_span(content)
    return email.message_from_bytes(content[start:end])


def get_attachment_content(
    emlx_path: Path, target_filename: str, anchors: tuple[Path, ...] = ()
) -> tuple[bytes, str] | None:
    """(bytes, mime type), None if absent. PermissionError propagates: a
    denied read is not "not found" (#109). Exact-case names win over
    case-insensitive ones.
    """
    target = target_filename.strip()
    try:
        msg = _load_message(emlx_path, anchors)
        if msg is None:
            return None
        matches = [
            (name.strip() != target, part, mime_type)
            for part, mime_type, _, name in _attachment_parts(msg)
            if name.strip().lower() == target.lower()
        ]
        part_numbers = _mime_part_numbers(msg)
        for _, part, mime_type in sorted(matches, key=lambda m: m[0]):
            if payload := _decoded_payload(part):
                return payload, mime_type
            number = part_numbers.get(id(part))
            if number is not None and (
                external := _read_external_attachment(
                    emlx_path, number, target_filename
                )
            ):
                return external
    except PermissionError:
        raise
    except (OSError, ValueError):
        pass
    return None


def _read_external_attachment(
    emlx_path: Path, part_no: str, filename: str
) -> tuple[bytes, str] | None:
    # Anchors resolve BEFORE any check, so a later dir swap is caught.
    anchors = (emlx_path.parent.parent.resolve(), *mail_store_anchors())
    path = _find_external_attachment(
        emlx_path, extract_message_id(emlx_path), part_no, filename
    )
    data = read_mail_bytes(path, anchors) if path else None
    if path is None or data is None:
        return None
    return data, (
        mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    )


# ── Links ────────────────────────────────────────────────────────────

# Output budgets: nested <a> tags in hostile mail once produced tens of MB.
MAX_LINKS = 100
MAX_LINK_TEXT = 200
_MAX_LINK_LENGTH = 200  # longer = tracking/redirect URL

_NUMERIC_LABEL = re.compile(r"^(?:0x[0-9a-f]*|[0-9]+)$")
_SAFE_URL_CHARS = re.compile(r"^[\x21-\x7e]+$")


@dataclass
class LinkInfo:
    url: str
    text: str


def _bounded_text(tag) -> str:
    """Lazy: O(MAX_LINK_TEXT), not O(subtree)."""
    out = ""
    for piece in tag.stripped_strings:
        out += piece
        if len(out) >= MAX_LINK_TEXT:
            break
    return out[:MAX_LINK_TEXT]


def _is_public_web_url(url: str) -> bool:
    """http(s) to an unambiguously public host (SSRF / local-action guard).

    Refuses whatever a client might parse differently from Python:
    backslashes, userinfo, non-ASCII, zone ids, non-canonical numeric hosts
    ("2130706433", "127.0.0.0x1" are IPv4 to WHATWG parsers).
    """
    if "\\" in url or not _SAFE_URL_CHARS.match(url.split("#", 1)[0]):
        return False
    try:
        parts = urlsplit(url)
        _ = parts.port  # ValueError if malformed
        host = parts.hostname or ""
        if (
            parts.scheme.lower() not in ("http", "https")
            or "@" in parts.netloc
            or "%" in host
        ):
            return False
        host = host.encode("idna").decode("ascii").lower().rstrip(".")
    except ValueError:  # includes UnicodeError
        return False
    if not host or f".{host}".endswith((".localhost", ".local")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return not _NUMERIC_LABEL.match(host.rsplit(".", 1)[-1])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global


def get_email_links(
    emlx_path: Path, anchors: tuple[Path, ...] = ()
) -> list[LinkInfo]:
    """[] if none/unparseable; PermissionError propagates (#109)."""
    try:
        msg = _load_message(emlx_path, anchors)
        # not truthiness: a Message without headers is falsy
        if msg is None:
            return []
        return json_safe(_extract_links_from_message(msg))
    except PermissionError:
        raise
    except (OSError, ValueError):
        return []


def _extract_links_from_message(msg: Message) -> list[LinkInfo]:
    """Distinct ``<a href>`` URLs; stops one past MAX_LINKS so callers can
    tell the list was cut.
    """
    links: dict[str, LinkInfo] = {}
    for part in msg.walk():
        if part.get_content_type() != "text/html":
            continue
        for tag in _soup(_decode_part(part)).find_all("a", href=True):
            url = str(tag["href"]).strip()
            if (
                url in links
                or len(url) > _MAX_LINK_LENGTH
                or not _is_public_web_url(url)
            ):
                continue
            links[url] = LinkInfo(url, _bounded_text(tag))
            if len(links) > MAX_LINKS:
                return list(links.values())
    return list(links.values())


# ── Store walk ───────────────────────────────────────────────────────


class ScanErrors(list):
    """Unreadable dirs. Rows under them must not be reconciled as deleted."""

    def covers(self, path: str | Path) -> bool:
        p = str(path)
        return any(p == d or p.startswith(d.rstrip("/") + "/") for d in self)


def iter_disk_inventory(
    mail_dir: Path,
    exclude_account_uuids: Collection[str] | None = None,
    errors: ScanErrors | None = None,
) -> Iterator[tuple[str, str, int, str]]:
    """Every message as (account, mailbox, id, path), sorted, unparsed.

    Applies the configured mailbox include/exclude lists. Account exclusions
    arrive as resolved UUIDs: this layer is JXA-free.
    """
    from ..config import (
        get_index_exclude_mailboxes,
        get_index_include_mailboxes,
    )

    exclude = get_index_exclude_mailboxes()
    include = get_index_include_mailboxes()
    hidden = {"MailData", *(exclude_account_uuids or ())}

    def onerror(exc: OSError) -> None:
        if errors is not None and exc.filename:
            errors.append(str(exc.filename))
        logger.warning("Could not read %s: %s", exc.filename, exc)

    root = str(mail_dir)
    for dirpath, dirnames, filenames in os.walk(root, onerror=onerror):
        if dirpath == root:
            dirnames[:] = [d for d in dirnames if d not in hidden]
            continue
        account, *below = dirpath[len(root) :].strip("/").split("/")
        if dirpath.endswith(".mbox") and not mailbox_indexable(
            mailbox_from_parts(below), exclude, include
        ):
            # Nested mailboxes are judged on their own.
            dirnames[:] = [d for d in dirnames if d.endswith(".mbox")]
            continue
        if "Data" in below and "Attachments" in dirnames:
            dirnames.remove("Attachments")  # an attached 1.emlx isn't mail
        dirnames.sort()
        names = sorted(n for n in filenames if n.endswith(".emlx"))
        # Derived once per dir, not per file.
        mailbox = mailbox_from_parts(below) if names else ""
        for name in names:
            try:
                msg_id = int(name.split(".", 1)[0])
            except ValueError:
                continue
            yield account, mailbox, msg_id, f"{dirpath}/{name}"


def iter_disk_fingerprints(
    mail_dir: Path,
    exclude_account_uuids: Collection[str] | None = None,
    errors: ScanErrors | None = None,
) -> Iterator[tuple[str, str, int, str, int | None, float | None]]:
    """:func:`iter_disk_inventory` + (size, mtime), so sync notices in-place
    rewrites and finished downloads.
    """
    for entry in iter_disk_inventory(mail_dir, exclude_account_uuids, errors):
        try:
            st = os.stat(entry[3])
            yield (*entry, st.st_size, st.st_mtime)
        except OSError:
            yield (*entry, None, None)


def find_message_file(
    mail_dir: Path, account: str, mailbox: str, message_id: int
) -> Path | None:
    """The .emlx of one message in a known mailbox, by probing where Mail
    puts it: ``<box>.mbox/<store>/Data/<digits>/Messages``, digits being those
    of ``id // 1000`` reversed (123456 → 3/2/1; none below 1000).
    """
    names = mailbox.split("/")
    if any(n in ("", ".", "..") for n in (account, *names)):
        return None
    box = mail_dir.joinpath(account, *(f"{n}.mbox" for n in names))
    shard = [*reversed(str(message_id // 1000))] if message_id >= 1000 else []
    try:
        stores = [e.name for e in os.scandir(box) if e.is_dir()]
    except OSError:
        return None
    for store in stores:
        folder = box.joinpath(store, "Data", *shard, "Messages")
        for name in (f"{message_id}.emlx", f"{message_id}.partial.emlx"):
            if (folder / name).is_file():
                return folder / name
    return None


def mailbox_from_parts(parts: Iterable[str]) -> str:
    """Path components below the account → ``Inbox/Clients``: everything up
    to the last ``.mbox`` before the message store. ``Unknown`` if none.
    """
    components: list[str] = []
    end = 0
    for part in parts:
        if part in ("Data", "Messages", "Attachments") or part.endswith(
            ".emlx"
        ):
            break
        components.append(part.removesuffix(".mbox"))
        if part.endswith(".mbox"):
            end = len(components)
    return "/".join(components[:end]) or "Unknown"


def is_mailbox_excluded(mailbox: str, entries: Iterable[str] | None) -> bool:
    """Case-insensitive match on full path, leaf, or ancestor."""
    path = mailbox.casefold()
    leaf = path.rsplit("/", 1)[-1]
    for entry in entries or ():
        e = str(entry).strip().strip("/").casefold()
        if e and (path == e or leaf == e or path.startswith(e + "/")):
            return True
    return False


def mailbox_indexable(
    mailbox: str, exclude: Collection[str], include: Collection[str]
) -> bool:
    """Exclusions win; an empty allowlist admits everything."""
    return not is_mailbox_excluded(mailbox, exclude) and (
        not include or is_mailbox_excluded(mailbox, include)
    )


def parse_emlx_location(emlx_path: Path | str) -> tuple[str, str, int] | None:
    """(account, mailbox, id) for a path containing ``/V<N>/``, else None."""
    p = Path(emlx_path)
    versions = [
        i for i, part in enumerate(p.parts) if re.fullmatch(r"V\d+", part)
    ]
    if not versions or p.suffix != ".emlx":
        return None
    account, *below = p.parts[versions[-1] + 1 :]
    mailbox = mailbox_from_parts(below)
    try:
        msg_id = extract_message_id(p)
    except ValueError:
        return None
    return None if mailbox == "Unknown" else (account, mailbox, msg_id)
