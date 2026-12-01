"""Run the local Deep Research MCP server behind a JSON-RPC HTTP endpoint.

Usage::

    python scripts/deep_research_bridge.py            # http://127.0.0.1:8765/mcp
    DEEP_RESEARCH_BASE_URL=http://127.0.0.1:8765/mcp

The app's ``McpClient`` posts a JSON-RPC envelope and expects JSON back. The
installed Deep Research server is a stdio process, so this script starts it
once, performs the MCP handshake, and translates each POST into one tool call.

Environment:
  DEEP_RESEARCH_MCP_HOME      server checkout (default: ~/.local/share/deep-research-mcp)
  DEEP_RESEARCH_MCP_COMMAND   full command override, shell-split
  DEEP_RESEARCH_MCP_TIMEOUT_S per-call timeout (default: 1800)
"""

from __future__ import annotations

import argparse
import os
import shlex
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cfb_upset.adapters.mcp_bridge import McpStdioProcess, make_server  # noqa: E402

DEFAULT_HOME = Path("~/.local/share/deep-research-mcp").expanduser()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Stdio-to-HTTP bridge for Deep Research MCP")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--home",
        default=os.environ.get("DEEP_RESEARCH_MCP_HOME", str(DEFAULT_HOME)),
        help="Deep Research MCP checkout directory",
    )
    parser.add_argument(
        "--command",
        default=os.environ.get("DEEP_RESEARCH_MCP_COMMAND", ""),
        help="override the server command (shell-split)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("DEEP_RESEARCH_MCP_TIMEOUT_S", "1800")),
        help="per-tool-call timeout in seconds",
    )
    return parser


def server_command(args: argparse.Namespace) -> list[str]:
    if args.command:
        return shlex.split(args.command)
    home = Path(args.home).expanduser()
    python = home / ".venv" / "bin" / "python"
    return [str(python), "deep_research.py"]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    home = Path(args.home).expanduser()
    if not home.is_dir():
        print(f"deep research home not found: {home}", file=sys.stderr)
        return 1
    process = McpStdioProcess(
        server_command(args),
        cwd=str(home),
        call_timeout_s=args.timeout,
    )
    process.start()
    server = make_server(process, host=args.host, port=args.port)
    host, port = server.server_address[:2]
    print(f"deep research bridge listening on http://{host}:{port}/mcp", flush=True)

    def _stop(*_: object) -> None:
        # ``shutdown()`` blocks until ``serve_forever`` returns, so calling it
        # from this (the serving) thread would deadlock the process.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        process.close()
    return 0


if __name__ == "__main__":  # pragma: no cover - process entry point
    raise SystemExit(main())
