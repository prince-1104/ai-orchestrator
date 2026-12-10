"""stdio entrypoint: ``python -m orchestrator.mcp_server`` (run with the isolated MCP environment).

Protocol messages own stdout. Everything else (logging, SDK diagnostics) goes to stderr; nothing in
the harness prints to stdout outside the CLI. No HTTP listener is ever opened.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator.mcp_server", description="ai-orchestrator MCP server (stdio)")
    parser.add_argument("--config", help="orchestrator config JSON (default: normal discovery)")
    parser.add_argument("--mcp-config", help="MCP settings JSON (default: config/mcp.json)")
    parser.add_argument("--log-file", help="also append operational logs to this file")
    parser.add_argument("--check", action="store_true", help="validate configuration, print a one-line summary to "
                                                           "stderr and exit (no server)")
    args = parser.parse_args(argv)

    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if args.log_file:
        Path(args.log_file).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    from ..config import load_config
    from ..errors import ConfigError
    from .settings import load_settings

    try:
        config = load_config(args.config)
        settings = load_settings(args.mcp_config)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    from .service import OrchestratorService

    service = OrchestratorService(config, settings)
    if args.check:
        print(f"ok: config={config.path} mcp_settings={settings.path} state={config.state_dir}", file=sys.stderr)
        return 0
    from .tools import build_server

    from ..engineering.service import EngineeringService

    engineering = EngineeringService(service)
    server = build_server(service, engineering)
    import atexit

    atexit.register(lambda: engineering.shutdown("server_shutdown", join_seconds=20))
    logging.getLogger("orchestrator.mcp").info("starting stdio server (live execution: %s)",
                                               "operator sessions only" if settings.live_execution_enabled else "off")
    server.run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
