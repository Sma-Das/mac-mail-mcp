"""Backends: classic Outlook over COM, or Microsoft 365 over Graph."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from ..config import Config
from .base import NotFoundError, OutlookError

if TYPE_CHECKING:
    from .com import ComBackend
    from .graph import GraphBackend

    AnyBackend = ComBackend | GraphBackend

__all__ = [
    "NotFoundError",
    "OutlookError",
    "classic_outlook_installed",
    "create_backend",
]


def classic_outlook_installed() -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        winreg.OpenKey(
            winreg.HKEY_CLASSES_ROOT, r"Outlook.Application\CLSID"
        ).Close()
    except OSError:
        return False
    return True


def create_backend(config: Config) -> AnyBackend:
    """``auto`` prefers classic Outlook."""
    choice = config.backend
    if choice == "auto":
        if classic_outlook_installed():
            choice = "com"
        elif config.graph.client_id:
            choice = "graph"
        else:
            raise OutlookError(
                "No Outlook backend available. On Windows with classic "
                "Outlook nothing needs configuring; otherwise set "
                "OUTLOOK_MCP_CLIENT_ID (see the README's 'Graph setup') "
                "to use Microsoft Graph."
            )
    if choice == "com":
        from .com import ComBackend

        return ComBackend(config)
    from .graph import GraphBackend

    return GraphBackend(config)
