# Apple Mail MCP

macOS MCP server + CLI over Apple Mail. Fork of
[imdinu/apple-mail-mcp](https://github.com/imdinu/apple-mail-mcp). Disk-first
(.emlx), Envelope Index SQL, own FTS5 index, batch JXA as fallback.

`outlook/` = separate project (Windows, COM + Graph). `deploy/` + `Dockerfile`
= optional Postgres backend, `src/apple_mail_mcp/remote/`.

Agent-maintained: terse, jargon-dense comments stating only what the code
can't. No comment that restates a name.

## Map

```
src/apple_mail_mcp/
├── cli.py              cyclopts commands; serve = lock → sync → watch
├── server.py           8 core tools, index://status, account gating
├── triage.py           triage_inbox, get_emails_batch, get_thread
├── triage_core.py      scoring / paging / threads, shared with the backend
├── config.py           CONFIG_SCHEMA, CONFIG_TEMPLATE, getters
├── onboard.py          `setup`: TCC checks → index → client registration
├── choices.py          Literals shared by tools and CLI (import-light)
├── builders.py         *_js(): JXA script generators
├── executor.py         run_jxa, execute_with_core(_async), JXAError
├── jxa/mail_core.js    MailCore, prepended to every script
├── index/
│   ├── manager.py          IndexManager: build / sync / watch / query facade
│   ├── schema.py           schema v6, migrations, upserts, DLQ, file modes
│   ├── disk.py             .emlx parsing, store walk, attachments, links
│   ├── bulk_parse.py       multi-process parse for full builds
│   ├── sync.py             disk ↔ DB reconciliation
│   ├── watcher.py          watchfiles thread
│   ├── search.py           FTS5 queries, sanitizing
│   ├── envelope_direct.py  Mail's Envelope Index (listings, flags, triage)
│   ├── accounts.py         AccountMap name ↔ UUID, exclusion resolution
│   └── lock.py             IndexLock: cross-process single writer (#106)
└── remote/             agent.py (Mac side), protocol.py, backend/{app,db}.py
```

Docs: `docs/` (user-facing; `docs/architecture.md` for the .emlx format).
`docs/agents.md` = what other people's agents follow to install and use this;
README links its raw URL. Keep it in step with `onboard.py` exit codes / keys.
Repo is `mac-mail-mcp`; package, command and state dir stay `apple-mail-mcp`.

## Tools (11) + `index://status`

`triage_inbox`, `get_emails_batch`, `get_thread`, `list_accounts`,
`list_mailboxes`, `get_emails`, `get_email`, `search`, `get_email_links`,
`get_email_attachment`, `get_attachment` (deprecated alias).

Tool docstrings, TypedDict docstrings and CLI help are runtime-visible: they are
the product, not comments. New filter/scope: extend the Literal in `choices.py`
+ `_JXA_FILTERS` (server) + `fetch_recent_messages` (envelope). New tool:
register with `@mcp.tool(annotations=_READ_ONLY)` (tests scan that spelling); a
write tool must call `_ensure_writable()` first.

`get_email` cascade: 0 disk (index path, else located via the Envelope Index) → 1 JXA named mailbox → 2 index lookup + JXA → 3
all mailboxes (`STRATEGY3_MAX_MAILBOXES`, timeout). Same schema from all four.

## Invariants

- Mailbox names are full nested paths (`[Gmail]/Spam`, `Inbox/Clients`),
  derived only by `disk.mailbox_from_parts()` / `parse_emlx_location()`.
  Exclusions match full path, leaf, or ancestor (`is_mailbox_excluded`).
- Message ids are unique per mailbox only; key = (account, mailbox, id).
- Stored dates are UTC ISO plus `date_epoch`; date-only filters mean local
  calendar days. Envelope "today" = local midnight (matches MailCore).
- Writes use `UPSERT_EMAIL_SQL` / `upsert_email()` (never INSERT OR
  REPLACE: it orphans FTS rows). Use `RETURNING rowid`, not `lastrowid`.
- Indexing paths use `parse_emlx_strict()`; every failure reaches the DLQ
  (`failed_index_jobs`). Truncated files (`kind="truncated"`) are retryable,
  never indexed. `parse_emlx()` raises only `EmlxParseError`.
- An incomplete disk walk (`ScanErrors`) never deletes rows.
- Sync/build run on `IndexManager._writer_conn()`, not the shared conn.
- Columns after `emails.content` sit behind the body's overflow pages.
  Queries that touch many rows must be answered from an index
  (`EMAIL_INDEXES`); load rows only for the final page.
- Secondary indexes and FTS triggers change through `upgrade_storage()`
  (writer only), not a schema version, so passive instances keep working.
- `emails_au` fires only when subject, sender or content changed.
- Single writer (#106): `serve` try-locks `index.db.lock`; losers run passive
  (`index_writer = False` gates every index write) and retry each
  `lock_retry_seconds`. CLI `index`/`rebuild` block 30 s, then fail.
  Orthogonal to `read_only`, which gates JXA mail mutations.
- `setup` registers clients only once the index exists: an index-less server
  holds the writer lock and blocks the build.
- Build parallelism (`workers`) uses `spawn` and is opt-in: only guarded
  entry points (CLI, agent) may ask for more than 1.
- `messages_sent_sender` (backend) must keep the same predicate as the
  query in `_my_addresses()`.
- `accounts.json` (account names from the last run) only lets `serve` answer
  before Mail does. Never verified, never read or written with exclusions.
- `list_mailboxes` stays on JXA: the Envelope Index's unread counters do not
  match Mail's (off by over 10x for INBOX on a real store).
- JXA: always `MailCore.batchFetch()` a column, never per-message property
  reads (87x). Interpolate only through `json.dumps()`.

## Security

- **Excluded accounts (#90)** fail closed and look exactly like missing ones
  (same error, same shape, same timing path). Every new read path must gate:
  `_hidden_account()` at tool entry, `exclude_accounts` in SQL,
  `_path_in_excluded_account()` before disk reads,
  `_resolve_visible_account()` before any JXA that defaults to
  `Mail.accounts()[0]`. `resolve_excluded_account_uuids()` reuses a map
  verified earlier in the process, else raises `ExclusionUnresolvedError`;
  then `persisted_exclusions()` (UUIDs in `index_meta`, only for the same
  names) or refuse to index.
- **File reads**: only inside the Mail store, regular files, `O_NOFOLLOW`, real
  path of the opened fd re-checked (`read_mail_bytes`, `find_email_path`,
  `_find_external_attachment`).
- **Mail is untrusted**: server `instructions` + tool docstrings say so;
  `get_email_links()` returns only http(s) to public hosts; per-message
  isolation in build/sync/watcher; `json_safe()` / `sqlite_text()` on parsed
  text.
- State dir 0700, files 0600 from creation; attachment cache content-addressed
  and capped (`APPLE_MAIL_ATTACHMENT_CACHE_MB`).
- FTS queries via `sanitize_fts_query()`; SQL values always bound.

## Config

CLI flag > `APPLE_MAIL_*` env > `~/.apple-mail-mcp/config.toml` > default.
Reference: `docs/configuration.md`. A new key goes in both `CONFIG_SCHEMA` and
`CONFIG_TEMPLATE` (`test_template_passes_loader_validation` catches drift).
Invalid config = refuse to start. `exclude_mailboxes = []` means "none", unlike
omitting it (`["Drafts"]`).

## Workflow

- Python 3.11+, type hints, 80 columns.
- Trunk-based: small changes to `main`; short-lived branches for the rest,
  squash or fast-forward.
- CI (`.github/workflows/`): `lint.yml` (lint, types, tests, Postgres e2e,
  outlook), `outlook-release.yml` (tag `outlook-v*` publishes). Actions are
  pinned to commit SHAs with the version in a comment; update both together.
- Users install from the Git URL. `apple-mail-mcp` on PyPI belongs to the
  original project: never point docs or launchers at it, and don't add a PyPI
  publish step under that name.

```bash
uv run ruff check src/ tests/ && uv run ruff format --check src/ tests/
uv run ty check src/
uv run pytest -q
# Postgres e2e: APPLE_MAIL_TEST_PG_DSN=postgresql://... pytest tests/test_remote_e2e.py
(cd outlook && uv run ruff check src tests && uv run pytest -q)
```

Dependencies:

```bash
uv lock --upgrade && (cd outlook && uv lock --upgrade)
uv export --locked --all-groups --all-extras --no-emit-project --no-hashes -o /tmp/req.txt
uvx pip-audit -r /tmp/req.txt --no-deps --disable-pip
```

Performance: `benchmarks/synthetic.py` compares two revisions on a generated
store and flags any scenario whose results differ (usage in its docstring).

Tests: `tests/conftest.py` swaps HOME before importing the package and fails any
unmocked osascript call, even if production code swallows it. Never let a test
touch the real mail store. `tests/test_jxa.py` runs the generated JXA in node.

## Personal data

This repo is meant to be public. Never put real addresses, senders, account
names or UUIDs, message counts, hostnames or home paths from the local mailbox
in code, tests, docs, commit messages or PR descriptions. Use `example.com` /
`*.example` addresses and obviously fake UUIDs
(`AAAAAAAA-0000-4000-8000-000000000001`).
