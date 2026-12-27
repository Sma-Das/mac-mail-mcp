"""Entra ID sign-in for work / school accounts.

* Public client: no secret on the laptop. Tenant-scoped authority, national
  clouds via ``authority_host``.
* Windows WAM broker with ``msal[broker]``: device identity for Conditional
  Access "compliant device" policies.
* Token cache under DPAPI / Keychain / libsecret; 0600 file as last resort.

The server is stdio-only and never prompts: ``outlook-mcp auth login`` signs in
once, then tokens refresh silently.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

from ..config import GraphConfig
from .base import AuthRequiredError, OutlookError

logger = logging.getLogger(__name__)


def scopes_for(config: GraphConfig, read_profiles: bool = False) -> list[str]:
    """Delegated, read-only. ``read_profiles``: exclusions match shared
    mailboxes by display name. National clouds need their own resource prefix.
    """
    names = ["Mail.Read", "User.Read"]
    if config.shared_mailboxes:
        names.append("Mail.Read.Shared")
        if read_profiles:
            names.append("User.ReadBasic.All")
    resource = config.endpoint.split("/v1.0")[0].split("/beta")[0]
    if resource == "https://graph.microsoft.com":
        return names
    return [f"{resource}/{n}" for n in names]


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def _token_cache(path: Path) -> Any:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        from msal_extensions import (  # type: ignore[import-not-found]
            PersistedTokenCache,
            build_encrypted_persistence,
        )

        return PersistedTokenCache(build_encrypted_persistence(str(path)))
    except ImportError:
        logger.warning("msal-extensions missing; token cache is unencrypted")
    except Exception as exc:  # no keyring / DPAPI unavailable
        logger.warning("Encrypted token cache unavailable (%s)", exc)

    import msal

    class FileTokenCache(msal.SerializableTokenCache):
        def save(self) -> None:
            if self.has_state_changed:
                _write_private(path, self.serialize())
                self.has_state_changed = False

    cache = FileTokenCache()
    if path.exists():
        cache.deserialize(path.read_text(encoding="utf-8"))
    return cache


class GraphAuth:
    """Delegated Graph tokens for one signed-in user."""

    def __init__(
        self, config: GraphConfig, app: Any = None, read_profiles: bool = False
    ) -> None:
        if not config.client_id:
            raise OutlookError(
                "The Graph backend needs an Entra ID app registration. Set "
                "OUTLOOK_MCP_CLIENT_ID (and OUTLOOK_MCP_TENANT_ID for a "
                "single-tenant app); see the README's 'Graph setup'."
            )
        self.config = config
        self.scopes = scopes_for(config, read_profiles)
        self._cache: Any = None
        self._app = app
        self._selection_file = config.token_cache.with_suffix(".account")

    @property
    def broker_enabled(self) -> bool:
        if not (self.config.use_broker and sys.platform == "win32"):
            return False
        try:
            import pymsalruntime  # type: ignore[import-not-found]  # noqa: F401
        except ImportError:
            return False
        return True

    @property
    def app(self) -> Any:
        if self._app is None:
            try:
                import msal
            except ImportError as exc:
                raise OutlookError(
                    "The Graph backend needs msal: install "
                    "'outlook-client-mcp[graph]' (or [broker] on Windows)."
                ) from exc
            self._cache = _token_cache(self.config.token_cache)
            self._app = msal.PublicClientApplication(
                self.config.client_id,
                authority=self.config.authority,
                token_cache=self._cache,
                **(
                    {"enable_broker_on_windows": True}
                    if self.broker_enabled
                    else {}
                ),
            )
        return self._app

    def _save(self) -> None:
        """PersistedTokenCache saves itself; FileTokenCache doesn't."""
        if hasattr(self._cache, "save"):
            self._cache.save()

    def _remember(self, home_account_id: str | None) -> None:
        if home_account_id:
            _write_private(self._selection_file, home_account_id)
        else:
            self._selection_file.unlink(missing_ok=True)

    def selected_account(self) -> dict[str, Any]:
        """The one chosen at login, never "the first cached": the cache can
        hold several, and reading the wrong mailbox is worse than an error.
        """
        accounts = self.app.get_accounts()
        if not accounts:
            raise AuthRequiredError(
                "Not signed in to Microsoft 365. Run `outlook-mcp auth login` "
                "in a terminal, then retry."
            )
        try:
            chosen = self._selection_file.read_text(encoding="utf-8").strip()
        except OSError:
            chosen = ""
        for account in accounts:
            if chosen and account.get("home_account_id") == chosen:
                return account
        if len(accounts) == 1 and not chosen:
            return accounts[0]
        raise AuthRequiredError(
            "Several Microsoft 365 accounts are cached and none was chosen. "
            "Run `outlook-mcp auth login` and pick the account to use."
        )

    def _home_id_for(self, claims: dict[str, Any]) -> str | None:
        """home_account_id of the account just signed in. Looked up, not
        rebuilt: for a guest it differs from the token's oid.tid
        (= local_account_id, realm).
        """
        oid, tid = claims.get("oid"), claims.get("tid")
        username = claims.get("preferred_username") or claims.get("upn")
        accounts = self.app.get_accounts()
        for account in accounts:
            if (
                oid
                and account.get("local_account_id") == oid
                and (not tid or account.get("realm") == tid)
            ):
                return account.get("home_account_id")
        by_name = [a for a in accounts if a.get("username") == username]
        return by_name[0].get("home_account_id") if len(by_name) == 1 else None

    def account_key(self) -> str | None:
        """Whose tokens these are; changes on login."""
        return self.selected_account().get("home_account_id")

    def token(self, force_refresh: bool = False) -> str:
        """Refreshes silently, never prompts."""
        result = self.app.acquire_token_silent(
            self.scopes,
            account=self.selected_account(),
            force_refresh=force_refresh,
        )
        self._save()
        if not result or "access_token" not in result:
            detail = (result or {}).get("error_description", "")
            raise AuthRequiredError(
                "The Microsoft 365 sign-in expired or needs consent. Run "
                "`outlook-mcp auth login` again."
                + (f" ({detail.splitlines()[0]})" if detail else "")
            )
        return result["access_token"]

    def login(self, device_code: bool = False, echo: Any = print) -> str:
        """Interactive. Returns the username."""
        app = self.app
        if device_code:
            flow = app.initiate_device_flow(scopes=self.scopes)
            if "user_code" not in flow:
                raise OutlookError(
                    "Device code sign-in failed: "
                    + flow.get("error_description", str(flow))
                )
            echo(flow["message"])
            result = app.acquire_token_by_device_flow(flow)
        else:
            kwargs: dict[str, Any] = {}
            if self.broker_enabled:
                kwargs["parent_window_handle"] = app.CONSOLE_WINDOW_HANDLE
            result = app.acquire_token_interactive(
                self.scopes, prompt="select_account", **kwargs
            )
        self._save()
        if "access_token" not in result:
            raise OutlookError(
                "Sign-in failed: "
                + result.get("error_description", result.get("error", "?"))
            )
        claims = result.get("id_token_claims") or {}
        self._remember(self._home_id_for(claims))
        return str(
            claims.get("preferred_username") or claims.get("upn") or "signed in"
        )

    def logout(self) -> int:
        accounts = self.app.get_accounts()
        for account in accounts:
            self.app.remove_account(account)
        self._save()
        self._remember(None)
        return len(accounts)
