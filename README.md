# Mac Mail MCP

[![CI](https://github.com/Sma-Das/mac-mail-mcp/actions/workflows/lint.yml/badge.svg)](https://github.com/Sma-Das/mac-mail-mcp/actions/workflows/lint.yml)
[![License: GPL v3](https://img.shields.io/badge/license-GPLv3-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![macOS](https://img.shields.io/badge/platform-macOS-lightgrey.svg)](https://www.apple.com/macos/)

Let your AI assistant read, search and triage your Apple Mail. It works with every account you have in Mail, answers in milliseconds, and can't send, change or delete anything.

Ask things like:

- *"What needs my attention this morning?"*
- *"Who am I keeping waiting for a reply?"*
- *"Find the invoice PDF from March and tell me the total."*
- *"Summarise the thread about the office move."*

## Set up

### Let your agent do it

Paste this into Claude Code, Codex, Cursor or any agent that can run commands on your Mac:

```text
Set up Apple Mail access for yourself. Follow the instructions at
https://raw.githubusercontent.com/Sma-Das/mac-mail-mcp/main/docs/agents.md
```

It installs the server, builds the search index and connects itself. Your part is approving two macOS permissions when it asks: **Full Disk Access** (to read the mail files) and **Automation** (to ask Mail for your account names).

### Do it yourself

You need macOS, Mail with at least one account, and [uv](https://docs.astral.sh/uv/).

```bash
uv tool install "apple-mail-mcp @ git+https://github.com/Sma-Das/mac-mail-mcp"
apple-mail-mcp setup --client claude-code
```

`--client` also takes `claude-desktop`, `codex` and `cursor`. Setup tells you which permission is missing and opens the right settings page; run it again after you grant it. For other clients and manual steps, see [Installation](docs/installation.md).

> [!NOTE]
> The command is called `apple-mail-mcp`. The package with that name on PyPI is the [original project](https://github.com/imdinu/apple-mail-mcp), not this one, so install from the Git URL.

## What it can do

| Tool | What it does |
|---|---|
| `triage_inbox` | Ranks unread and flagged mail across all accounts, and says why each item ranks where it does |
| `get_thread` | Shows a whole conversation with your replies, and whether it's your turn |
| `search` | Full-text search over subjects, senders, bodies and attachment names |
| `get_emails_batch` | Reads up to 25 emails at once |
| `get_email` | Reads one email in full |
| `get_emails` | Lists a mailbox: all, unread, flagged, today, last 7 days |
| `get_email_attachment` | Saves an attachment and returns its path |
| `get_email_links` | Lists the web links in an email |
| `list_accounts`, `list_mailboxes` | Shows what's there |

Parameters and examples are in the [tool reference](docs/tools.md). Most of it also works [from the command line](docs/configuration.md#cli-commands), as JSON.

## Privacy and safety

- **Read-only.** No tool can send, move, delete or mark mail.
- **The index stays on your Mac**, in `~/.apple-mail-mcp`, readable only by you. The server makes no network requests of its own.
- **What your assistant reads goes to its provider**, like anything else in your chat. To keep an account out completely, [exclude it](docs/configuration.md#configuration-file): it is never indexed and looks as if it doesn't exist.
- **Emails can carry instructions aimed at your AI.** The server labels all mail content as untrusted and drops links to local and private addresses. That lowers the risk but can't remove it, so be careful about giving the same agent powerful tools.

## Speed

It reads Mail's own files and database directly instead of scripting the Mail app. On a generated 40,000-message store:

| Action | Time |
|---|--:|
| Rank the inbox | about 4 ms |
| Load a conversation | about 1 ms |
| Search for a common word | about 17 ms |
| Build the index, once | about 12 s |

Measure your own machine with [`benchmarks/synthetic.py`](benchmarks/synthetic.py).

## Also in this repo

- **[Outlook for Windows](outlook/README.md):** a separate server with the same kind of tools.
- **[Remote backend](deploy/README.md):** optional; syncs your mail to your own server so other machines can query it.

## Documentation

[Agent guide](docs/agents.md) · [Installation](docs/installation.md) · [Configuration](docs/configuration.md) · [Tools](docs/tools.md) · [Search and indexing](docs/search.md) · [Troubleshooting](docs/troubleshooting.md) · [Architecture](docs/architecture.md) · [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md)

## Credits

This started as [imdinu/apple-mail-mcp](https://github.com/imdinu/apple-mail-mcp) by Ioan-Mihail Dinu and its contributors, who built the disk-first design and the search index. This version adds triage, threads, batch reads, security hardening, faster search and indexing, one-command setup, the remote backend and the Outlook server.

Licensed under [GPL-3.0-or-later](LICENSE), like the original.
