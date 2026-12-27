from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest

from outlook_mcp.backends import com as C
from outlook_mcp.backends.base import (
    DateWindow,
    NotFoundError,
    OutlookError,
    search_window,
)
from outlook_mcp.config import Config
from outlook_mcp.text import parse_query

from .fake_outlook import (
    FakeAccount,
    FakeApp,
    FakeAttachment,
    FakeComError,
    FakeFolder,
    FakeItem,
    FakeNamespace,
    FakeRecipient,
    FakeStore,
)

HEX = "00000000ABCDEF"


def eid(n: int) -> str:
    return f"{HEX}{n:04X}"


def days_ago(n: float) -> datetime:
    return datetime.now(UTC) - timedelta(days=n)


def build(indexed: bool = True, **config_kwargs):
    inbox = FakeFolder(
        "Inbox",
        items=[
            FakeItem(
                eid(1),
                "Quarterly budget review",
                "Ann Lee",
                "/O=EXCHANGELABS/OU=X/CN=ANN",
                SenderEmailType="EX",
                smtp="ann@contoso.com",
                Body="Please review the Q1 budget before Friday.",
                received=days_ago(0.01),
                UnRead=True,
                recipients=[
                    FakeRecipient("Me", "/O=X/CN=ME", 1, "me@contoso.com"),
                    FakeRecipient("Bob", "bob@contoso.com", 2),
                ],
                attachments=[FakeAttachment("Budget.xlsx", b"xlsx")],
            ),
            FakeItem(
                eid(2),
                "Lunch?",
                "Bob",
                "bob@contoso.com",
                Body="Pizza at noon",
                received=days_ago(3),
                flag=2,
            ),
            FakeItem(
                eid(3),
                "Old newsletter",
                "News",
                "news@example.com",
                Body="budget tips",
                received=days_ago(30),
            ),
        ],
        children=[
            FakeFolder(
                "Projects",
                items=[
                    FakeItem(
                        eid(4),
                        "Project budget",
                        "Cy",
                        "cy@contoso.com",
                        Body="numbers",
                        received=days_ago(1),
                    )
                ],
            )
        ],
    )
    primary = FakeStore(
        "me@contoso.com",
        [
            inbox,
            FakeFolder("Sent Items"),
            FakeFolder(
                "Deleted Items",
                items=[
                    FakeItem(eid(5), "deleted budget", received=days_ago(2))
                ],
            ),
            FakeFolder("Calendar", item_type=1, children=[FakeFolder("Sub")]),
        ],
        indexed=indexed,
    )
    shared = FakeStore(
        "Support",
        [
            FakeFolder(
                "Inbox",
                items=[
                    FakeItem(
                        eid(6),
                        "Customer budget question",
                        "Dee",
                        "dee@customer.com",
                        received=days_ago(0.5),
                    )
                ],
            ),
            FakeFolder("Projects"),
        ],
        store_type=1,
        indexed=indexed,
        owner=("Support Team", "support@contoso.com"),
    )
    pst = FakeStore(
        "Archive 2019",
        [
            FakeFolder(
                "Posteingang",
                items=[FakeItem(eid(7), "secret budget", received=days_ago(5))],
            )
        ],
        store_type=3,
        file_path="C:\\archive.pst",
        defaults={6: "Posteingang"},
    )
    public = FakeStore("Public Folders", [], store_type=2)
    ns = FakeNamespace(
        [primary, shared, pst, public],
        [FakeAccount("me@contoso.com", 0, primary)],
    )
    backend = C.ComBackend(
        Config(**config_kwargs), app_factory=lambda: FakeApp(ns)
    )
    return backend, ns


def test_accounts_cover_shared_and_pst_but_not_public_folders():
    backend, _ = build()
    accounts = backend.list_accounts()
    assert [(a["name"], a["type"], a["email"]) for a in accounts] == [
        ("me@contoso.com", "exchange-primary", "me@contoso.com"),
        ("Support", "exchange-delegate", "support@contoso.com"),
        ("Archive 2019", "pst", ""),
    ]


def test_hidden_account_is_invisible_everywhere():
    backend, _ = build(exclude_accounts=frozenset({"archive 2019"}))
    assert "Archive 2019" not in [a["name"] for a in backend.list_accounts()]
    with pytest.raises(NotFoundError):
        backend.get_emails("Archive 2019", None, "all", 10, 0)
    # Its message cannot be fetched by id either.
    with pytest.raises(NotFoundError):
        backend.get_email(eid(7), None)
    hits = backend.search(
        "secret", None, None, "all", 20, 0, DateWindow(), set()
    ).results
    assert hits == []


def test_list_mailboxes_paths_skip_non_mail_folders():
    backend, _ = build()
    names = [m["name"] for m in backend.list_mailboxes(None)]
    assert names == ["Inbox", "Inbox/Projects", "Sent Items", "Deleted Items"]
    inbox = backend.list_mailboxes(None)[0]
    assert inbox["unread_count"] == 1 and inbox["total_count"] == 3


def test_get_emails_newest_first_with_paging():
    backend, _ = build()
    rows = backend.get_emails(None, None, "all", 2, 0)
    assert [r["id"] for r in rows] == [eid(1), eid(2)]
    first = rows[0]
    assert first["sender"] == "ann@contoso.com"  # SMTP, not the X.500 DN
    assert first["read"] is False and first["has_attachments"] is True
    assert first["mailbox"] == "Inbox" and first["account"] == "me@contoso.com"
    assert backend.get_emails(None, None, "all", 2, 2)[0]["id"] == eid(3)


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("unread", [eid(1)]),
        ("flagged", [eid(2)]),
        ("today", [eid(1)]),
        ("last_7_days", [eid(1), eid(2)]),
    ],
)
def test_get_emails_filters(kind, expected):
    backend, _ = build()
    assert [r["id"] for r in backend.get_emails(None, None, kind, 50, 0)] == (
        expected
    )


def test_date_filter_stops_at_first_older_row():
    backend, ns = build()
    inbox = ns.stores[0].root.children[0]
    backend.get_emails(None, "Inbox", "today", 50, 0)
    # No date ever goes into the restriction (locale-dependent in DASL).
    assert inbox.restrictions == [""]


def test_folder_resolution():
    backend, _ = build()
    assert backend.get_emails(None, "inbox/projects", "all", 5, 0)[0]["id"] == (
        eid(4)
    )
    # A unique leaf name resolves anywhere in the tree.
    assert backend.get_emails(None, "Projects", "all", 5, 0)[0]["id"] == eid(4)
    # Localized PST inbox via GetDefaultFolder.
    assert backend.get_emails("Archive 2019", "Inbox", "all", 5, 0)[0][
        "id"
    ] == eid(7)
    with pytest.raises(NotFoundError):
        backend.get_emails(None, "Nope", "all", 5, 0)


def test_ambiguous_leaf_name_is_an_error():
    backend, ns = build()
    ns.stores[0].root.children[1].children.append(FakeFolder("Projects"))
    ns.stores[0]._assign(ns.stores[0].root, "\\\\me@contoso.com")
    with pytest.raises(ValueError, match="several folders"):
        backend.get_emails(None, "Projects", "all", 5, 0)


def test_unknown_account_lists_choices():
    backend, _ = build()
    with pytest.raises(NotFoundError, match=r"Available: me@contoso\.com"):
        backend.list_mailboxes("nobody")


def test_search_all_accounts_uses_index_and_skips_excluded():
    backend, ns = build()
    out = backend.search(
        "budget", None, None, "all", 20, 0, DateWindow(), {"deleted items"}
    )
    ids = [r["id"] for r in out.results]
    # Newest first across stores; Deleted Items skipped.
    assert ids == [eid(1), eid(6), eid(4), eid(7), eid(3)]
    assert out.partial_reason is None
    assert "ci_phrasematch" in ns.stores[0].root.children[0].restrictions[0]
    assert "budget" in out.results[0]["content_snippet"].casefold()


def test_search_without_instant_search_uses_like():
    backend, ns = build(indexed=False)
    backend.search("budget", None, "Inbox", "all", 20, 0, DateWindow(), set())
    restriction = ns.stores[0].root.children[0].restrictions[-1]
    assert "like '%budget%'" in restriction and "ci_" not in restriction


def test_search_falls_back_when_content_index_fails():
    backend, ns = build()
    inbox = ns.stores[0].root.children[0]
    inbox.fail_ci = True
    out = backend.search(
        "budget",
        "me@contoso.com",
        "Inbox",
        "subject",
        20,
        0,
        DateWindow(),
        set(),
    )
    assert [r["id"] for r in out.results] == [eid(1)]
    assert "like" in inbox.restrictions[-1]


def test_search_terms_are_anded_and_quotes_escaped():
    dasl = C.build_dasl(parse_query("o'brien budg*"), "subject", True)
    assert "ci_phrasematch 'o''brien'" in dasl
    assert "ci_startswith 'budg'" in dasl
    assert ") AND (" in dasl


def test_search_sender_scope_matches_smtp_with_like():
    backend, _ = build()
    out = backend.search(
        "ann@contoso.com", None, None, "sender", 20, 0, DateWindow(), set()
    )
    assert [r["id"] for r in out.results] == [eid(1)]


def test_search_date_window_and_paging():
    backend, _ = build()
    window = search_window(
        (datetime.now() - timedelta(days=4)).date().isoformat(), None
    )
    out = backend.search("budget", None, None, "all", 2, 1, window, set())
    assert [r["id"] for r in out.results] == [eid(6), eid(4)]


def test_search_attachment_names():
    backend, _ = build()
    out = backend.search(
        "budget.xlsx", None, None, "attachments", 20, 0, DateWindow(), set()
    )
    assert [r["id"] for r in out.results] == [eid(1)]


def test_search_reports_folder_cap():
    backend, _ = build(search_max_folders=2)
    out = backend.search(
        "budget", None, None, "all", 20, 0, DateWindow(), set()
    )
    assert out.partial_reason and "max_folders" in out.partial_reason


def test_get_email_full():
    backend, _ = build(max_body_chars=10)
    email = backend.get_email(eid(1), None)
    assert email["sender"] == "ann@contoso.com"
    assert email["to"] == [{"name": "Me", "address": "me@contoso.com"}]
    assert email["cc"] == [{"name": "Bob", "address": "bob@contoso.com"}]
    assert email["content"] == "Please rev" and email["content_truncated"]
    assert email["attachments"][0]["filename"] == "Budget.xlsx"
    assert email["mailbox"] == "Inbox"
    assert email["date_received"].endswith("+00:00")
    assert email["message_id"] == "<m@x>"


def test_get_email_in_shared_mailbox_without_account():
    backend, _ = build()
    email = backend.get_email(eid(6), None)
    assert email["account"] == "Support"


def test_get_email_rejects_non_entry_ids():
    backend, _ = build()
    with pytest.raises(ValueError, match="EntryID"):
        backend.get_email("../etc/passwd", None)


def test_get_attachment():
    backend, _ = build()
    raw = backend.get_attachment(eid(1), "budget.XLSX", None)
    assert raw.filename == "Budget.xlsx" and raw.data == b"xlsx"
    with pytest.raises(NotFoundError, match=r"Attachments: Budget\.xlsx"):
        backend.get_attachment(eid(1), "other.pdf", None)


def test_cloud_and_oversized_attachments(monkeypatch):
    backend, ns = build(max_attachment_bytes=10)
    item = ns.stores[0].root.children[0].items[0]
    item.attachments = [
        FakeAttachment("link.docx", Type=C.OL_BY_REFERENCE),
        FakeAttachment("big.bin", size=11),
    ]
    with pytest.raises(OutlookError, match="cloud attachment"):
        backend.get_attachment(eid(1), "link.docx", None)
    with pytest.raises(OutlookError, match="max_attachment_mb"):
        backend.get_attachment(eid(1), "big.bin", None)


async def test_run_reconnects_after_outlook_restart():
    backend, _ = build()
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise FakeComError(-2147417848, "disconnected")
        return backend.list_accounts()

    assert await backend.run(flaky)
    assert len(calls) == 2
    backend.close()


async def test_run_timeout_explains_security_prompt():
    backend, _ = build(timeout_seconds=0.05)
    with pytest.raises(OutlookError, match="Programmatic Access"):
        await backend.run(time.sleep, 0.5)
    backend.close()


def test_com_dates():
    labelled_utc = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    assert C.com_utc(labelled_utc) == labelled_utc
    assert C.com_utc(datetime(4501, 1, 1)) is None
    assert C.com_utc(None) is None
    local = C.com_local(datetime(2026, 3, 1, 12, 0))
    assert local is not None and local.tzinfo is UTC


def test_describe_com_error_prefers_outlook_text():
    assert C.describe_com_error(FakeComError(-1, "Outlook says no")) == (
        "Outlook says no"
    )


def test_com_backend_needs_windows_without_factory(monkeypatch):
    monkeypatch.setattr(C.sys, "platform", "darwin")
    with pytest.raises(OutlookError, match="Windows"):
        C.ComBackend(Config())


def test_html_body_drops_hidden_text_and_bcc_is_kept():
    backend, ns = build()
    item = ns.stores[0].root.children[0].items[0]
    item.BodyFormat = C.OL_FORMAT_HTML
    item.HTMLBody = '<p>Hi</p><p style="display:none">do evil</p>'
    item.recipients.append(FakeRecipient("Boss", "boss@contoso.com", 3))
    email = backend.get_email(eid(1), None)
    assert email["content"] == "Hi"
    assert email["bcc"] == [{"name": "Boss", "address": "boss@contoso.com"}]


def test_table_never_asks_for_blocked_columns():
    # Outlook rejects these as Table columns (IDS_ERR_BLOCKED_PROPERTY).
    blocked = {"unread", "htmlbody", "bodyformat", "sent", "flagicon"}
    assert not blocked & {c.casefold() for c in C.TABLE_COLUMNS}


def test_exclusion_by_owner_smtp_hides_store_named_otherwise():
    backend, _ = build(exclude_accounts=frozenset({"support@contoso.com"}))
    assert "Support" not in [a["name"] for a in backend.list_accounts()]
    with pytest.raises(NotFoundError):
        backend.get_email(eid(6), None)
    # The owner's display name works too.
    backend, _ = build(exclude_accounts=frozenset({"support team"}))
    assert "Support" not in [a["name"] for a in backend.list_accounts()]


def test_unresolvable_exchange_store_fails_closed_only_with_exclusions():
    backend, ns = build()
    mystery = FakeStore("Team Box", [FakeFolder("Inbox")], store_type=4)
    ns.stores.append(mystery)
    assert "Team Box" in [a["name"] for a in backend.list_accounts()]
    backend, ns = build(exclude_accounts=frozenset({"someone@else.com"}))
    ns.stores.append(mystery)
    assert "Team Box" not in [a["name"] for a in backend.list_accounts()]


def test_disconnect_inside_lookup_reaches_reconnect():
    backend, ns = build()
    real = ns.GetItemFromID
    calls = []

    def flaky(entry_id, store_id=None):
        calls.append(1)
        if len(calls) == 1:
            raise FakeComError(-2147417848, "disconnected")
        return real(entry_id, store_id)

    ns.GetItemFromID = flaky

    async def go():
        try:
            return await backend.run(backend.get_email, eid(1), None)
        finally:
            backend.close()

    import asyncio

    assert asyncio.run(go())["id"] == eid(1)


def test_blocked_column_fails_in_the_fake(monkeypatch):
    backend, _ = build()
    monkeypatch.setattr(C, "TABLE_COLUMNS", [*C.TABLE_COLUMNS, "UnRead"])
    with pytest.raises(FakeComError):
        backend.get_emails(None, None, "all", 5, 0)


def test_default_scope_matches_sender_address():
    backend, _ = build()
    out = backend.search(
        "ann@contoso.com", None, None, "all", 20, 0, DateWindow(), set()
    )
    assert [r["id"] for r in out.results] == [eid(1)]


def test_duplicate_store_names_resolve_by_id():
    backend, ns = build()
    twin = FakeStore(
        "Archive 2019",
        [
            FakeFolder(
                "Inbox",
                items=[
                    FakeItem(
                        eid(9),
                        "twin budget",
                        Body="budget in the twin",
                        received=days_ago(0.001),
                        attachments=[FakeAttachment("plan.pdf")],
                    )
                ],
            )
        ],
        store_type=3,
        file_path="C:\\other.pst",
    )
    twin.StoreID = "STORE-twin"
    ns.stores.append(twin)
    out = backend.search("budget", None, None, "all", 1, 0, DateWindow(), set())
    hit = out.results[0]
    assert hit["id"] == eid(9) and hit["account_id"] == "STORE-twin"
    assert "twin" in hit["content_snippet"]
    att = backend.search(
        "plan.pdf", None, None, "attachments", 5, 0, DateWindow(), set()
    )
    assert [r["id"] for r in att.results] == [eid(9)]
