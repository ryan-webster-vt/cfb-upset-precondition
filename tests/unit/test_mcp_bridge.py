"""Stdio-to-HTTP MCP bridge: framing, handshake, and one tool round-trip."""

from __future__ import annotations

import json
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

from cfb_upset.adapters.mcp_bridge import (
    Bridge,
    McpStdioProcess,
    McpTimeoutError,
    make_server,
)

FAKE_SERVER = """
import json, sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    message = json.loads(line)
    if "id" not in message:
        continue
    method = message.get("method")
    if method == "initialize":
        result = {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake", "version": "0"},
        }
    elif method == "tools/list":
        result = {"tools": [{"name": "deep_research", "inputSchema": {}}]}
    elif method == "tools/call":
        question = (message.get("params") or {}).get("arguments", {}).get("question", "")
        result = {
            "content": [{"type": "text", "text": "echo: " + question}],
            "isError": False,
        }
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"],
                          "error": {"code": -32601, "message": "no"}}), flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""


def _post(port: int, payload: dict) -> dict:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/mcp",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read())


def test_stdio_and_http_round_trip(tmp_path: Path) -> None:
    script = tmp_path / "fake_mcp.py"
    script.write_text(FAKE_SERVER, encoding="utf-8")
    process = McpStdioProcess(
        [sys.executable, str(script)],
        startup_timeout_s=10,
        call_timeout_s=10,
    )
    with process:
        direct = process.call_tool("deep_research", {"question": "direct"})
        assert direct["content"][0]["text"] == "echo: direct"

        server = make_server(process, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = int(server.server_address[1])
            init = _post(port, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            assert init["result"]["serverInfo"]["name"] == "deep-research-bridge"

            tools = _post(port, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert tools["result"]["tools"][0]["name"] == "deep_research"

            call = _post(
                port,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "deep_research", "arguments": {"question": "http"}},
                },
            )
            assert call["result"]["content"][0]["text"] == "echo: http"

            missing = _post(port, {"jsonrpc": "2.0", "id": 4, "method": "nope"})
            assert missing["error"]["code"] == -32601
        finally:
            server.shutdown()
            server.server_close()


HANG_SERVER = """
import json, sys, time

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    message = json.loads(line)
    if "id" not in message:
        continue
    method = message.get("method")
    if method == "initialize":
        result = {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "hang", "version": "0"},
        }
    elif method == "tools/call":
        question = (message.get("params") or {}).get("arguments", {}).get("question", "")
        if question == "hang":
            time.sleep(600)  # never answers; only a killed process stops this
            continue
        result = {"content": [{"type": "text", "text": "echo: " + question}], "isError": False}
    else:
        result = {"tools": []}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""


def test_timeout_kills_the_child_and_the_next_call_uses_a_fresh_one(tmp_path: Path) -> None:
    script = tmp_path / "hang_mcp.py"
    script.write_text(HANG_SERVER, encoding="utf-8")
    process = McpStdioProcess(
        [sys.executable, str(script)],
        startup_timeout_s=10,
        call_timeout_s=0.5,
    )
    with process:
        first = process._process
        assert first is not None
        first_pid = first.pid

        response = Bridge(process).handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "deep_research", "arguments": {"question": "hang"}},
            }
        )

        assert response is not None
        assert "timed out" in response["error"]["message"]
        assert first.poll() is not None  # the runaway agent was stopped

        second = process._process
        assert second is not None and second.pid != first_pid
        assert second.poll() is None

        recovered = process.call_tool("deep_research", {"question": "after-restart"})
        assert recovered["content"][0]["text"] == "echo: after-restart"


def test_direct_call_reports_timeouts_but_leaves_the_child_running(tmp_path: Path) -> None:
    """``McpStdioProcess`` stays a transport; only the bridge decides to restart."""

    script = tmp_path / "hang_mcp.py"
    script.write_text(HANG_SERVER, encoding="utf-8")
    process = McpStdioProcess([sys.executable, str(script)], startup_timeout_s=10)
    with process:
        with pytest.raises(McpTimeoutError, match="timed out after 0s"):
            process.call_tool("deep_research", {"question": "hang"}, timeout=0.2)
