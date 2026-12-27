"""`apple-mail-mcp setup`: permission reporting, ordering, client configs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from apple_mail_mcp import cli, onboard
from apple_mail_mcp.executor import JXAError
from apple_mail_mcp.index import disk

COMMAND = ["/opt/bin/apple-mail-mcp", "serve", "--watch"]
OK = {"status": "ok"}


@pytest.fixture
def env(monkeypatch, tmp_path):
    """All granted; records settings panes opened and clients registered."""
    calls: dict[str, list] = {"panes": [], "clients": []}
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        onboard, "responsible_app", lambda: "/Applications/Term.app"
    )
    monkeypatch.setattr(onboard, "server_command", lambda: COMMAND)
    monkeypatch.setattr(disk, "find_mail_directory", lambda: tmp_path)
    monkeypatch.setattr(
        "apple_mail_mcp.executor.execute_with_core",
        lambda *a: [{"name": "Work", "id": "x"}],
    )
    monkeypatch.setattr(onboard, "_ensure_index", lambda: OK)
    monkeypatch.setattr(onboard, "_open_settings", calls["panes"].append)
    monkeypatch.setattr(
        onboard,
        "_register",
        lambda client, _: calls["clients"].append(client) or OK,
    )
    return calls


def _raise(exc):
    def f(*a, **k):
        raise exc

    return f


def test_ready(env):
    report, code = onboard.run_setup(["codex", "codex"])
    assert (code, report["ok"], report["user_actions"]) == (0, True, [])
    assert env == {"panes": [], "clients": ["codex"]}


def test_missing_disk_access_blocks_index_and_clients(env, monkeypatch):
    monkeypatch.setattr(disk, "find_mail_directory", _raise(PermissionError()))
    report, code = onboard.run_setup(["codex"])
    assert code == onboard.EXIT_NEEDS_USER
    assert "turn on Term " in report["user_actions"][0]
    assert report["steps"]["index"]["status"] == "blocked"
    assert report["steps"]["client:codex"]["status"] == "blocked"
    assert env == {"panes": ["Privacy_AllFiles"], "clients": []}


@pytest.mark.parametrize(
    ("exc", "panes"),
    [
        (JXAError("not authorized", "-1743"), ["Privacy_Automation"]),
        (subprocess.TimeoutExpired("osascript", 60), []),
    ],
)
def test_missing_automation_still_indexes(env, monkeypatch, exc, panes):
    monkeypatch.setattr(
        "apple_mail_mcp.executor.execute_with_core", _raise(exc)
    )
    report, code = onboard.run_setup(["codex"])
    assert code == onboard.EXIT_NEEDS_USER
    assert len(report["user_actions"]) == 1
    assert env == {"panes": panes, "clients": ["codex"]}


def test_failed_step_exits_1(env, monkeypatch):
    monkeypatch.setattr(
        onboard, "_ensure_index", lambda: {"status": "error", "detail": "x"}
    )
    report, code = onboard.run_setup(["codex"])
    assert (code, report["ok"], env["clients"]) == (1, False, [])


def test_no_settings_window_when_disabled(env, monkeypatch):
    monkeypatch.setattr(disk, "find_mail_directory", _raise(PermissionError()))
    onboard.run_setup([], open_settings=False)
    assert env["panes"] == []


def test_index_built_once(monkeypatch, tmp_path):
    from apple_mail_mcp.index import IndexLock, IndexManager

    db = tmp_path / "index.db"
    monkeypatch.setenv("APPLE_MAIL_INDEX_PATH", str(db))
    monkeypatch.setattr(
        IndexManager, "build_from_disk", lambda self, workers: 7
    )
    assert onboard._ensure_index() == {
        "status": "ok",
        "emails": 7,
        "built": True,
    }
    held = IndexLock(db)
    assert held.try_acquire()
    with held:
        assert onboard._ensure_index()["status"] == "error"


@pytest.mark.parametrize("client", ["claude-desktop", "cursor"])
def test_json_client_merges_and_is_idempotent(monkeypatch, tmp_path, client):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    real = tmp_path / "dotfiles.json"
    real.write_text('{"theme": "dark", "mcpServers": {"other": {}}}')
    link = tmp_path / onboard._JSON_CLIENTS[client]
    link.parent.mkdir(parents=True)
    link.symlink_to(real)

    assert onboard._register(client, COMMAND)["added"] is True
    config = json.loads(real.read_text())
    assert config["theme"] == "dark"
    assert config["mcpServers"] == {
        "other": {},
        "apple-mail": {"command": COMMAND[0], "args": COMMAND[1:]},
    }
    assert link.is_symlink()
    before = real.read_text()
    assert onboard._register(client, ["elsewhere"])["added"] is False
    assert real.read_text() == before


@pytest.mark.parametrize("text", ["{not json", "[]", '{"mcpServers": []}'])
def test_unusable_json_config_is_left_alone(monkeypatch, tmp_path, text):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = tmp_path / ".cursor/mcp.json"
    path.parent.mkdir()
    path.write_text(text)
    assert onboard._register("cursor", COMMAND)["status"] == "error"
    assert path.read_text() == text


@pytest.mark.parametrize(
    ("client", "add"),
    [
        ("claude-code", ["add", "--scope", "user", "apple-mail", "--"]),
        ("codex", ["add", "apple-mail", "--"]),
    ],
)
def test_cli_client(monkeypatch, client, add):
    registered: list[list[str]] = []

    def run(argv, **kw):
        assert argv[1] == "mcp"
        if argv[2] == "get":
            return subprocess.CompletedProcess(argv, not registered, "", "")
        registered.append(argv[2:])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(onboard.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(onboard.subprocess, "run", run)
    assert onboard._register(client, COMMAND)["added"] is True
    assert onboard._register(client, COMMAND)["added"] is False
    assert registered == [add + COMMAND]


def test_missing_client_cli(monkeypatch):
    monkeypatch.setattr(onboard.shutil, "which", lambda name: None)
    assert onboard._register("codex", COMMAND)["status"] == "error"


def test_cli_prints_json_and_exit_code(monkeypatch, capsys):
    seen = {}

    def fake(clients, open_settings):
        seen.update(clients=clients, open_settings=open_settings)
        return {"ok": False}, 3

    monkeypatch.setattr(onboard, "run_setup", fake)
    with pytest.raises(SystemExit) as e:
        cli.app(["setup", "-c", "codex", "-c", "cursor", "--no-open-settings"])
    assert e.value.code == 3
    assert json.loads(capsys.readouterr().out) == {"ok": False}
    assert seen == {"clients": ["codex", "cursor"], "open_settings": False}
