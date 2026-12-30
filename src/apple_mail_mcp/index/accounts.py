"""Account name ↔ UUID bridge.

The index keys rows by the on-disk account dir (UUID); display names exist
only behind JXA, whose ``Mail.accounts.id()`` returns those same UUIDs.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_CACHE_TTL = 300  # seconds
_SNAPSHOT_MAX_AGE = 7 * 86400  # seconds


def _snapshot_path() -> Path:
    from ..config import get_index_path

    return get_index_path().parent / "accounts.json"


class AccountMap:
    """Thread-safe TTL cache of the account list (process singleton)."""

    _instance: AccountMap | None = None
    _instance_lock = threading.Lock()

    def __init__(self) -> None:
        # Mail allows duplicate display names: keep every UUID per name so
        # an exclusion hides all of them.
        self._name_to_uuids: dict[str, list[str]] = {}
        self._uuid_to_name: dict[str, str] = {}
        self._loaded_at: float | None = None  # None = never
        self._from_snapshot = False  # usable, but never verified
        self._lock = threading.Lock()
        self._async_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task | None = None

    @classmethod
    def get_instance(cls) -> AccountMap:
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = AccountMap()
            return cls._instance

    def name_to_uuid(self, name: str) -> str | None:
        return next(iter(self.name_to_all_uuids(name)), None)

    def name_to_all_uuids(self, name: str) -> list[str]:
        with self._lock:
            return list(self._name_to_uuids.get(name, []))

    def names_to_uuids(self, names: set[str]) -> set[str]:
        """Exact, case-sensitive. Unknown names WARN: a typo'd exclusion
        would otherwise silently hide nothing.
        """
        with self._lock:
            resolved = {
                u for n in names for u in self._name_to_uuids.get(n, [])
            }
            unknown = names - self._name_to_uuids.keys()
        if unknown:
            logger.warning(
                "Account exclusion: no account named %s; not hidden. "
                "Names are exact and case-sensitive.",
                ", ".join(sorted(map(repr, unknown))),
            )
        return resolved

    def uuid_to_name(self, uuid: str) -> str:
        """Falls back to the UUID itself."""
        with self._lock:
            return self._uuid_to_name.get(uuid, uuid)

    def has_verified_map(self) -> bool:
        """Loaded from Mail at least once, even if now past TTL."""
        with self._lock:
            return self._loaded_at is not None

    def get_cached_accounts(
        self, allow_stale: bool = False
    ) -> list[dict[str, str]] | None:
        """``[{name, id}]``, or None when cold (or stale, by default)."""
        with self._lock:
            usable = self._loaded_at is not None or self._from_snapshot
            if not usable or (self._is_stale() and not allow_stale):
                return None
            return [{"name": n, "id": u} for u, n in self._uuid_to_name.items()]

    def load_from_jxa(self, accounts: list[dict]) -> None:
        with self._lock:
            self._set(accounts)
            self._loaded_at = time.monotonic()

    def load_snapshot(self) -> None:
        """Start a server from the names an earlier process saw, so its first
        call needn't wait for Mail. Treated like a map past TTL, except that
        it never counts as verified: exclusions must not rest on it.
        """
        from ..config import get_index_exclude_accounts

        if get_index_exclude_accounts():
            return
        path = _snapshot_path()
        try:
            if time.time() - path.stat().st_mtime > _SNAPSHOT_MAX_AGE:
                return
            accounts = json.loads(path.read_text())
            with self._lock:
                if self._loaded_at is None:
                    self._set(accounts)
                    self._from_snapshot = bool(self._uuid_to_name)
        except (OSError, ValueError, TypeError, AttributeError) as e:
            logger.debug("No usable account snapshot: %s", e)

    def save_snapshot(self) -> None:
        """Best effort. Not with exclusions: it would name hidden accounts
        and never be read.
        """
        from ..config import get_index_exclude_accounts
        from .schema import write_private_file

        accounts = self.get_cached_accounts()
        if accounts and not get_index_exclude_accounts():
            with contextlib.suppress(OSError):
                write_private_file(
                    _snapshot_path(), json.dumps(accounts).encode()
                )

    def _set(self, accounts: list[dict]) -> None:
        """Replace the map. Caller holds the lock."""
        self._name_to_uuids = {}
        self._uuid_to_name = {}
        for acct in accounts:
            name, uid = acct.get("name", ""), acct.get("id", "")
            if name and uid:
                self._name_to_uuids.setdefault(name, []).append(uid)
                self._uuid_to_name[uid] = name
        dupes = [n for n, u in self._name_to_uuids.items() if len(u) > 1]
        if dupes:
            logger.warning(
                "Accounts share display names %s; filters by name "
                "match all of them.",
                ", ".join(sorted(map(repr, dupes))),
            )

    def load_sync(self) -> None:
        """Blocking JXA fetch, for contexts without an event loop."""
        from ..builders import LIST_ACCOUNTS_JS
        from ..executor import execute_with_core

        self.load_from_jxa(execute_with_core(LIST_ACCOUNTS_JS))
        self.save_snapshot()

    def _is_stale(self) -> bool:
        return (
            self._loaded_at is None
            or time.monotonic() - self._loaded_at > _CACHE_TTL
        )

    async def ensure_loaded(self, account: str | None = None) -> None:
        """Populate/refresh from async context.

        A map past TTL (or from a snapshot) is served as-is while a
        background task refreshes it (JXA costs 100s of ms), except when
        ``account`` is unknown (may be new) or exclusions are configured
        (must not act on outdated names).
        """
        if not self._is_stale():
            return
        from ..config import get_index_exclude_accounts

        known = (
            account is None
            or account in self._name_to_uuids
            or account in self._uuid_to_name
        )
        if (
            not (self.has_verified_map() or self._from_snapshot)
            or not known
            or get_index_exclude_accounts()
        ):
            await self._refresh()
        elif self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(self._refresh_quietly())

    async def _refresh_quietly(self) -> None:
        try:
            await self._refresh()
        except Exception as e:  # the map in hand stays usable
            logger.info("Could not refresh account names (%s)", e)

    async def _refresh(self) -> None:
        async with self._async_lock:
            if not self._is_stale():  # another coroutine won the race
                return
            from ..builders import LIST_ACCOUNTS_JS
            from ..executor import execute_with_core_async

            self.load_from_jxa(await execute_with_core_async(LIST_ACCOUNTS_JS))
            self.save_snapshot()


class ExclusionUnresolvedError(RuntimeError):
    """Exclusions configured but unresolvable: fail closed. An empty set
    would index the very accounts the user asked to hide.
    """


def resolve_excluded_account_uuids(names: set[str] | None = None) -> set[str]:
    """Excluded names (default: configured) → UUIDs, synchronously.

    JXA-free when nothing is excluded or the map is fresh. On JXA failure
    reuses a map verified earlier in-process (UUIDs are stable), else raises
    ExclusionUnresolvedError; IndexManager then tries index_meta.
    """
    if names is None:
        from ..config import get_index_exclude_accounts

        names = get_index_exclude_accounts()
    if not names:
        return set()

    acct_map = AccountMap.get_instance()
    if acct_map.get_cached_accounts() is None:
        try:
            acct_map.load_sync()
        except Exception as exc:
            if not acct_map.has_verified_map():
                raise ExclusionUnresolvedError(
                    "Could not ask Mail.app which accounts to exclude "
                    f"({exc}). Refusing to index so excluded accounts "
                    "are never written to the index."
                ) from exc
            logger.warning(
                "Could not refresh accounts via JXA (%s); using the "
                "account map verified earlier this session.",
                exc,
            )
    return acct_map.names_to_uuids(names)
