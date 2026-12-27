"""Argument choices shared by the MCP tools and the CLI. Import-light: the
CLI loads this without server.py.
"""

from typing import Literal

EmailFilter = Literal[
    "all",
    "unread",
    "flagged",
    "today",
    "last_7_days",
    "this_week",  # alias for last_7_days
]
SearchScope = Literal["all", "subject", "sender", "body", "attachments"]
SetupClient = Literal["claude-code", "claude-desktop", "codex", "cursor"]
