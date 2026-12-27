# Remote backend (Docker) + Mac agent

Apple Mail's data can only be read on the Mac, so the deployment has two
halves:

```
Mac (Mail.app)                         Linux host (Docker)
apple-mail-mcp agent  ── tailnet ──▶   backend  (MCP at /mcp, agent API at /v1)
  read-only to Mail     agent token      │
  local SQLite index                     postgres (internal network only)
                                         ▲
                     MCP clients ────────┘ client token
```

- The agent keeps the local index current and pushes parsed messages
  (headers + decoded bodies, attachment *metadata*) and Mail's live
  read/flagged state. Attachments and links stay on the Mac; the backend
  asks the agent for them on demand.
- Excluded accounts (`[index] exclude_accounts`) never leave the Mac.
- No cloud services: everything runs on your machines, over Tailscale.

## Backend host

```bash
git clone https://github.com/<you>/apple-mail-mcp && cd apple-mail-mcp/deploy
./setup.sh                      # secrets/ (0600) + .env bound to your Tailscale IP
docker compose up -d --build
curl http://$(tailscale ip -4):8765/healthz   # {"ok": true}
```

`setup.sh` binds the published port to the host's Tailscale IP (never
`0.0.0.0`). Postgres has no published port and sits on an internal-only
network. Data lives in the `pgdata` volume.

Optional `.env` settings: `TZ` (the Mac's timezone; date filters and
"today" use it), `MY_ADDRESSES`, `VIP_SENDERS` (comma-separated).

Three secrets, all random 32-byte hex:

| File | Used by |
|------|---------|
| `secrets/agent_token` | the Mac agent (`/v1/*`) |
| `secrets/client_token` | MCP clients (`/mcp`) |
| `secrets/pg_password` | backend ↔ Postgres |

## Mac agent

Needs Full Disk Access for the process that runs it.

```bash
# token from the backend host's deploy/secrets/agent_token
install -m 600 /dev/null ~/.apple-mail-mcp/agent.token
pbpaste > ~/.apple-mail-mcp/agent.token

apple-mail-mcp agent --backend http://<backend-tailscale-name>:8765 --once  # test
apple-mail-mcp agent --backend http://<backend-tailscale-name>:8765         # run
```

`--no-jxa` never talks to Mail.app (accounts then show as UUIDs). To keep
it running, adapt `launchd/com.apple-mail-mcp.agent.plist`.

The agent takes the index writer lock, so stop any local
`apple-mail-mcp serve` first.

## MCP client

Streamable HTTP at `http://<backend>:8765/mcp` with header
`Authorization: Bearer <client_token>`. For Claude Code:

```bash
claude mcp add --transport http apple-mail http://<backend>:8765/mcp \
  --header "Authorization: Bearer $(cat client_token)"
```

`backend_status()` reports how fresh the synced data is.
