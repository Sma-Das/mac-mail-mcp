"""CLI: serve (default), index maintenance, remote agent/backend, and JSON
wrappers over the MCP tools. Docstrings and ``help=`` are the --help text.

Heavy imports (server, index, remote) stay inside commands: startup time.
"""

import asyncio
import json
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, NoReturn, TypeVar

import cyclopts

from .choices import EmailFilter, SearchScope, SetupClient
from .config import get_index_path

if TYPE_CHECKING:
    from .index import IndexLock, IndexManager

T = TypeVar("T")

app = cyclopts.App(
    name="apple-mail-mcp",
    help="Fast MCP server for Apple Mail with FTS5 search index.",
)

_CLI_LOCK_TIMEOUT_SEC = 30.0


def _opt(help: str, *names: str) -> cyclopts.Parameter:
    return cyclopts.Parameter(name=names or None, help=help)


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _die(message: str, code: int = 1) -> NoReturn:
    _log(message)
    sys.exit(code)


def _format_size(size_mb: float) -> str:
    return f"{size_mb * 1024:.1f} KB" if size_mb < 1 else f"{size_mb:.1f} MB"


def _format_time(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{int(seconds // 60)}m {seconds % 60:.1f}s"


def _progress_bar(current: int, total: int, width: int = 40) -> str:
    pct = min(current / total, 1.0)
    filled = int(width * pct)
    return f"[{'=' * filled}{'-' * (width - filled)}] {pct * 100:.0f}%"


def _run_optionally_profiled(
    op: Callable[[], T], profile_path: Path | None
) -> T:
    """See docs/profiling.md."""
    if profile_path is None:
        return op()
    import cProfile

    profiler = cProfile.Profile()
    try:
        return profiler.runcall(op)
    finally:
        profiler.dump_stats(profile_path)


# ── serve ───────────────────────────────────────────────────────────────


def _index_writer_retry_loop(
    lock: "IndexLock",
    manager: "IndexManager",
    on_promote: Callable[[], None],
    interval: float,
) -> None:
    """Index-passive instances: poll the writer lock (the kernel frees it
    when the writer exits), then take over like a winning startup (#106).
    """
    while True:
        time.sleep(interval)
        if lock.try_acquire():
            manager.index_writer = True
            _log("Index writer lock acquired — promoting to writer")
            on_promote()
            return


def _retry_until_exclusions_resolve(
    manager,
    sleep=time.sleep,
    first_delay: float = 30.0,
    max_delay: float = 600.0,
) -> int:
    """Exponential backoff; the change count of the first sync that ran."""
    delay = first_delay
    while True:
        sleep(delay)
        count = manager.sync_updates()
        if manager.last_sync_blocked != "exclusions_unresolved":
            return count
        delay = min(delay * 2, max_delay)


_SYNC_BLOCKED = {
    "permission": (
        "Full Disk Access is not granted to the process running "
        "the server, so ~/Library/Mail could not be read.\n"
        "  Grant it in System Settings → Privacy & Security → "
        "Full Disk Access, then restart the server."
    ),
    "exclusions_unresolved": (
        "Account exclusions are configured but Mail.app could not be "
        "asked which accounts they refer to (Automation permission "
        "denied or Mail not responding), and no earlier resolution is "
        "saved. Sync was skipped so hidden accounts are never indexed; "
        "the server keeps retrying in the background.\n"
        "  Make sure Mail is running and allow Automation for it in "
        "System Settings → Privacy & Security → Automation."
    ),
    "missing": (
        "The Apple Mail data directory was not found. Ensure Mail "
        "has been set up and used on this Mac."
    ),
}
_sync_blocked_warned = False  # once per process: a promoted writer resyncs


def _warn_sync_blocked(reason: str) -> None:
    """A blocked sync also reports 0 changes; calling that "up to date"
    hides an index gone stale for months (#110).
    """
    global _sync_blocked_warned
    if not _sync_blocked_warned:
        _sync_blocked_warned = True
        _log(
            "Warning: index sync could not read your mail — the index is "
            "NOT up to date and search results will be stale.\n  "
            f"{_SYNC_BLOCKED[reason]}"
        )


def _sync_then_watch(manager: "IndexManager", watch: bool) -> None:
    try:
        start = time.time()
        count = manager.sync_updates()
        elapsed = _format_time(time.time() - start)
        blocked = manager.last_sync_blocked
        if blocked:
            _warn_sync_blocked(blocked)
        if blocked == "exclusions_unresolved":  # Mail may just not be up yet
            count = _retry_until_exclusions_resolve(manager)
            _log(
                f"Account exclusions resolved; background sync: {count} changes"
            )
        elif not blocked:
            _log(
                f"Background sync: {count} changes ({elapsed})"
                if count
                else f"Index up to date ({elapsed})"
            )
    except Exception as e:
        _log(f"Warning: Background sync failed: {e}")
    if not watch:
        return

    def on_update(added: int, removed: int) -> None:
        if added or removed:
            _log(f"Index updated: +{added} -{removed}")

    try:
        if manager.start_watcher(on_update=on_update):
            _log("File watcher started")
    except Exception as e:
        _log(f"Warning: File watcher failed: {e}")


def _run_serve(watch: bool = False, read_only: bool = False) -> None:
    from . import config
    from .index import IndexLock, IndexManager
    from .index.accounts import AccountMap
    from .server import _cleanup_old_attachments, mcp

    if read_only:
        config.set_read_only_mode(True)
        _log("Read-only mode enabled")
    try:
        _cleanup_old_attachments()
    except Exception:
        pass

    AccountMap.get_instance().load_snapshot()
    manager = IndexManager.get_instance()
    # Single writer (#106). Taken even with no index: opportunistic writes
    # would create the file. This frame, blocked in mcp.run(), keeps it held.
    lock = IndexLock(manager.db_path)
    manager.index_writer = lock.try_acquire()

    def sync() -> None:
        # An index may have appeared by promotion (holder was `index`).
        if manager.has_index():
            _sync_then_watch(manager, watch)

    if not manager.has_index():
        _log(  # legal, but nothing else reports it (#110)
            f"No search index found at {manager.db_path} — body search "
            "is unavailable and subject/sender searches fall back to "
            "slower live queries.\n  Run 'apple-mail-mcp index' to "
            "build it (needs Full Disk Access for your terminal)."
        )
    if manager.index_writer:
        if manager.has_index():
            threading.Thread(target=sync, daemon=True).start()
            _log("Syncing index in background...")
    else:
        interval = config.get_lock_retry_seconds()
        _log(
            "Another instance is syncing the index — running "
            f"index-passive (retrying every {interval:.0f}s)"
        )
        threading.Thread(
            target=_index_writer_retry_loop,
            args=(lock, manager, sync, interval),
            daemon=True,
        ).start()
    mcp.run(show_banner=False)  # the banner asks PyPI for updates


Watch = Annotated[
    bool,
    _opt("Watch for new emails and update index in real-time", "--watch", "-w"),
]
Verbose = Annotated[bool, _opt("Enable verbose output", "--verbose", "-v")]
ReadOnly = Annotated[
    bool, _opt("Disable write operations (v0.3.0+)", "--read-only", "-r")
]
Progress = Annotated[bool, _opt("Show progress", "--verbose", "-v")]
Profile = Annotated[
    Path | None,
    _opt(
        "Write a cProfile dump to this path for performance analysis",
        "--profile",
    ),
]
Account = Annotated[str | None, _opt("Account name", "--account", "-a")]
Mailbox = Annotated[str | None, _opt("Mailbox name", "--mailbox", "-m")]
Limit = Annotated[int, _opt("Max results", "--limit", "-n")]


@app.command
def serve(
    watch: Watch = False, verbose: Verbose = False, read_only: ReadOnly = False
) -> None:
    """
    Run the MCP server.

    This is the default command when no subcommand is specified.
    The server provides email search and access tools to MCP clients.

    At startup, the index is automatically synced with disk (fast, <5s).
    Use --watch to enable real-time index updates when emails arrive.

    Serving an existing index needs no Full Disk Access. Keeping it
    fresh does: grant FDA to the app that launches this server (your
    MCP client), otherwise the startup sync reads nothing and a
    warning is printed.
    """
    _run_serve(watch=watch, read_only=read_only)


@app.default
def default_handler(
    watch: Watch = False, verbose: Verbose = False, read_only: ReadOnly = False
) -> None:
    """Run the MCP server (default when no command specified)."""
    _run_serve(watch=watch, read_only=read_only)


# ── remote ──────────────────────────────────────────────────────────────


@app.command
def agent(
    backend: Annotated[
        str,
        _opt(
            "Backend base URL, e.g. http://backend-host:8765", "--backend", "-b"
        ),
    ],
    token_file: Annotated[
        Path | None,
        _opt(
            "File holding the agent token "
            "(default ~/.apple-mail-mcp/agent.token; or set "
            "APPLE_MAIL_AGENT_TOKEN)",
            "--token-file",
        ),
    ] = None,
    interval: Annotated[
        float, _opt("Seconds between pushes", "--interval")
    ] = 30.0,
    no_jxa: Annotated[
        bool,
        _opt(
            "Never talk to Mail.app (no account names; exclusions "
            "need an earlier JXA-resolved run)",
            "--no-jxa",
        ),
    ] = False,
    once: Annotated[bool, _opt("One sync+push, then exit", "--once")] = False,
    verbose: Annotated[
        bool, _opt("Verbose logging", "--verbose", "-v")
    ] = False,
) -> None:
    """
    Run the Mac agent for a remote backend (read-only to Mail).

    Keeps the local index current and pushes messages plus Mail's live
    read/flagged state to the backend; answers on-demand attachment and
    link requests. Needs Full Disk Access for the process running it.
    """
    import logging

    from .index import IndexLock, IndexManager
    from .remote.agent import Agent, AgentFatalError, BackendClient, read_token

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        token = read_token(token_file)
    except AgentFatalError as e:
        _die(f"Error: {e}", 2)
    manager = IndexManager.get_instance()
    lock = IndexLock(manager.db_path)
    if not lock.try_acquire():
        _die(
            "Error: another apple-mail-mcp process holds the index writer "
            "lock (a local `serve` or another agent). Stop it first."
        )
    client = BackendClient(backend, token)
    runner = Agent(client, manager=manager, use_jxa=not no_jxa)
    try:
        runner.run(interval=interval, once=once)
    except AgentFatalError as e:
        _die(f"Error: {e}", 2)
    except KeyboardInterrupt:
        pass
    finally:
        runner.stop()
        client.close()
        lock.release()


@app.command
def backend() -> None:
    """
    Run the remote backend (MCP over HTTP + agent API, Postgres-backed).

    Configured by environment: APPLE_MAIL_BACKEND_DSN,
    APPLE_MAIL_BACKEND_AGENT_TOKEN[_FILE], APPLE_MAIL_BACKEND_CLIENT_TOKEN
    [_FILE], APPLE_MAIL_BACKEND_ALLOWED_HOSTS, APPLE_MAIL_BACKEND_PORT.
    Normally run inside the Docker image (see deploy/).
    """
    from .remote.backend.app import main as backend_main

    backend_main()


# ── index maintenance ───────────────────────────────────────────────────


def _acquire_cli_index_lock(manager: "IndexManager") -> "IndexLock":
    """A server holds the lock for life, so wait briefly, then give up with
    instructions rather than race its watcher (#106).
    """
    from .index import IndexLock

    lock = IndexLock(manager.db_path)
    if lock.try_acquire():
        return lock
    _log(
        "Index locked by another process (a running server?) — "
        f"waiting up to {_CLI_LOCK_TIMEOUT_SEC:.0f}s..."
    )
    if lock.acquire(timeout=_CLI_LOCK_TIMEOUT_SEC):
        return lock
    _die(
        "✗ A running apple-mail-mcp server holds the index writer "
        "lock. Stop it and retry."
    )


def _run_build(
    build: Callable[..., int], verbose: bool, profile: Path | None
) -> str:
    """Run under progress/profiling; "N emails in T", or exit(1)."""
    from .index.bulk_parse import default_workers

    if profile:
        print(f"Profiling: writing cProfile dump to {profile}")
    start = last_report = time.time()

    def progress(current: int, total: int | None, message: str) -> None:
        nonlocal last_report
        now = time.time()
        if total or now - last_report >= 0.5:
            last_report = now
            bar = f"{_progress_bar(current, total)} " if total else ""
            print(f"\r{bar}{message}", end="", flush=True)

    try:
        count = _run_optionally_profiled(
            lambda: build(
                progress_callback=progress if verbose else None,
                # cProfile sees only this process.
                workers=1 if profile else default_workers(),
            ),
            profile,
        )
    except PermissionError as e:
        _die(
            f"\n✗ Permission denied: {e}\n\nTo fix this:\n"
            "  1. Open System Settings\n"
            "  2. Privacy & Security → Full Disk Access\n"
            "  3. Add and enable Terminal.app\n"
            "  4. Restart terminal and try again"
        )
    except FileNotFoundError as e:
        _die(f"\n✗ Not found: {e}")
    except Exception as e:
        _die(f"\n✗ Error: {e}")
    if verbose:
        print()
    return f"{count:,} emails in {_format_time(time.time() - start)}"


@app.command
def index(verbose: Progress = False, profile: Profile = None) -> None:
    """
    Build the search index from disk.

    Reads .emlx files directly from ~/Library/Mail/V10/ for fast indexing.
    This is much faster than fetching via JXA (~30x faster).

    IMPORTANT: Requires Full Disk Access permission for Terminal.
    Grant access in System Settings → Privacy & Security → Full Disk Access.
    """
    from .index import IndexManager

    manager = IndexManager()
    with _acquire_cli_index_lock(manager):
        print("Building search index from disk...")
        print(f"Index location: {get_index_path()}\n")
        summary = _run_build(manager.build_from_disk, verbose, profile)
        print(f"\n✓ Indexed {summary}")
        stats = manager.get_stats()
        print(f"  Mailboxes: {stats.mailbox_count}")
        print(f"  Database size: {_format_size(stats.db_size_mb)}")


@app.command
def rebuild(
    account: Annotated[
        str | None,
        _opt(
            "Rebuild only this account (all if not specified)",
            "--account",
            "-a",
        ),
    ] = None,
    mailbox: Annotated[
        str | None,
        _opt(
            "Rebuild only this mailbox (requires --account)", "--mailbox", "-m"
        ),
    ] = None,
    verbose: Progress = False,
    profile: Profile = None,
) -> None:
    """
    Force rebuild the search index.

    Clears existing data and rebuilds from disk.
    Optionally scope to a specific account or mailbox.
    """
    if mailbox and not account:
        _die("Error: --mailbox requires --account")
    from functools import partial

    from .index import IndexManager

    scope = "entire index"
    if account:
        scope = f"{account}/{mailbox}" if mailbox else f"account {account}"
    manager = IndexManager()
    with _acquire_cli_index_lock(manager):
        print(f"Rebuilding {scope}...")
        build = partial(manager.rebuild, account=account, mailbox=mailbox)
        print(f"✓ Rebuilt {_run_build(build, verbose, profile)}")


@app.command
def status(verbose: Verbose = False) -> None:
    """
    Show index statistics.

    Displays:
    - Email count and mailbox count
    - Last sync time and staleness
    - Database file size
    """
    from .index import IndexManager

    manager = IndexManager()
    if not manager.has_index():
        print("No index found.")
        print(f"Expected location: {get_index_path()}")
        print()
        print("Run 'apple-mail-mcp index' to build the index.")
        sys.exit(1)

    stats = manager.get_stats()
    print("Apple Mail MCP Index Status")
    print("=" * 40)
    print(f"Location:     {get_index_path()}")
    print(f"Emails:       {stats.email_count:,}")
    if (on_disk := stats.disk_email_count) is not None:
        coverage = stats.email_count / on_disk * 100 if on_disk else 0
        print(f"On disk:      {on_disk:,} ({coverage:.0f}% indexed)")
    print(f"Attachments:  {stats.attachment_count:,}")
    print(f"Mailboxes:    {stats.mailbox_count}")
    print(f"Database:     {_format_size(stats.db_size_mb)}")
    if stats.failed_jobs_count:
        print(f"Failed parse: {stats.failed_jobs_count:,} (.emlx files in DLQ)")
    if stats.capped_mailboxes:
        print(
            f"Capped:       {stats.capped_mailboxes} mailbox(es) at"
            " APPLE_MAIL_INDEX_MAX_EMAILS — raise or unset to index more"
        )
    if stats.excluded_accounts:
        excluded = ", ".join(stats.excluded_accounts)
        print(f"Excluded:     {excluded} (hidden from the whole server)")
    print()

    if not stats.last_sync:
        print("Last sync:    Never")
        print()
        print("⚠ No sync recorded. Run 'apple-mail-mcp index' to build.")
        return
    print(f"Last sync:    {stats.last_sync:%Y-%m-%d %H:%M:%S}")
    hours = stats.staleness_hours or 0.0
    if hours < 1:
        age = f"{hours * 60:.0f} minutes"
    elif hours < 24:
        age = f"{hours:.1f} hours"
    else:
        age = f"{hours / 24:.1f} days"
    print(f"Staleness:    {age} ago")
    if manager.is_stale():
        print()
        print("⚠ Index is stale. Run 'apple-mail-mcp index' to refresh.")


@app.command
def setup(
    client: Annotated[
        list[SetupClient] | None,
        _opt("MCP client to register with (repeatable)", "--client", "-c"),
    ] = None,
    open_settings: Annotated[
        bool, _opt("Open the System Settings page a grant is missing from")
    ] = True,
) -> None:
    """
    Check permissions, build the index and register MCP clients.

    Made for agents: prints a JSON report and is safe to re-run. Work that
    is already done is skipped, and existing client entries are never changed.

    Exit codes: 0 everything is ready; 3 the user must act (relay
    `user_actions`, then run it again); 1 a step failed (see its `detail`).
    """
    from .onboard import run_setup

    report, code = run_setup(client or [], open_settings=open_settings)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    sys.exit(code)


@app.command(name="init")
def cli_init(
    force: Annotated[
        bool, _opt("Overwrite an existing config.toml", "--force", "-f")
    ] = False,
) -> None:
    """
    Write a commented config.toml template to ~/.apple-mail-mcp/.

    The template documents every available key alongside its matching
    environment variable. Edit and uncomment to override defaults.
    Existing config files are not overwritten unless --force is given.
    """
    from .config import CONFIG_FILE_PATH, CONFIG_TEMPLATE
    from .index.schema import secure_state_dir, write_private_file

    if CONFIG_FILE_PATH.exists() and not force:
        _die(
            f"Config file already exists: {CONFIG_FILE_PATH}\n"
            "Use --force to overwrite."
        )
    secure_state_dir(CONFIG_FILE_PATH.parent)
    write_private_file(CONFIG_FILE_PATH, CONFIG_TEMPLATE.encode())
    print(f"✓ Wrote config template to {CONFIG_FILE_PATH}")
    print("Edit and uncomment keys to override defaults.")


# ── integrations ────────────────────────────────────────────────────────

integrate_app = cyclopts.App(
    name="integrate",
    help="Generate integration files for AI tools.",
)
app.command(integrate_app)


_CLAUDE_SKILL = """\
---
name: mail
description: Search and read Apple Mail emails via CLI
---

Use `apple-mail-mcp` CLI to access emails on this Mac.

## Search emails

```
!apple-mail-mcp search "keyword" --limit 20
```

Options:
- `--scope` / `-s`: all (default), subject, sender, body, attachments
- `--account` / `-a`: filter to a specific email account
- `--after`: only emails on/after this date (YYYY-MM-DD)
- `--before`: only emails before this date (YYYY-MM-DD)
- `--limit` / `-n`: max results (default: 20)
- `--no-highlight`: disable **term** markers in results

Examples:
```
!apple-mail-mcp search "quarterly report" --scope subject
!apple-mail-mcp search "invoice" --after 2026-01-01 --before 2026-04-01
!apple-mail-mcp search "Jane Doe" --account Work
```

## Read full email

```
!apple-mail-mcp read <message_id>
```

Use the `id` from search results. Returns full content, attachments list, \
and metadata.

## List emails

```
!apple-mail-mcp emails --filter unread --limit 10
```

Filters: all, unread, flagged, today, last_7_days

## List accounts and mailboxes

```
!apple-mail-mcp accounts
!apple-mail-mcp mailboxes --account Work
```

## Extract attachment or links

```
!apple-mail-mcp extract <message_id> <filename>
!apple-mail-mcp extract <message_id>  # links mode
```

## Output format

All commands return JSON. Use jq for filtering:
```
!apple-mail-mcp search "budget" | jq '.[].subject'
```
"""


@integrate_app.command
def claude() -> None:
    """Generate a Claude Code skill file.

    Outputs markdown to stdout. Pipe to a file:

        mkdir -p ~/.claude/skills/mail
        apple-mail-mcp integrate claude > ~/.claude/skills/mail/SKILL.md
    """
    print(_CLAUDE_SKILL)


# ── JSON wrappers over the MCP tools ────────────────────────────────────


def _print_tool(name: str, *args: Any, **kwargs: Any) -> None:
    from . import server

    try:
        result = asyncio.run(getattr(server, name)(*args, **kwargs))
    except Exception as e:
        _die(f"Error: {e}")
    print(json.dumps(result, indent=2, ensure_ascii=False))


@app.command(name="search")
def cli_search(
    query: str,
    scope: Annotated[
        SearchScope, _opt("Fields to match", "--scope", "-s")
    ] = "all",
    account: Annotated[
        str | None, _opt("Filter to specific account", "--account", "-a")
    ] = None,
    mailbox: Annotated[
        str | None, _opt("Filter to specific mailbox", "--mailbox", "-m")
    ] = None,
    limit: Limit = 20,
    offset: Annotated[int, _opt("Skip first N results", "--offset")] = 0,
    before: Annotated[str | None, _opt("Before date (YYYY-MM-DD)")] = None,
    after: Annotated[str | None, _opt("After date (YYYY-MM-DD)")] = None,
    highlight: Annotated[bool, _opt("Highlight matched terms")] = True,
) -> None:
    """Search emails using the FTS5 index."""
    _print_tool(
        "search",
        query,
        account=account,
        mailbox=mailbox,
        scope=scope,
        limit=limit,
        offset=offset,
        before=before,
        after=after,
        highlight=highlight,
    )


@app.command(name="read")
def cli_read(
    message_id: int,
    account: Annotated[
        str | None, _opt("Account name (speeds up lookup)", "--account", "-a")
    ] = None,
    mailbox: Annotated[
        str | None, _opt("Mailbox name (speeds up lookup)", "--mailbox", "-m")
    ] = None,
) -> None:
    """Read a single email with full content."""
    _print_tool("get_email", message_id, account=account, mailbox=mailbox)


@app.command(name="emails")
def cli_emails(
    account: Account = None,
    mailbox: Mailbox = None,
    filter: Annotated[
        EmailFilter, _opt("Which emails to list", "--filter", "-f")
    ] = "all",
    limit: Limit = 50,
) -> None:
    """List emails from a mailbox."""
    _print_tool("get_emails", account, mailbox, filter=filter, limit=limit)


@app.command(name="accounts")
def cli_accounts() -> None:
    """List all email accounts."""
    _print_tool("list_accounts")


@app.command(name="mailboxes")
def cli_mailboxes(account: Account = None) -> None:
    """List mailboxes for an account."""
    _print_tool("list_mailboxes", account)


@app.command(name="extract")
def cli_extract(
    message_id: int,
    filename: Annotated[
        str | None, _opt("Attachment filename (omit for links)")
    ] = None,
    account: Account = None,
    mailbox: Mailbox = None,
) -> None:
    """Extract attachment or links from an email."""
    scope = {"account": account, "mailbox": mailbox}
    if filename:
        _print_tool("get_email_attachment", message_id, filename, **scope)
    else:
        _print_tool("get_email_links", message_id, **scope)


def main() -> None:
    app()
