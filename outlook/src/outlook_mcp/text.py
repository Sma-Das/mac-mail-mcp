"""HTML, link and query helpers shared by the backends."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .models import Link

_MAX_LINK_LENGTH = 2048
_HTTP = re.compile(r"https?:", re.I)

# Defender for Office 365 rewrites links as
# https://<region>.safelinks.protection.outlook.com/?url=<orig>.
_SAFELINKS_HOST = re.compile(
    r"(^|\.)safelinks\.protection\.(outlook\.com|office365\.us)$", re.I
)

# Hides text from a person but not from a model reading the extracted text.
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none"
    r"|visibility\s*:\s*hidden"
    r"|opacity\s*:\s*0(\.0*)?\s*(;|$|!)"
    # Zero in any unit; one unit only in absolute sizes (1em is normal).
    r"|font-size\s*:\s*0(\.0*)?\s*(px|pt|em|rem|%)?\s*(;|$|!)"
    r"|font-size\s*:\s*1(\.0*)?\s*(px|pt)\s*(;|$|!)"
    # height / max-height, not line-height.
    r"|(?<![\w-])(max-)?height\s*:\s*0(px)?\s*(;|$|!)",
    re.I,
)


def _is_hidden(attrs: dict) -> bool:
    if "hidden" in attrs or (attrs.get("aria-hidden") or "") == "true":
        return True
    return bool(_HIDDEN_STYLE.search(attrs.get("style") or ""))


def _parse(html: str) -> Any:
    from selectolax.lexbor import LexborHTMLParser  # slow import

    return LexborHTMLParser(html)


def html_to_text(html: str) -> str:
    """Drops scripts, styles and invisible elements (a prompt-injection
    vector).
    """
    tree = _parse(html)
    for node in tree.css("script, style, head, title, template"):
        node.decompose()
    for node in tree.css("[hidden], [aria-hidden], [style]"):
        if _is_hidden(node.attributes):
            node.decompose()
    body = tree.body or tree.root
    if body is None:
        return ""
    text = body.text(separator="\n", strip=True)
    return re.sub(r"\n{3,}", "\n\n", text)


def unwrap_safelink(url: str) -> str | None:
    """The original URL inside a Safe Links wrapper, or None."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if not parts.hostname or not _SAFELINKS_HOST.search(parts.hostname):
        return None
    target = parse_qs(parts.query).get("url")
    return target[0] if target else None


def extract_links(html: str) -> list[Link]:
    """Deduplicated ``<a href>`` links, http(s) only, Safe Links unwrapped."""
    links: list[Link] = []
    seen: set[str] = set()
    for node in _parse(html).css("a[href]"):
        href = (node.attributes.get("href") or "").strip()
        if len(href) > _MAX_LINK_LENGTH or not _HTTP.match(href):
            continue
        original = unwrap_safelink(href)
        if original is not None and not _HTTP.match(original):
            continue  # a wrapper around javascript:, data: and the like
        url = original or href
        if url in seen:
            continue
        seen.add(url)
        link: Link = {"url": url, "text": node.text(strip=True)}
        if original:
            link["wrapped_url"] = href
        links.append(link)
    return links


@dataclass(frozen=True)
class Term:
    """A word, a quoted phrase, or a ``prefix*``."""

    text: str
    prefix: bool = False


_TERM_RE = re.compile(r'"([^"]+)"|(\S+)')


def parse_query(query: str) -> list[Term]:
    """AND-ed terms: ``budget "quarterly report" meet*`` is three. Stray quotes
    and control characters are dropped.
    """
    cleaned = re.sub(r"[\x00-\x1f\x7f]", " ", query)
    terms: list[Term] = []
    for phrase, word in _TERM_RE.findall(cleaned):
        raw = (phrase or word).replace('"', "").strip()
        if not raw:
            continue
        prefix = bool(word) and raw.endswith("*") and len(raw) > 1
        raw = raw.rstrip("*").strip() if prefix else raw.strip("*")
        if raw:
            terms.append(Term(raw, prefix))
    return terms


def snippet(text: str, terms: list[Term], width: int = 160) -> str:
    """Window around the first matching term, else the start."""
    flat = " ".join(text.split())
    lowered = flat.casefold()
    found = (lowered.find(t.text.casefold()) for t in terms)
    hit = next((i for i in found if i >= 0), 0)
    start = max(0, hit - width // 3)
    end = min(len(flat), start + width)
    out = flat[start:end]
    return ("…" if start else "") + out + ("…" if end < len(flat) else "")


def safe_filename(name: str) -> str:
    """A filename with no directory parts or characters Windows rejects."""
    base = re.split(r"[\\/]", name)[-1]
    base = re.sub(r'[<>:"|?*\x00-\x1f]', "_", base).strip(" .")
    return base or "attachment"
