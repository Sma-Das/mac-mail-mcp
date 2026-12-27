"""Smoke-test a built outlook-mcp: MCP handshake and tool list over stdio.

Usage: python packaging/smoke.py <command> [args...]

Starts the server, sends initialize + tools/list, and checks that all
seven tools come back. Needs no Outlook and no network: the backend is
only created on the first tool call.
"""

import json
import subprocess
import sys

EXPECTED = {
    "get_email",
    "get_email_attachment",
    "get_email_links",
    "get_emails",
    "list_accounts",
    "list_mailboxes",
    "search",
}


def main() -> int:
    cmd = sys.argv[1:] or ["outlook-mcp"]
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "smoke", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    proc = subprocess.Popen(
        [*cmd, "serve"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin and proc.stdout
    for msg in messages:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
    tools: set[str] = set()
    try:
        for line in proc.stdout:
            reply = json.loads(line)
            if reply.get("id") == 2:
                tools = {t["name"] for t in reply["result"]["tools"]}
                break
    finally:
        proc.kill()
        _, err = proc.communicate(timeout=10)
    if tools != EXPECTED:
        print(f"FAIL: tools={sorted(tools)}\nstderr:\n{err}", file=sys.stderr)
        return 1
    print(f"OK: {len(tools)} tools")
    return 0


if __name__ == "__main__":
    sys.exit(main())
