"""`apple-mail-mcp setup`: idempotent, JSON-reporting install driver for
agents. Only TCC grants (Full Disk Access, Automation) need a human; each run
does all it can, then lists what is left.
"""

import ctypes
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .choices import SetupClient

SERVER_NAME = "apple-mail"
EXIT_NEEDS_USER = 3

# Below the 120 s many agents allow a shell command: an unanswered Automation
# prompt blocks osascript.
_PROMPT_TIMEOUT_SEC = 60
_SETTINGS_URL = "x-apple.systempreferences:com.apple.preference.security?"
_JSON_CLIENTS = {
    "claude-desktop": (
        "Library/Application Support/Claude/claude_desktop_config.json"
    ),
    "cursor": ".cursor/mcp.json",
}
_CLI_CLIENTS = {
    "claude-code": ("claude", ("--scope", "user")),
    "codex": ("codex", ()),
}

Step = dict[str, Any]


def _step(status: str, **extra: Any) -> Step:
    return {"status": status, **extra}


def responsible_app() -> str | None:
    """The app TCC charges for our file access: the one needing the grant.

    Private libsystem call, but the only exact answer: the parent chain breaks
    at tmux and other launchd-owned daemons.
    """
    try:
        lookup = ctypes.CDLL(None).responsibility_get_pid_responsible_for_pid
        pid = lookup(os.getpid())
        path = subprocess.run(
            ["ps", "-o", "comm=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
    except (AttributeError, OSError, subprocess.SubprocessError):
        return None
    app, bundle, _ = path.partition(".app/")
    return f"{app}.app" if bundle else path or None


def server_command() -> list[str]:
    """Absolute: GUI clients don't inherit the shell's PATH."""
    me = Path(sys.argv[0])
    exe = (
        str(me.absolute())
        if me.name == "apple-mail-mcp" and me.is_file()
        else shutil.which("apple-mail-mcp") or "apple-mail-mcp"
    )
    return [exe, "serve", "--watch"]


def _check_mail_store(app: str) -> Step:
    from .index import disk

    try:
        disk.find_mail_directory()
    except PermissionError:
        return _step(
            "needs_user",
            user_action=(
                f"In System Settings → Privacy & Security → Full Disk Access, "
                f"turn on {app} (use + to add it if it isn't listed). If macOS "
                f"offers to quit and reopen it, accept."
            ),
        )
    except FileNotFoundError:
        return _step(
            "needs_user",
            user_action=(
                "Open Mail, add an email account, and let it download mail."
            ),
        )
    return _step("ok")


def _check_automation(app: str) -> Step:
    from .builders import LIST_ACCOUNTS_JS
    from .executor import JXAError, execute_with_core

    try:
        accounts = execute_with_core(LIST_ACCOUNTS_JS, _PROMPT_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        return _step(
            "needs_user",
            user_action=(
                f'Click Allow on the prompt asking whether "{app}" may '
                "control Mail. If there is no prompt, open Mail and wait for "
                "it to finish loading."
            ),
        )
    except (JXAError, OSError) as e:
        return _step(
            "needs_user",
            user_action=(
                "In System Settings → Privacy & Security → Automation, turn "
                f"on Mail under {app}, and make sure Mail is open."
            ),
            detail=str(e).strip(),
        )
    if not accounts:
        return _step(
            "needs_user", user_action="Open Mail and add an email account."
        )
    return _step("ok")


def _ensure_index() -> Step:
    from .index import IndexLock, IndexManager
    from .index.bulk_parse import default_workers

    manager = IndexManager()
    if manager.has_index() and (n := manager.get_stats().email_count):
        return _step("ok", emails=n, built=False)
    lock = IndexLock(manager.db_path)
    if not lock.try_acquire():
        return _step(
            "error",
            detail=(
                "Another apple-mail-mcp process holds the index lock, but "
                "there is no index yet. Stop it (quit the MCP client that "
                "started it), then run setup again."
            ),
        )
    with lock:
        try:
            n = manager.build_from_disk(workers=default_workers())
        except Exception as e:
            return _step("error", detail=f"{type(e).__name__}: {e}")
    return _step("ok", emails=n, built=True)


def _register_cli(client: str, command: list[str]) -> Step:
    name, scope = _CLI_CLIENTS[client]
    exe = shutil.which(name)
    if exe is None:
        return _step("error", detail=f"`{name}` is not on PATH.")

    def mcp(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [exe, "mcp", *args], capture_output=True, text=True, timeout=60
        )

    try:
        if mcp("get", SERVER_NAME).returncode == 0:
            return _step("ok", added=False)
        done = mcp("add", *scope, SERVER_NAME, "--", *command)
    except (OSError, subprocess.SubprocessError) as e:
        return _step("error", detail=str(e))
    if done.returncode:
        return _step("error", detail=(done.stderr or done.stdout).strip())
    return _step("ok", added=True)


def _register_json(client: str, command: list[str]) -> Step:
    from .index.schema import write_private_file

    # resolve(): the atomic replace must not turn a dotfiles symlink into a
    # regular file.
    path = (Path.home() / _JSON_CLIENTS[client]).resolve()
    try:
        text = path.read_text("utf-8") if path.exists() else ""
        config = json.loads(text) if text.strip() else {}
        servers = config.setdefault("mcpServers", {})
        if SERVER_NAME in servers:
            return _step("ok", added=False, config=str(path))
        servers[SERVER_NAME] = {"command": command[0], "args": command[1:]}
        path.parent.mkdir(parents=True, exist_ok=True)
        write_private_file(
            path, json.dumps(config, indent=2, ensure_ascii=False).encode()
        )
    except (OSError, ValueError, AttributeError, TypeError) as e:
        return _step("error", detail=f"{path} left unchanged: {e}")
    return _step("ok", added=True, config=str(path))


def _register(client: str, command: list[str]) -> Step:
    register = _register_json if client in _JSON_CLIENTS else _register_cli
    return register(client, command)


def _open_settings(pane: str) -> None:
    subprocess.run(
        ["open", _SETTINGS_URL + pane], capture_output=True, check=False
    )


def run_setup(
    clients: list[SetupClient], open_settings: bool = True
) -> tuple[dict[str, Any], int]:
    """(report, exit code)."""
    app_path = responsible_app()
    app = Path(app_path).stem if app_path else "the app running this command"
    command = server_command()
    steps: dict[str, Step] = {
        "full_disk_access": _check_mail_store(app),
        "automation": _check_automation(app),
    }
    readable = steps["full_disk_access"]["status"] == "ok"
    steps["index"] = _ensure_index() if readable else _step("blocked")
    # Registered last: a client that restarts for the FDA grant would launch
    # an index-less server, whose lock then blocks the build.
    indexed = steps["index"]["status"] == "ok"
    for client in dict.fromkeys(clients):
        steps[f"client:{client}"] = (
            _register(client, command) if indexed else _step("blocked")
        )

    actions = [s["user_action"] for s in steps.values() if "user_action" in s]
    if open_settings:
        if "Full Disk" in steps["full_disk_access"].get("user_action", ""):
            _open_settings("Privacy_AllFiles")
        elif "detail" in steps["automation"]:
            _open_settings("Privacy_Automation")
    ok = all(s["status"] == "ok" for s in steps.values())
    report = {
        "ok": ok,
        "steps": steps,
        "user_actions": actions,
        "permission_app": app_path,
        "server": {"command": command[0], "args": command[1:]},
    }
    return report, 0 if ok else EXIT_NEEDS_USER if actions else 1
