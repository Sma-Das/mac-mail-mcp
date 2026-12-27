"""PyInstaller entry point for the standalone outlook-mcp executable."""

import sys

from outlook_mcp.cli import main

if __name__ == "__main__":
    sys.exit(main())
