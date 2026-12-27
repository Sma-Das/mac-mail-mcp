"""Config resolution: CLI/programmatic > env > config.toml > default.

Env: "" means unset, except the index include/exclude lists where "" means
"explicitly none".
"""

import os
import tomllib
from pathlib import Path

DEFAULT_INDEX_PATH = Path.home() / ".apple-mail-mcp" / "index.db"
CONFIG_FILE_PATH = Path.home() / ".apple-mail-mcp" / "config.toml"
CONFIG_SCHEMA_VERSION = 1

# (section, key) -> accepted types. Drives validation; keep CONFIG_TEMPLATE
# in sync (test_template_passes_loader_validation).
CONFIG_SCHEMA: dict[str, dict[str, tuple[type, ...]]] = {
    "defaults": {"account": (str,), "mailbox": (str,)},
    "index": {
        "path": (str,),
        "max_emails": (int,),
        "staleness_hours": (int, float),
        "exclude_mailboxes": (list,),
        "exclude_accounts": (list,),
        "include_mailboxes": (list,),
    },
    "server": {"read_only": (bool,), "lock_retry_seconds": (int, float)},
    "triage": {
        "my_addresses": (list,),
        "vip_senders": (list,),
        "mailboxes": (list,),
    },
}

# lock_retry_seconds floor: 0 would busy-spin flock when index-passive.
_MINIMUMS = (
    ("index", "max_emails", 0),
    ("index", "staleness_hours", 0),
    ("server", "lock_retry_seconds", 1),
)


class ConfigError(RuntimeError):
    """``config.toml`` is malformed or invalid."""


_cached_config: dict | None = None  # None = not loaded; {} = no file


def _load_config_file() -> dict:
    """Parsed + validated TOML, cached process-wide; {} without a file."""
    global _cached_config
    if _cached_config is None:
        path = CONFIG_FILE_PATH
        data: dict = {}
        if path.exists():
            try:
                with path.open("rb") as f:
                    data = tomllib.load(f)
            except tomllib.TOMLDecodeError as e:
                raise ConfigError(f"{path}: TOML syntax error: {e}") from e
            _validate(data, path)
        _cached_config = data
    return _cached_config


def _invalidate_config_cache() -> None:
    global _cached_config
    _cached_config = None


def _validate(data: dict, path: Path) -> None:
    version = data.get("config_version")
    if version is None:
        raise ConfigError(
            f"{path}: missing required key `config_version`. "
            f"Add `config_version = {CONFIG_SCHEMA_VERSION}` at the top."
        )
    if version != CONFIG_SCHEMA_VERSION:
        raise ConfigError(
            f"{path}: unsupported `config_version = {version!r}`. "
            f"This release expects `config_version = {CONFIG_SCHEMA_VERSION}`."
        )
    allowed_top = {"config_version", *CONFIG_SCHEMA}
    for key in data:
        if key not in allowed_top:
            raise ConfigError(
                f"{path}: unknown top-level key `{key}`. "
                f"Allowed: {sorted(allowed_top)}."
            )

    for section, allowed in CONFIG_SCHEMA.items():
        table = data.get(section, {})
        if not isinstance(table, dict):
            raise ConfigError(
                f"{path}: `[{section}]` must be a table, "
                f"got {type(table).__name__}."
            )
        for key, value in table.items():
            if key not in allowed:
                raise ConfigError(
                    f"{path}: unknown key `[{section}] {key}`. "
                    f"Allowed in [{section}]: {sorted(allowed)}."
                )
            types = allowed[key]
            # bool subclasses int: don't let it into a numeric slot.
            if not isinstance(value, types) or (
                isinstance(value, bool) and bool not in types
            ):
                expected = " | ".join(t.__name__ for t in types)
                raise ConfigError(
                    f"{path}: `[{section}] {key}` expected {expected}, "
                    f"got {type(value).__name__}."
                )
            for i, item in enumerate(value if list in types else ()):
                if not isinstance(item, str):
                    raise ConfigError(
                        f"{path}: `[{section}] {key}[{i}]` expected str, "
                        f"got {type(item).__name__}."
                    )

    for section, key, floor in _MINIMUMS:
        value = data.get(section, {}).get(key, floor)
        if value < floor:
            raise ConfigError(
                f"{path}: `[{section}] {key}` must be >= {floor}, got {value}."
            )


def _from_toml(section: str, key: str):
    return _load_config_file().get(section, {}).get(key)


def _scalar(env: str, section: str, key: str):
    """Non-empty env string, else non-empty TOML value, else None."""
    if raw := os.environ.get(env):
        return raw
    val = _from_toml(section, key)
    return None if val == "" else val


def _csv(raw: str) -> list[str]:
    return [v.strip() for v in raw.split(",") if v.strip()]


def _index_set(env: str, key: str, default: tuple[str, ...] = ()) -> set[str]:
    raw = os.environ.get(env)
    if raw is not None:
        return set(_csv(raw))
    val = _from_toml("index", key)
    return set(default) if val is None else {v for v in val if v}


def _triage_list(env: str, key: str) -> list[str] | None:
    raw = os.environ.get(env, "")
    if raw.strip():
        return _csv(raw)
    val = _from_toml("triage", key)
    return None if val is None else [v.strip() for v in val if v.strip()]


def get_default_account() -> str | None:
    """None = first account in Mail."""
    return _scalar("APPLE_MAIL_DEFAULT_ACCOUNT", "defaults", "account")


def get_default_mailbox() -> str:
    return (
        _scalar("APPLE_MAIL_DEFAULT_MAILBOX", "defaults", "mailbox") or "INBOX"
    )


def get_index_path() -> Path:
    val = _scalar("APPLE_MAIL_INDEX_PATH", "index", "path")
    return Path(val).expanduser() if val else DEFAULT_INDEX_PATH


def get_index_max_emails() -> int | None:
    """Per-mailbox cap; None = uncapped."""
    val = _scalar("APPLE_MAIL_INDEX_MAX_EMAILS", "index", "max_emails")
    return None if val is None else int(val)


def get_index_exclude_mailboxes() -> set[str]:
    return _index_set(
        "APPLE_MAIL_INDEX_EXCLUDE_MAILBOXES", "exclude_mailboxes", ("Drafts",)
    )


def get_index_include_mailboxes() -> set[str]:
    """Allowlist (empty = everything); exclusions still apply."""
    return _index_set("APPLE_MAIL_INDEX_INCLUDE_MAILBOXES", "include_mailboxes")


def get_index_exclude_accounts() -> set[str]:
    """Display names (exact, case-sensitive) hidden server-wide (#90)."""
    return _index_set("APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS", "exclude_accounts")


def get_index_staleness_hours() -> float:
    val = _scalar(
        "APPLE_MAIL_INDEX_STALENESS_HOURS", "index", "staleness_hours"
    )
    return 24.0 if val is None else float(val)


_read_only_mode: bool = False  # programmatic override (serve -r)


def get_read_only_mode() -> bool:
    if _read_only_mode:
        return True
    env = os.environ.get("APPLE_MAIL_READ_ONLY")
    if env is not None:
        return env.lower() in ("1", "true", "yes")
    return bool(_from_toml("server", "read_only"))


def set_read_only_mode(value: bool) -> None:
    global _read_only_mode
    _read_only_mode = value


def get_lock_retry_seconds() -> float:
    """IndexLock retry interval when index-passive; floored at 1s."""
    val = _scalar(
        "APPLE_MAIL_LOCK_RETRY_SECONDS", "server", "lock_retry_seconds"
    )
    return 180.0 if val is None else max(1.0, float(val))


def get_my_addresses() -> set[str] | None:
    """Own addresses, lowercased; None = infer from Sent mailboxes."""
    vals = _triage_list("APPLE_MAIL_MY_ADDRESSES", "my_addresses")
    return None if vals is None else {v.lower() for v in vals}


def get_vip_senders() -> set[str]:
    """Lowercased addresses or ``@domain`` entries."""
    vals = _triage_list("APPLE_MAIL_VIP_SENDERS", "vip_senders")
    return {v.lower() for v in vals or []}


def get_triage_mailboxes() -> list[str]:
    """``["*"]`` = all except junk/trash/sent/drafts/outbox."""
    return _triage_list("APPLE_MAIL_TRIAGE_MAILBOXES", "mailboxes") or ["INBOX"]


# Emitted by `apple-mail-mcp init`; every key commented out.
CONFIG_TEMPLATE = """\
# Apple Mail MCP — configuration
# https://github.com/Sma-Das/mac-mail-mcp
#
# Resolution order (highest precedence first):
#   1. CLI flags  (e.g. `apple-mail-mcp serve -r`)
#   2. Environment variables  (APPLE_MAIL_*)
#   3. This file
#   4. Built-in defaults
#
# All keys are optional. Uncomment to override the default.

config_version = 1


[defaults]

# Default account for tools that don't specify one. When unset, the first
# account in Apple Mail is used.
# Env: APPLE_MAIL_DEFAULT_ACCOUNT
# account = "Personal"

# Default mailbox for tools that don't specify one.
# Env: APPLE_MAIL_DEFAULT_MAILBOX
# mailbox = "INBOX"


[index]

# Path to the FTS5 search index database.
# Env: APPLE_MAIL_INDEX_PATH
# path = "~/.apple-mail-mcp/index.db"

# Maximum emails to index per mailbox. Omit for uncapped (default).
# Env: APPLE_MAIL_INDEX_MAX_EMAILS
# max_emails = 5000

# Hours before the index is considered stale and should be re-synced.
# Env: APPLE_MAIL_INDEX_STALENESS_HOURS
# staleness_hours = 24.0

# Mailboxes to skip during indexing.
# Empty list ([]) explicitly disables all exclusions.
# Env: APPLE_MAIL_INDEX_EXCLUDE_MAILBOXES (comma-separated)
# exclude_mailboxes = ["Drafts"]

# Only index these mailboxes (full path, final segment, or ancestor).
# Empty/omitted = all mailboxes. Exclusions above still apply.
# Env: APPLE_MAIL_INDEX_INCLUDE_MAILBOXES (comma-separated)
# include_mailboxes = ["INBOX", "Archive"]

# Accounts to hide entirely (by display name, exact/case-sensitive).
# Excluded accounts are never indexed, never searched, and invisible
# to get_emails/get_email/list_mailboxes. No default (nothing hidden).
# Env: APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS (comma-separated)
# exclude_accounts = ["Work PHI"]


[server]

# Disable write operations at MCP tool boundaries.
# Env: APPLE_MAIL_READ_ONLY
# CLI: apple-mail-mcp serve -r
# read_only = false

# How often (seconds) an index-passive server instance retries the
# index writer lock. Only one instance syncs/watches the index at a
# time; others retry at this interval and take over if the writer
# exits. Minimum 1.
# Env: APPLE_MAIL_LOCK_RETRY_SECONDS
# lock_retry_seconds = 180


[triage]

# Your own addresses, used to tell "sent to me" from "cc'd" and to spot
# threads where you replied last. When unset, they are inferred from the
# senders of your Sent mailboxes in the search index.
# Env: APPLE_MAIL_MY_ADDRESSES (comma-separated)
# my_addresses = ["me@example.com", "me@work.example"]

# Senders that always rank high: full addresses or "@domain".
# Env: APPLE_MAIL_VIP_SENDERS (comma-separated)
# vip_senders = ["boss@work.example", "@bigclient.example"]

# Mailboxes triage_inbox() scans by default (matched by full path or final
# segment, case-insensitive). ["*"] = every mailbox except Junk, Trash,
# Sent, Drafts, and Outbox.
# Env: APPLE_MAIL_TRIAGE_MAILBOXES (comma-separated)
# mailboxes = ["INBOX"]
"""
