# Installation

> [!TIP]
> `apple-mail-mcp setup --client <client>` does steps 2 and 3 for you and says which permission is missing. An agent can do all of it: point it at the [agent guide](agents.md).

## Requirements

| Requirement | Version |
|-------------|---------|
| **macOS** | Ventura or later |
| **Python** | 3.11+ |
| **Apple Mail** | Configured with at least one account |

## 1. Install

With [uv](https://docs.astral.sh/uv/):

```bash
uv tool install "apple-mail-mcp @ git+https://github.com/Sma-Das/mac-mail-mcp"
```

Or with pipx:

```bash
pipx install "git+https://github.com/Sma-Das/mac-mail-mcp"
```

> [!IMPORTANT]
> `apple-mail-mcp` on PyPI is the [original project](https://github.com/imdinu/apple-mail-mcp), not this fork. Install from the Git URL to get what is documented here.

From source, for development:

```bash
git clone https://github.com/Sma-Das/mac-mail-mcp
cd mac-mail-mcp
uv sync
uv run apple-mail-mcp
```

## 2. Build the search index

The index is what makes body search, `get_emails_batch()` and `get_thread()` work. Without it, only subject and sender search is available.

Building it reads `~/Library/Mail/`, which needs Full Disk Access:

1. Open **System Settings → Privacy & Security → Full Disk Access**.
2. Add and enable your terminal, then restart it.
3. Run:

```bash
apple-mail-mcp index --verbose
apple-mail-mcp status
```

## 3. Connect a client

Claude Code:

```bash
claude mcp add --scope user apple-mail -- apple-mail-mcp serve --watch
```

Any other MCP client:

```json
{
  "mcpServers": {
    "apple-mail": {
      "command": "apple-mail-mcp",
      "args": ["serve", "--watch"]
    }
  }
}
```

If the client can't find the command, use the full path printed by `which apple-mail-mcp`.

> [!NOTE]
> `--watch` keeps the index current as mail arrives. That needs Full Disk Access on the app that launches the server (your MCP client), not only on your terminal. Without it the server still answers from the existing index, and warns at startup that the index is not being kept fresh.

## Upgrade

```bash
uv tool upgrade apple-mail-mcp   # or: pipx upgrade apple-mail-mcp
```

See [Configuration](configuration.md) for settings and [Troubleshooting](troubleshooting.md) if something doesn't work.
