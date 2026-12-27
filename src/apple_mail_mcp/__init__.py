"""Apple Mail MCP server and CLI: disk-first reads, FTS5 body search."""

from .cli import main
from .server import mcp

__all__ = ["main", "mcp"]
