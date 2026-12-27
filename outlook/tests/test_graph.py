from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

import httpx
import pytest

from outlook_mcp.backends.base import (
    AuthRequiredError,
    DateWindow,
    NotFoundError,
    OutlookError,
)
from outlook_mcp.backends.graph import GraphBackend, build_kql
from outlook_mcp.backends.graph_auth import GraphAuth, scopes_for
from outlook_mcp.config import Config, GraphConfig
from outlook_mcp.text import parse_query

API = "https://graph.microsoft.com/v1.0"


class FakeAuth:
    def __init__(self) -> None:
        self.refreshes = 0
        self.key = "user-a"

    def account_key(self) -> str:
        return self.key

    def token(self, force_refresh: bool = False) -> str:
        if force_refresh:
            self.refreshes += 1
        return f"tok{self.refreshes}"


def msg(i: int, folder: str = "inbox-id", days: float = 0, **extra) -> dict:
    when = datetime.now(UTC) - timedelta(days=days)
    return {
        "id": f"AAMk{i}=",
        "subject": f"Subject {i}",
        "from": {"emailAddress": {"name": f"N{i}", "address": f"u{i}@x.com"}},
        "receivedDateTime": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "isRead": i % 2 == 0,
        "flag": {"flagStatus": "flagged" if i == 3 else "notFlagged"},
        "hasAttachments": False,
        "parentFolderId": folder,
        "bodyPreview": f"preview budget {i}",
        **extra,
    }


FOLDERS = {
    "me/mailFolders": [
        {
            "id": "inbox-id",
            "displayName": "Inbox",
            "childFolderCount": 1,
            "unreadItemCount": 2,
            "totalItemCount": 9,
        },
        {
            "id": "deleted-id",
            "displayName": "Deleted Items",
            "childFolderCount": 0,
        },
    ],
    "me/mailFolders/inbox-id/childFolders": [
        {
            "id": "proj-id",
            "displayName": "Projects",
            "childFolderCount": 0,
            "parentFolderId": "inbox-id",
        },
    ],
}


class Graph:
    """Routes requests to canned responses and records them."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[str, list] = {}

    def add(self, path: str, *responses) -> None:
        self.routes.setdefault(path, []).extend(responses)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = unquote(request.url.path).removeprefix("/v1.0/")
        if self.routes.get(path):
            queue = self.routes[path]
            resp = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(resp, httpx.Response):
                return resp
            return httpx.Response(200, json=resp)
        if path == "me":
            return httpx.Response(
                200,
                json={
                    "mail": "me@contoso.com",
                    "userPrincipalName": "me@contoso.com",
                },
            )
        if path in FOLDERS:
            return httpx.Response(200, json={"value": FOLDERS[path]})
        if path == "me/mailFolders/inbox":
            return httpx.Response(200, json={"id": "inbox-id"})
        return httpx.Response(
            404, json={"error": {"code": "ErrorItemNotFound", "message": "nf"}}
        )


def make(routes: Graph, **kwargs) -> tuple[GraphBackend, FakeAuth, list]:
    gcfg = kwargs.pop("graph", GraphConfig(client_id="cid"))
    auth = FakeAuth()
    sleeps: list[float] = []
    backend = GraphBackend(
        Config(graph=gcfg, **kwargs),
        auth=auth,  # type: ignore[arg-type]
        transport=httpx.MockTransport(routes),
        sleep=sleeps.append,
    )
    return backend, auth, sleeps


def test_accounts_include_shared_and_respect_exclusions():
    graph = Graph()
    graph.add("users/support@contoso.com", {"displayName": "Support"})
    graph.add("users/hr@contoso.com", {"displayName": "HR"})
    backend, _, _ = make(
        graph,
        graph=GraphConfig(
            client_id="c",
            shared_mailboxes=("support@contoso.com", "hr@contoso.com"),
        ),
        exclude_accounts=frozenset({"hr@contoso.com"}),
    )
    assert [(a["name"], a["type"]) for a in backend.list_accounts()] == [
        ("me@contoso.com", "graph-primary"),
        ("support@contoso.com", "graph-shared"),
    ]


def test_folder_tree_is_recursive_and_paged():
    graph = Graph()
    graph.add(
        "me/mailFolders",
        {
            "value": FOLDERS["me/mailFolders"][:1],
            "@odata.nextLink": f"{API}/me/mailFolders?page=2",
        },
        {"value": FOLDERS["me/mailFolders"][1:]},
    )
    backend, _, _ = make(graph)
    names = [m["name"] for m in backend.list_mailboxes(None)]
    assert names == ["Inbox", "Deleted Items", "Inbox/Projects"]


def test_next_link_to_other_host_is_refused():
    graph = Graph()
    graph.add(
        "me/mailFolders",
        {"value": [], "@odata.nextLink": "https://evil.example/x"},
    )
    backend, _, _ = make(graph)
    with pytest.raises(OutlookError, match="another host"):
        backend.list_mailboxes(None)


def test_get_emails_filter_leads_with_orderby_property():
    graph = Graph()
    graph.add("me/mailFolders/inbox-id/messages", {"value": [msg(1)]})
    backend, _, _ = make(graph)
    rows = backend.get_emails(None, "Inbox", "unread", 10, 5)
    assert rows[0]["mailbox"] == "Inbox" and rows[0]["sender"] == "u1@x.com"
    params = graph.requests[-1].url.params
    assert params["$filter"].startswith("receivedDateTime ge ")
    assert params["$filter"].endswith(" and isRead eq false")
    assert params["$skip"] == "5" and params["$top"] == "10"
    prefer = graph.requests[-1].headers["Prefer"]
    assert 'IdType="ImmutableId"' in prefer


def test_unknown_folder_is_an_error_not_inbox():
    backend, _, _ = make(Graph())
    with pytest.raises(NotFoundError, match="Nope"):
        backend.get_emails(None, "Nope", "all", 10, 0)


def test_nested_path_through_well_known_folder():
    graph = Graph()
    graph.add("me/mailFolders/proj-id/messages", {"value": [msg(9, "proj-id")]})
    backend, _, _ = make(graph)
    rows = backend.get_emails(None, "inbox/projects", "all", 10, 0)
    assert rows[0]["mailbox"] == "Inbox/Projects"


def test_kql_quotes_anything_that_could_be_syntax():
    kql = build_kql(parse_query('budget "q1 plan" meet* OR x:y'), "subject")
    assert kql == (
        'subject:budget AND subject:\\"q1 plan\\" AND subject:meet* '
        'AND subject:\\"OR\\" AND subject:\\"x:y\\"'
    )
    # A stray quote or backslash cannot close the $search string.
    assert '"' not in build_kql(parse_query('a\\" OR b'), "all").replace(
        '\\"', ""
    )


def test_search_excludes_folders_and_applies_window():
    graph = Graph()
    graph.add(
        "me/messages",
        {"value": [msg(1, days=1), msg(2, "deleted-id"), msg(3, days=40)]},
    )
    backend, _, _ = make(graph)
    window = DateWindow(after=datetime.now(UTC) - timedelta(days=7))
    out = backend.search(
        "budget", None, None, "all", 10, 0, window, {"deleted items"}
    )
    assert [r["id"] for r in out.results] == ["AAMk1="]
    assert out.results[0]["content_snippet"].startswith("preview budget")
    search = next(
        r.url.params["$search"]
        for r in graph.requests
        if "$search" in r.url.params
    )
    assert search.startswith('"budget AND received>=') and search.endswith('"')
    day = (window.after - timedelta(days=1)).strftime("%m/%d/%Y")
    assert f"received>={day}" in search


def test_throttling_honours_retry_after():
    graph = Graph()
    graph.add(
        "me/mailFolders/inbox-id/messages",
        httpx.Response(429, headers={"Retry-After": "7"}),
        {"value": []},
    )
    backend, _, sleeps = make(graph)
    assert backend.get_emails(None, None, "all", 5, 0) == []
    assert sleeps == [7.0]


def test_401_refreshes_token_once():
    graph = Graph()
    graph.add(
        "me/mailFolders/inbox-id/messages",
        httpx.Response(
            401, json={"error": {"code": "InvalidAuthenticationToken"}}
        ),
        {"value": []},
    )
    backend, auth, _ = make(graph)
    backend.get_emails(None, None, "all", 5, 0)
    assert auth.refreshes == 1
    assert graph.requests[-1].headers["Authorization"] == "Bearer tok1"


def test_403_explains_admin_consent():
    graph = Graph()
    graph.add(
        "me/mailFolders/inbox-id/messages",
        httpx.Response(
            403, json={"error": {"code": "ErrorAccessDenied", "message": "no"}}
        ),
    )
    backend, _, _ = make(graph)
    with pytest.raises(OutlookError, match="consent"):
        backend.get_emails(None, None, "all", 5, 0)


def test_get_email_falls_through_to_shared_mailbox():
    graph = Graph()
    full = msg(
        4,
        toRecipients=[
            {"emailAddress": {"name": "Me", "address": "me@contoso.com"}}
        ],
        body={"contentType": "html", "content": "<p>Hello <b>there</b></p>"},
        internetMessageId="<id@x>",
    )
    graph.add("users/support@contoso.com/messages/AAMk4=", full)
    # Attachments come from their own (paged) endpoint, not $expand.
    graph.add(
        "users/support@contoso.com/messages/AAMk4=/attachments",
        {
            "value": [],
            "@odata.nextLink": f"{API}/users/support@contoso.com/messages/"
            "AAMk4=/attachments?page=2",
        },
        {
            "value": [
                {
                    "name": "a.pdf",
                    "contentType": "application/pdf",
                    "size": 3,
                    "isInline": False,
                }
            ]
        },
    )
    graph.add("users/support@contoso.com/mailFolders", {"value": []})
    backend, _, _ = make(
        graph,
        graph=GraphConfig(
            client_id="c", shared_mailboxes=("support@contoso.com",)
        ),
    )
    email = backend.get_email("AAMk4=", None)
    assert email["account"] == "support@contoso.com"
    assert email["content"] == "Hello\nthere"
    assert email["to"][0]["address"] == "me@contoso.com"
    assert email["attachments"][0]["filename"] == "a.pdf"


def test_get_attachment_downloads_value():
    graph = Graph()
    graph.add("me/messages/AAMk1=", {"id": "AAMk1="})
    graph.add(
        "me/messages/AAMk1=/attachments",
        {
            "value": [
                {
                    "id": "att1",
                    "name": "Report.PDF",
                    "contentType": "application/pdf",
                    "size": 4,
                },
                {
                    "id": "att2",
                    "name": "link",
                    "size": 1,
                    "@odata.type": "#microsoft.graph.referenceAttachment",
                },
            ]
        },
    )
    graph.add(
        "me/messages/AAMk1=/attachments/att1/$value",
        httpx.Response(200, content=b"%PDF"),
    )
    backend, _, _ = make(graph)
    raw = backend.get_attachment("AAMk1=", "report.pdf", None)
    assert raw.data == b"%PDF" and raw.filename == "Report.PDF"
    with pytest.raises(OutlookError, match="cloud attachment"):
        backend.get_attachment("AAMk1=", "link", None)


def test_message_id_cannot_traverse_paths():
    backend, _, _ = make(Graph())
    with pytest.raises(ValueError):
        backend.get_email("../me/mailFolders", None)


def test_scopes_for_national_cloud_and_shared():
    cfg = GraphConfig(
        client_id="c",
        endpoint="https://graph.microsoft.us/v1.0",
        shared_mailboxes=("s@x",),
    )
    assert scopes_for(cfg) == [
        "https://graph.microsoft.us/Mail.Read",
        "https://graph.microsoft.us/User.Read",
        "https://graph.microsoft.us/Mail.Read.Shared",
    ]
    assert scopes_for(GraphConfig(client_id="c")) == ["Mail.Read", "User.Read"]


class FakeMsal:
    def __init__(self, accounts, result=None) -> None:
        self._accounts = accounts
        self._result = result

    def get_accounts(self):
        return self._accounts

    def acquire_token_silent(self, scopes, account, force_refresh=False):
        return self._result


def test_auth_requires_login_and_never_prompts():
    auth = GraphAuth(GraphConfig(client_id="c"), app=FakeMsal([]))
    with pytest.raises(AuthRequiredError, match="auth login"):
        auth.token()
    expired = GraphAuth(
        GraphConfig(client_id="c"),
        app=FakeMsal(
            [{"username": "u"}],
            {
                "error": "invalid_grant",
                "error_description": "AADSTS70043: expired\ntrace",
            },
        ),
    )
    with pytest.raises(AuthRequiredError, match="AADSTS70043"):
        expired.token()
    ok = GraphAuth(
        GraphConfig(client_id="c"),
        app=FakeMsal([{"username": "u"}], {"access_token": "t"}),
    )
    assert ok.token() == "t"


def test_auth_needs_client_id():
    with pytest.raises(OutlookError, match="OUTLOOK_MCP_CLIENT_ID"):
        GraphAuth(GraphConfig())


def test_tenant_authority():
    assert GraphConfig(client_id="c", tenant_id="contoso.com").authority == (
        "https://login.microsoftonline.com/contoso.com"
    )
    assert json.dumps(scopes_for(GraphConfig(client_id="c")))


def test_primary_hidden_by_display_name():
    graph = Graph()
    graph.add("me", {"mail": "jane@contoso.com", "displayName": "Jane Doe"})
    backend, _, _ = make(graph, exclude_accounts=frozenset({"jane doe"}))
    assert backend.list_accounts() == []


def test_shared_mailbox_hidden_by_resolved_display_name():
    graph = Graph()
    graph.add(
        "users/support@contoso.com",
        {"displayName": "Support Desk", "mail": "support@contoso.com"},
    )
    backend, _, _ = make(
        graph,
        graph=GraphConfig(
            client_id="c", shared_mailboxes=("support@contoso.com",)
        ),
        exclude_accounts=frozenset({"support desk"}),
    )
    assert [a["name"] for a in backend.list_accounts()] == ["me@contoso.com"]


def test_kql_minus_and_plus_stay_literal():
    kql = build_kql(parse_query("budget -secret +x"), "all")
    assert kql == 'budget AND \\"-secret\\" AND \\"+x\\"'


def test_long_retry_after_is_returned_not_shortened():
    graph = Graph()
    graph.add(
        "me/mailFolders/inbox-id/messages",
        httpx.Response(429, headers={"Retry-After": "120"}),
    )
    backend, _, sleeps = make(graph)
    with pytest.raises(OutlookError, match="retry in 120 seconds"):
        backend.get_emails(None, None, "all", 5, 0)
    assert sleeps == []


def test_search_orders_by_received_beyond_the_first_hit():
    # $search orders by sent time; a late-delivered message is last in
    # Graph's order but newest by received time.
    graph = Graph()
    graph.add(
        "me/messages",
        {"value": [msg(1, days=1), msg(2, days=2), msg(3, days=0)]},
    )
    backend, _, _ = make(graph)
    out = backend.search("budget", None, None, "all", 1, 0, DateWindow(), set())
    assert [r["id"] for r in out.results] == ["AAMk3="]


def test_search_reports_page_cap():
    graph = Graph()
    page = {
        "value": [msg(1, "deleted-id")],
        "@odata.nextLink": f"{API}/me/messages?page=next",
    }
    graph.add("me/messages", page)
    backend, _, _ = make(graph)
    out = backend.search(
        "budget", None, None, "all", 5, 0, DateWindow(), {"deleted items"}
    )
    assert out.results == []
    assert out.partial_reason and "at most 1000" in out.partial_reason


def test_listing_fills_short_pages_via_next_link():
    graph = Graph()
    graph.add(
        "me/mailFolders/inbox-id/messages",
        {
            "value": [msg(1)],
            "@odata.nextLink": f"{API}/me/mailFolders/"
            "inbox-id/messages?$skiptoken=abc",
        },
        {"value": [msg(2), msg(3)]},
    )
    backend, _, _ = make(graph)
    rows = backend.get_emails(None, None, "all", 2, 0)
    assert [r["id"] for r in rows] == ["AAMk1=", "AAMk2="]
    assert "skiptoken" in str(graph.requests[-1].url)


@pytest.mark.parametrize("bad", ["..", ".", "a/b", "a?b", "a%2fb"])
def test_message_id_shapes_that_could_change_the_path(bad):
    backend, _, _ = make(Graph())
    with pytest.raises(ValueError):
        backend.get_email_html(bad, None)


def test_auth_uses_the_account_chosen_at_login(tmp_path):
    cfg = GraphConfig(client_id="c", token_cache=tmp_path / "cache.bin")
    a = {"username": "a@x", "home_account_id": "oa.t"}
    b = {"username": "b@x", "home_account_id": "ob.t"}

    class TwoAccounts(FakeMsal):
        def acquire_token_silent(self, scopes, account, force_refresh=False):
            return {"access_token": account["username"]}

        def acquire_token_interactive(self, scopes, **kwargs):
            return {
                "access_token": "t",
                "id_token_claims": {
                    "oid": "ob",
                    "tid": "t",
                    "preferred_username": "b@x",
                },
            }

    auth = GraphAuth(cfg, app=TwoAccounts([a, b]))
    with pytest.raises(AuthRequiredError, match="Several"):
        auth.token()
    assert auth.login() == "b@x"
    assert auth.token() == "b@x"


def test_shared_mailbox_hidden_when_identity_lookup_fails():
    # No users/{upn} route: the profile read is denied (404 here).
    backend, _, _ = make(
        Graph(),
        graph=GraphConfig(
            client_id="c", shared_mailboxes=("support@contoso.com",)
        ),
        exclude_accounts=frozenset({"support desk"}),
    )
    assert [a["name"] for a in backend.list_accounts()] == ["me@contoso.com"]
    with pytest.raises(NotFoundError):
        backend.list_mailboxes("support@contoso.com")


def test_profile_scope_requested_only_when_exclusions_need_it():
    shared = GraphConfig(client_id="c", shared_mailboxes=("s@x",))
    assert "User.ReadBasic.All" not in scopes_for(shared)
    assert "User.ReadBasic.All" in scopes_for(shared, read_profiles=True)


def test_account_switch_drops_cached_identity():
    graph = Graph()
    graph.add(
        "me",
        {"mail": "a@contoso.com"},
        {"mail": "b@contoso.com", "displayName": "Bee"},
    )
    backend, auth, _ = make(graph, exclude_accounts=frozenset({"bee"}))
    assert [a["name"] for a in backend.list_accounts()] == ["a@contoso.com"]
    auth.key = "user-b"  # `outlook-mcp auth login` as B while serving
    assert backend.list_accounts() == []


def test_account_switch_mid_request_is_refused():
    graph = Graph()
    backend, auth, _ = make(graph)
    backend.list_accounts()

    def switch(force_refresh=False):
        auth.key = "user-b"
        return "tok"

    auth.token = switch  # type: ignore[method-assign]
    with pytest.raises(OutlookError, match="account changed"):
        backend._request("me/mailFolders")


def test_search_reads_all_pages_before_sorting():
    graph = Graph()
    graph.add(
        "me/messages",
        {
            "value": [msg(1, days=1)],
            "@odata.nextLink": f"{API}/me/messages?p=2",
        },
        {"value": [msg(2, days=0)]},
    )
    backend, _, _ = make(graph)
    out = backend.search("budget", None, None, "all", 1, 0, DateWindow(), set())
    assert [r["id"] for r in out.results] == ["AAMk2="]
    assert out.partial_reason is None
    assert out.results[0]["account_id"] == "me@contoso.com"


def test_login_remembers_msal_home_id_for_guests(tmp_path):
    cfg = GraphConfig(client_id="c", token_cache=tmp_path / "cache.bin")
    # A guest: MSAL's home id (home tenant) differs from oid.tid.
    guest = {
        "username": "g@home.com",
        "home_account_id": "homeuid.hometid",
        "local_account_id": "guestoid",
        "realm": "resourcetid",
    }
    other = {
        "username": "o@x",
        "home_account_id": "o.t",
        "local_account_id": "o",
        "realm": "t",
    }

    class Msal(FakeMsal):
        def acquire_token_silent(self, scopes, account, force_refresh=False):
            return {"access_token": account["username"]}

        def acquire_token_interactive(self, scopes, **kwargs):
            return {
                "access_token": "t",
                "id_token_claims": {
                    "oid": "guestoid",
                    "tid": "resourcetid",
                    "preferred_username": "g@home.com",
                },
            }

    auth = GraphAuth(cfg, app=Msal([other, guest]))
    auth.login()
    assert auth.token() == "g@home.com"
