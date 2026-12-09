"""Absolute-path launcher for the ai-orchestrator MCP server (stdio).

Run with the isolated MCP interpreter, from any working directory:

    <repo>\.venv-mcp\Scripts\python.exe <repo>\scripts\orchestrator_mcp.py [--config PATH] [--mcp-config PATH]

It puts the repository root on sys.path itself, so nothing depends on the current directory or on
the package being installed. Protocol messages own stdout; diagnostics go to stderr.
"""

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from orchestrator.mcp_server.server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
