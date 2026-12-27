from __future__ import annotations

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from outlook_mcp import server

from .fake_outlook import FakeAttachment
from .test_com import build, eid


@pytest.fixture
def backend(tmp_path, monkeypatch):
    b, ns = build(exclude_accounts=frozenset({"archive 2019"}))
    item = ns.stores[0].root.children[0].items[0]
    item.HTMLBody = (
        '<a href="https://nam02.safelinks.protection.outlook.com/?url='
        'https%3A%2F%2Fcontoso.sharepoint.com%2Fdoc">Doc</a>'
    )
    item.attachments.append(FakeAttachment("..\\evil.exe", b"MZ"))
    monkeypatch.setattr(server, "ATTACHMENT_DIR", tmp_path / "att")
    server.set_backend(b, b.config)
    yield b
    server.set_backend(None)


async def call(name: str, **args):
    async with Client(server.mcp) as client:
        result = await client.call_tool(name, args)
        return result.structured_content


async def test_roster_is_read_only():
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
    assert sorted(t.name for t in tools) == [
        "get_email",
        "get_email_attachment",
        "get_email_links",
        "get_emails",
        "list_accounts",
        "list_mailboxes",
        "search",
    ]
    assert all(t.annotations.readOnlyHint for t in tools)


async def test_get_emails_and_email(backend):
    rows = (await call("get_emails", filter="unread"))["result"]
    assert [r["id"] for r in rows] == [eid(1)]
    email = await call("get_email", message_id=eid(1))
    assert email["sender"] == "ann@contoso.com"


async def test_hidden_account_looks_missing(backend):
    with pytest.raises(ToolError, match="No account named 'Archive 2019'"):
        await call("list_mailboxes", account="Archive 2019")


async def test_bad_arguments_are_clean_errors(backend):
    with pytest.raises(ToolError, match="limit must be"):
        await call("get_emails", limit=0)
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        await call("search", query="x", after="yesterday")
    with pytest.raises(ToolError, match="EntryID"):
        await call("get_email", message_id="nope")


async def test_search_hint_when_empty(backend):
    out = (await call("search", query="zebra"))["result"]
    assert out["result"] == [] and "No results" in out["hint"]
    hits = (await call("search", query="budget", scope="subject"))["result"]
    assert eid(1) in [h["id"] for h in hits]


async def test_links_are_unwrapped(backend):
    out = await call("get_email_links", message_id=eid(1))
    assert out["links"][0]["url"] == "https://contoso.sharepoint.com/doc"


async def test_attachment_is_saved_with_a_safe_name(backend, tmp_path):
    out = await call(
        "get_email_attachment", message_id=eid(1), filename="..\\evil.exe"
    )
    assert out["filename"] == "evil.exe"
    path = server.ATTACHMENT_DIR
    saved = list(path.rglob("*"))
    assert any(p.name == "evil.exe" for p in saved)
    assert all(str(p).startswith(str(tmp_path)) for p in saved)
