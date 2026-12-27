"""Config. Precedence: env (``OUTLOOK_MCP_*``) > ``~/.outlook-mcp/config.toml``
> default. Strict: unknown keys, wrong types and bad values refuse to start.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

BackendName = Literal["auto", "com", "graph"]

CONFIG_DIR = Path.home() / ".outlook-mcp"
CONFIG_FILE = CONFIG_DIR / "config.toml"

# section -> key -> (type, env var minus OUTLOOK_MCP_). float accepts int.
SCHEMA: dict[str, dict[str, tuple[type, str]]] = {
    "server": {
        "backend": (str, "BACKEND"),
        "timeout_seconds": (float, "TIMEOUT_SECONDS"),
        "max_body_chars": (int, "MAX_BODY_CHARS"),
        "max_attachment_mb": (float, "MAX_ATTACHMENT_MB"),
    },
    "defaults": {
        "account": (str, "DEFAULT_ACCOUNT"),
        "mailbox": (str, "DEFAULT_MAILBOX"),
    },
    "search": {
        "exclude_mailboxes": (list, "EXCLUDE_MAILBOXES"),
        "max_folders": (int, "SEARCH_MAX_FOLDERS"),
    },
    "privacy": {"exclude_accounts": (list, "EXCLUDE_ACCOUNTS")},
    "graph": {
        "client_id": (str, "CLIENT_ID"),
        "tenant_id": (str, "TENANT_ID"),
        "authority_host": (str, "AUTHORITY_HOST"),
        "endpoint": (str, "GRAPH_ENDPOINT"),
        "shared_mailboxes": (list, "SHARED_MAILBOXES"),
        "use_broker": (bool, "USE_BROKER"),
        "token_cache": (str, "TOKEN_CACHE"),
    },
}

TEMPLATE = """\
# Outlook MCP configuration. Every key is optional; environment
# variables (OUTLOOK_MCP_*) override these values.

[server]
# "auto" uses classic Outlook (COM) when it is installed, else Graph.
# backend = "auto"            # auto | com | graph
# timeout_seconds = 60        # per tool call
# max_body_chars = 200000     # get_email() truncates longer bodies
# max_attachment_mb = 50

[defaults]
# account = "jane.doe@contoso.com"   # store / mailbox display name or SMTP
# mailbox = "Inbox"

[search]
# Folder names skipped when search() covers a whole account.
# exclude_mailboxes = ["Drafts", "Deleted Items", "Junk Email"]
# max_folders = 500           # COM: stop after scanning this many folders

[privacy]
# Accounts hidden from every tool (display name or SMTP address).
# exclude_accounts = ["personal@example.com"]

[graph]
# Needed only for the Graph backend. Register a public-client app in
# Entra ID (see README) and paste its IDs here.
# client_id = "00000000-0000-0000-0000-000000000000"
# tenant_id = "organizations"  # or your tenant GUID / domain
# authority_host = "https://login.microsoftonline.com"
# endpoint = "https://graph.microsoft.com/v1.0"
# shared_mailboxes = ["support@contoso.com"]
# use_broker = true            # Windows WAM SSO when msal[broker] is installed
"""

# Authority host -> Graph endpoint, if only the former is configured.
NATIONAL_CLOUDS = {
    "https://login.microsoftonline.us": "https://graph.microsoft.us/v1.0",
    # 21Vianet (China): Microsoft documents both hosts.
    "https://login.partner.microsoftonline.cn": (
        "https://microsoftgraph.chinacloudapi.cn/v1.0"
    ),
    "https://login.chinacloudapi.cn": (
        "https://microsoftgraph.chinacloudapi.cn/v1.0"
    ),
}


class ConfigError(RuntimeError):
    """The config file or an environment variable is invalid."""


@dataclass(frozen=True)
class GraphConfig:
    client_id: str | None = None
    tenant_id: str = "organizations"
    authority_host: str = "https://login.microsoftonline.com"
    endpoint: str = "https://graph.microsoft.com/v1.0"
    shared_mailboxes: tuple[str, ...] = ()
    use_broker: bool = True
    token_cache: Path = CONFIG_DIR / "msal_token_cache.bin"

    @property
    def authority(self) -> str:
        return f"{self.authority_host}/{self.tenant_id}"


@dataclass(frozen=True)
class Config:
    backend: BackendName = "auto"
    timeout_seconds: float = 60.0
    max_body_chars: int = 200_000
    max_attachment_bytes: int = 50 * 1024 * 1024
    default_account: str | None = None
    default_mailbox: str = "Inbox"
    exclude_mailboxes: tuple[str, ...] = (
        "Drafts",
        "Deleted Items",
        "Junk Email",
    )
    search_max_folders: int = 500
    exclude_accounts: frozenset[str] = frozenset()  # casefolded
    graph: GraphConfig = field(default_factory=GraphConfig)

    def is_hidden(self, *names: str | None) -> bool:
        """Any of ``names`` is excluded. Case-insensitive: SMTP is, and
        Outlook varies a store's capitalisation.
        """
        return any(n and n.casefold() in self.exclude_accounts for n in names)


def _read_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: TOML syntax error: {exc}") from exc
    for section, values in data.items():
        if section not in SCHEMA:
            raise ConfigError(f"{path}: unknown section [{section}]")
        if not isinstance(values, dict):
            raise ConfigError(f"{path}: [{section}] must be a table")
        for key, value in values.items():
            if key not in SCHEMA[section]:
                raise ConfigError(f"{path}: unknown key {section}.{key}")
            kind, _ = SCHEMA[section][key]
            # type(), not isinstance: a bool is an int.
            if type(value) is not kind and (kind, type(value)) != (float, int):
                raise ConfigError(f"{path}: {section}.{key} has wrong type")
            if kind is list and not all(isinstance(v, str) for v in value):
                raise ConfigError(
                    f"{path}: {section}.{key} must be a list of strings"
                )
    return data


def _from_env(env_var: str, kind: type) -> Any:
    """None = unset. [] and False are values, "" is not."""
    raw = os.environ.get(env_var)
    if raw is None:
        return None
    raw = raw.strip()
    if kind is list:
        return [p.strip() for p in raw.split(",") if p.strip()]
    if kind is bool:
        if raw.lower() in {"1", "true", "yes", "on"}:
            return True
        if raw.lower() in {"0", "false", "no", "off", ""}:
            return False
        raise ConfigError(f"{env_var}: expected true/false, got {raw!r}")
    if kind is str:
        return raw or None
    try:
        return kind(raw)
    except ValueError as exc:
        what = "a number" if kind is float else "an integer"
        raise ConfigError(f"{env_var}: expected {what}") from exc


def load_config(path: Path | None = None) -> Config:
    data = _read_file(path or CONFIG_FILE)

    def get(section: str, key: str, default: Any = None) -> Any:
        kind, env_var = SCHEMA[section][key]
        value = _from_env("OUTLOOK_MCP_" + env_var, kind)
        if value is None:
            value = data.get(section, {}).get(key)
        if value is None or value == "":
            return default
        if kind in (int, float) and value <= 0:
            raise ConfigError(f"{section}.{key} must be positive")
        return value

    backend = get("server", "backend", "auto")
    if backend not in ("auto", "com", "graph"):
        raise ConfigError(
            f"server.backend must be auto, com or graph, got {backend!r}"
        )
    host = get("graph", "authority_host", GraphConfig.authority_host)
    host = host.rstrip("/")
    endpoint = get(
        "graph", "endpoint", NATIONAL_CLOUDS.get(host, GraphConfig.endpoint)
    )
    for name, url in (("authority_host", host), ("endpoint", endpoint)):
        if not url.startswith("https://"):
            raise ConfigError(f"graph.{name} must be an https:// URL")
    return Config(
        backend=backend,
        timeout_seconds=float(get("server", "timeout_seconds", 60)),
        max_body_chars=get("server", "max_body_chars", 200_000),
        max_attachment_bytes=int(
            get("server", "max_attachment_mb", 50) * 1024 * 1024
        ),
        default_account=get("defaults", "account"),
        default_mailbox=get("defaults", "mailbox", "Inbox"),
        exclude_mailboxes=tuple(
            get("search", "exclude_mailboxes", Config.exclude_mailboxes)
        ),
        search_max_folders=get("search", "max_folders", 500),
        exclude_accounts=frozenset(
            a.casefold() for a in get("privacy", "exclude_accounts", ())
        ),
        graph=GraphConfig(
            client_id=get("graph", "client_id"),
            tenant_id=get("graph", "tenant_id", "organizations"),
            authority_host=host,
            endpoint=endpoint.rstrip("/"),
            shared_mailboxes=tuple(get("graph", "shared_mailboxes", ())),
            use_broker=get("graph", "use_broker", True),
            token_cache=Path(
                get("graph", "token_cache", GraphConfig.token_cache)
            ).expanduser(),
        ),
    )
