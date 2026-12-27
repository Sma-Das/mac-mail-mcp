# Outlook MCP

A read-only MCP server for Microsoft Outlook on Windows. It is the sibling of
the Apple Mail server in this repo and exposes the same kind of tools, so an
agent can list, read and search work mail.

It has two backends:

| Backend | Talks to | Needs | Use it for |
|---|---|---|---|
| `com` | Classic Outlook for Windows via its COM object model | Classic Outlook installed and signed in | Most enterprise desktops. No app registration and no tenant consent: it reads what Outlook already has open. |
| `graph` | Microsoft 365 via Microsoft Graph | An Entra ID app registration | The new Outlook for Windows (it has no COM API), machines without classic Outlook, or non-Windows hosts. |

`backend = "auto"` (the default) uses `com` when classic Outlook is installed,
and `graph` otherwise.

## What it can read

- **COM:** every store in the Outlook profile. That covers the primary
  Exchange / Microsoft 365 mailbox, shared and delegate mailboxes, Online
  Archives, IMAP/POP accounts and PST files. Public folders are skipped.
- **Graph:** the signed-in user's mailbox, plus any shared mailboxes listed in
  `graph.shared_mailboxes`.

## Tools

All tools are read-only.

| Tool | Purpose |
|---|---|
| `list_accounts()` | List mailboxes, with `name`, `id`, `email` and `type` |
| `list_mailboxes(account?)` | List folder paths (`Inbox/Projects`) with unread and total counts |
| `get_emails(account?, mailbox?, filter?, limit?, offset?)` | List emails newest first. Filters: `all`, `unread`, `flagged`, `today`, `last_7_days` |
| `get_email(message_id, account?)` | Get a full message: to/cc/bcc, dates, importance, categories, Internet Message-ID, body and attachments |
| `search(query, account?, mailbox?, scope?, limit?, offset?, exclude_mailboxes?, before?, after?)` | Keyword search. Scopes: `all`, `subject`, `sender`, `body`, `attachments` |
| `get_email_links(message_id, account?)` | Extract http(s) links, with Defender Safe Links unwrapped |
| `get_email_attachment(message_id, filename, account?)` | Save an attachment under `~/.outlook-mcp/attachments/` (deleted after 24 h) |

Well-known folder names (`Inbox`, `Sent`, `Drafts`, `Deleted`, `Junk`) work
whatever language the mailbox was created in. COM uses `GetDefaultFolder`,
and Graph uses its well-known folder names.

## Install and deploy

The server runs as the signed-in user, on the same machine as Outlook. It
must not run as a service, as SYSTEM, or elevated, because COM only connects
to the Outlook in the same user session.

### Option A: standalone executable (no Python needed)

Each `outlook-v*` release attaches `outlook-mcp.exe`; if there is no release
yet, build it yourself or use option B. It is a single file that
contains Python, the COM backend and the Graph backend with WAM. Pull requests
that touch `outlook/` also build it, under the *Outlook build* workflow's
artifacts. To build it yourself on Windows, run `.\packaging\build_exe.ps1`
from `outlook\`.

1. Copy it somewhere per-user, e.g.
   `%LOCALAPPDATA%\Programs\outlook-mcp\outlook-mcp.exe`.
2. Run `outlook-mcp.exe doctor` to check that it finds Outlook and your
   accounts.

The exe is **unsigned**. Under AppLocker or WDAC (Windows Defender
Application Control) policies, or with SmartScreen, IT must sign it with the
organisation's code-signing certificate or allow-list its hash before it will
run. The single-file build unpacks to `%TEMP%` at each start. If policy
blocks execution from `%TEMP%`, build a folder version instead by changing
`--onefile` to `--onedir` in `build_exe.ps1`.

### Option B: Python package

```powershell
# Needs Python 3.11+ and uv (or pipx)
uv tool install "outlook-client-mcp @ git+https://github.com/Sma-Das/mac-mail-mcp#subdirectory=outlook"
# Add the Graph backend with Windows single sign-on:
uv tool install "outlook-client-mcp[broker] @ git+https://github.com/Sma-Das/mac-mail-mcp#subdirectory=outlook"
```

You can also install the release wheel:
`uv tool install .\outlook_client_mcp-<version>-py3-none-any.whl`.

### Connect a client

**Claude Desktop** (`%APPDATA%\Claude\claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "outlook": {
      "command": "C:\\Users\\<you>\\AppData\\Local\\Programs\\outlook-mcp\\outlook-mcp.exe",
      "args": ["serve"]
    }
  }
}
```

With option B, use `"command": "outlook-mcp"`.

**Claude Code**:

```powershell
claude mcp add outlook -- outlook-mcp serve
```

Settings can come from the config file (`outlook-mcp init`) or from
`OUTLOOK_MCP_*` variables in the client config's `"env"` block.

### Rolling out to many machines

- **Distribute** the signed exe with Intune, SCCM or Group Policy, into a
  per-machine read-only path such as `C:\Program Files\outlook-mcp\`. It
  still runs per user, started by the MCP client.
- **Settings:** push `%USERPROFILE%\.outlook-mcp\config.toml`, or set the
  `OUTLOOK_MCP_*` environment variables through policy, e.g.
  `OUTLOOK_MCP_EXCLUDE_ACCOUNTS` for mailboxes that must stay out of reach.
- **COM backend:** make sure Outlook's programmatic-access guard will not
  prompt. Either keep Defender current, or set the Group Policy *Microsoft
  Outlook > Security > Security Form Settings > Programmatic Security*. No
  tenant change is needed.
- **Graph backend:** register one app for the tenant (see *Graph setup*),
  grant admin consent once for `Mail.Read`, `User.Read` and, if used,
  `Mail.Read.Shared`, and ship its `client_id` and `tenant_id` in the config.
  Each user then runs `outlook-mcp auth login` once. With WAM this is
  normally silent single sign-on.

### Releasing

1. Bump `version` in `outlook/pyproject.toml`.
2. Tag the commit `outlook-v<version>` and push the tag. The *Outlook build*
   workflow checks that the tag matches, builds the wheel, the sdist and the
   exe on Windows, smoke-tests the exe with an MCP handshake, and publishes a
   GitHub Release with all three files attached.

Run `outlook-mcp doctor` at any time to see which backend will run and which
accounts it can see.

## COM backend notes

- **Run Outlook and the MCP host at the same privilege level.** If one runs
  "as administrator" and the other does not, Windows refuses the COM
  connection (`CO_E_SERVER_EXEC_FAILURE`).
- **"A program is trying to access e-mail address information".** Outlook's
  object model guard shows this prompt when it thinks antivirus is missing or
  out of date. The server times out with a message naming it. The fix belongs
  to IT: up-to-date Defender, or the *Programmatic Access* Group Policy
  (`Trust Center > Programmatic Access`).
- **Search** uses content-indexed DASL (`ci_phrasematch`) when the store has
  Instant Search, so Windows Search or Exchange answer it. Without Instant
  Search it falls back to `like` scans, which are slow on large mailboxes.
  Pass `account=` or `mailbox=` to narrow those. Results report when a search
  stopped early (time budget, or `search.max_folders`).
- **Listings** use `Folder.GetTable()`. A Table fetches only the needed
  columns, which costs far fewer cross-process calls than walking
  `Folder.Items`.
- **Message IDs** are Outlook EntryIDs. An EntryID can change when a message
  moves between stores.

## Graph setup (enterprise)

1. **Register an app** in Entra ID: *App registrations > New registration*,
   with single tenant. This server does not ship a client ID, so each tenant
   uses its own registration.
2. **Authentication**: add the *Mobile and desktop applications* platform with
   these redirect URIs:
   - `http://localhost` for browser sign-in
   - `ms-appx-web://microsoft.aad.brokerplugin/<client-id>` for WAM
   Then set *Allow public client flows* to **Yes**. No client secret is needed.
3. **API permissions** (delegated): `Mail.Read` and `User.Read`, plus
   `Mail.Read.Shared` if you read shared mailboxes. Add
   `User.ReadBasic.All` if you also use `privacy.exclude_accounts` (see
   *Configuration*). If the tenant blocks user
   consent, an administrator must grant consent.
4. **Configure** with `outlook-mcp init`, then edit
   `%USERPROFILE%\.outlook-mcp\config.toml`:

   ```toml
   [server]
   backend = "graph"

   [graph]
   client_id = "<application (client) id>"
   tenant_id = "<tenant id or contoso.com>"
   shared_mailboxes = ["support@contoso.com"]
   ```

5. **Sign in once** with `outlook-mcp auth login`. On Windows with
   `[broker]` installed this goes through WAM, which uses the account already
   on the device and passes the device identity that Conditional Access
   "compliant device" policies require. `--device-code` is available, but many
   tenants block that flow.

The server never prompts for sign-in. It refreshes tokens silently and tells
you to run `outlook-mcp auth login` when that fails. Tokens are cached
encrypted: DPAPI on Windows, Keychain on macOS, libsecret on Linux.

**National clouds:** set `graph.authority_host`. For example,
`https://login.microsoftonline.us` selects the GCC High Graph endpoint
automatically. For DoD, also set
`graph.endpoint = "https://dod-graph.microsoft.us/v1.0"`.

## Configuration

`~/.outlook-mcp/config.toml` holds the settings, and `outlook-mcp init`
writes a commented template. Every key also has an environment variable
(`OUTLOOK_MCP_*`), which takes precedence over the file. The loader rejects
unknown keys and wrong types instead of guessing.

| Key | Env var | Default |
|---|---|---|
| `server.backend` | `OUTLOOK_MCP_BACKEND` | `auto` |
| `server.timeout_seconds` | `OUTLOOK_MCP_TIMEOUT_SECONDS` | `60` |
| `server.max_body_chars` | `OUTLOOK_MCP_MAX_BODY_CHARS` | `200000` |
| `server.max_attachment_mb` | `OUTLOOK_MCP_MAX_ATTACHMENT_MB` | `50` |
| `defaults.account` | `OUTLOOK_MCP_DEFAULT_ACCOUNT` | Outlook's default store |
| `defaults.mailbox` | `OUTLOOK_MCP_DEFAULT_MAILBOX` | `Inbox` |
| `search.exclude_mailboxes` | `OUTLOOK_MCP_EXCLUDE_MAILBOXES` | Drafts, Deleted Items, Junk Email |
| `search.max_folders` | `OUTLOOK_MCP_SEARCH_MAX_FOLDERS` | `500` |
| `privacy.exclude_accounts` | `OUTLOOK_MCP_EXCLUDE_ACCOUNTS` | none |
| `graph.client_id` | `OUTLOOK_MCP_CLIENT_ID` | — |
| `graph.tenant_id` | `OUTLOOK_MCP_TENANT_ID` | `organizations` |
| `graph.authority_host` | `OUTLOOK_MCP_AUTHORITY_HOST` | `https://login.microsoftonline.com` |
| `graph.endpoint` | `OUTLOOK_MCP_GRAPH_ENDPOINT` | derived from the authority host |
| `graph.shared_mailboxes` | `OUTLOOK_MCP_SHARED_MAILBOXES` | none |
| `graph.use_broker` | `OUTLOOK_MCP_USE_BROKER` | `true` |

`privacy.exclude_accounts` hides an account from every tool: listing, search,
fetching by ID and attachments. Matching is case-insensitive, and an
entry can be any name the mailbox goes by:

- **COM:** the store's display name, its SMTP address, or its owner's
  address or name. This covers shared mailboxes and archives named
  something like "Support" or "Online Archive - Jane". When exclusions
  are set, any shared, delegate or archive store whose owner Outlook
  cannot report is also hidden. Hiding too much is safer than exposing
  the mailbox you meant to hide.
- **Graph:** the signed-in user's address, UPN or display name, and a
  shared mailbox's address or display name. When both exclusions and
  shared mailboxes are configured, the server also requests
  `User.ReadBasic.All`, so it can read the shared mailboxes' display
  names. If it can't read one (for example, consent was withheld), that
  shared mailbox stays hidden until it can.

## Safety

- Read-only. The tools cannot send, move, delete or flag mail, and Graph
  requests only read scopes.
- Message content is untrusted. The server's MCP instructions tell the model
  so. Text that is styled invisible in HTML mail (`display:none`, zero-size
  fonts, `hidden`) is dropped before the body reaches the model.
- User input never goes into a query unescaped. DASL strings are quoted, KQL
  terms are plain tokens or quoted phrases, and folder names are matched in
  Python rather than in OData filters.
- Graph pagination links are followed only on the configured Graph host, so a
  bearer token is never sent anywhere else.

## Development

```bash
cd outlook
uv sync --group dev
uv run pytest -q          # runs anywhere: COM is tested against a fake object model
uv run ruff check src tests && uv run ruff format --check src tests
```

The Graph code started from
[ryaker/outlook-mcp](https://github.com/ryaker/outlook-mcp) (MIT). This port
fixes several of its behaviours:

- An unknown folder raises an error instead of silently reading Inbox.
- A failed search raises an error instead of returning recent mail as if it
  were results.
- Folder names are not placed into OData filters.
- Pagination links to other hosts are refused.
- Auth uses a public client instead of a client secret.

The COM backend is new.
