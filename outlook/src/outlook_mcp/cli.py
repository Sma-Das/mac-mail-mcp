"""Command line: ``outlook-mcp [serve|init|doctor|auth ...]``."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from .config import CONFIG_FILE, TEMPLATE, ConfigError, load_config


def _cmd_serve(_: argparse.Namespace) -> int:
    from .server import mcp

    # stdout belongs to the MCP protocol.
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    mcp.run(show_banner=False)  # the banner asks PyPI for updates
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    if CONFIG_FILE.exists() and not args.force:
        print(f"{CONFIG_FILE} already exists (use --force to overwrite).")
        return 1
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(TEMPLATE, encoding="utf-8")
    print(f"Wrote {CONFIG_FILE}")
    return 0


def _cmd_doctor(_: argparse.Namespace) -> int:
    from .backends import classic_outlook_installed, create_backend

    config = load_config()
    found_file = "found" if CONFIG_FILE.exists() else "absent"
    classic = "installed" if classic_outlook_installed() else "not found"
    print(f"config file:      {CONFIG_FILE} ({found_file})")
    print(f"backend setting:  {config.backend}")
    print(f"classic Outlook:  {classic}")
    print(f"graph client_id:  {config.graph.client_id or '(unset)'}")
    backend = create_backend(config)
    print(f"active backend:   {backend.name}")

    async def accounts() -> list:
        try:
            return await backend.run(backend.list_accounts)
        finally:
            backend.close()

    try:
        found = asyncio.run(accounts())
    except Exception as exc:
        print(f"accounts:         ERROR {exc}")
        return 1
    print(f"accounts:         {len(found)}")
    for acct in found:
        print(f"  - {acct['name']} [{acct['type']}] {acct['email']}")
    return 0


def _graph_auth():
    from .backends.graph import needs_profile_scope
    from .backends.graph_auth import GraphAuth

    config = load_config()
    return GraphAuth(config.graph, read_profiles=needs_profile_scope(config))


def _cmd_auth_login(args: argparse.Namespace) -> int:
    auth = _graph_auth()
    if auth.broker_enabled and not args.device_code:
        print("Signing in with Windows (WAM)...")
    user = auth.login(device_code=args.device_code)
    print(f"Signed in as {user}. Scopes: {', '.join(auth.scopes)}")
    return 0


def _cmd_auth_status(_: argparse.Namespace) -> int:
    auth = _graph_auth()
    try:
        account = auth.selected_account()
        auth.token()
    except Exception as exc:
        print(str(exc))
        return 1
    print(f"Signed in as {account.get('username')}; token OK.")
    return 0


def _cmd_auth_logout(_: argparse.Namespace) -> int:
    removed = _graph_auth().logout()
    print(f"Removed {removed} cached account(s).")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="outlook-mcp",
        description="Read-only MCP server for Microsoft Outlook.",
    )
    parser.set_defaults(run=_cmd_serve)

    def add(group, name: str, run, help: str) -> argparse.ArgumentParser:
        command = group.add_parser(name, help=help)
        command.set_defaults(run=run)
        return command

    sub = parser.add_subparsers(dest="command")
    add(sub, "serve", _cmd_serve, "Run the MCP server on stdio (default)")
    init = add(
        sub, "init", _cmd_init, f"Write a config template to {CONFIG_FILE}"
    )
    init.add_argument("--force", action="store_true")
    add(sub, "doctor", _cmd_doctor, "Show the active backend and accounts")
    auth = sub.add_parser("auth", help="Microsoft Graph sign-in")
    auth = auth.add_subparsers(dest="auth_command", required=True)
    login = add(auth, "login", _cmd_auth_login, "Sign in (WAM / browser)")
    login.add_argument(
        "--device-code",
        action="store_true",
        help="Sign in on another device with a code (if browser sign-in "
        "is unavailable; many tenants block this flow)",
    )
    add(auth, "status", _cmd_auth_status, "Check the cached sign-in")
    add(auth, "logout", _cmd_auth_logout, "Remove cached tokens")
    return parser


def main(argv: list[str] | None = None) -> int:
    from .backends import OutlookError

    args = _parser().parse_args(argv)
    try:
        return args.run(args)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    except OutlookError as exc:
        print(exc, file=sys.stderr)
        return 1
