"""Stdio-to-HTTP bridge for a local MCP server (dev and demo helper).

The research adapter speaks JSON-RPC over HTTP. Some Deep Research servers are
installed as stdio processes, so this module runs the child process, performs
the MCP handshake once, and exposes one plain JSON-RPC POST endpoint that the
existing ``McpClient`` can call.

It uses only the standard library and binds to localhost by default. It is a
transport shim, not a second MCP implementation: the child remains the server
of record for tool schemas and results.
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_DEFAULT_PROTOCOL = "2024-11-05"


class McpBridgeError(RuntimeError):
    """The stdio server failed to start or returned an unreadable response."""


class McpTimeoutError(McpBridgeError):
    """A request outlived its deadline.

    The child is still busy (an agent mid-run keeps calling the model), so the
    bridge kills it rather than letting a timed-out call keep spending tokens.
    """


class McpStdioProcess:
    """A minimal, blocking MCP JSON-RPC client over newline-delimited stdio."""

    def __init__(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        startup_timeout_s: float = 120.0,
        call_timeout_s: float = 1800.0,
        client_name: str = "cfb-upset-bridge",
        client_version: str = "0.1",
    ) -> None:
        self.command = command
        self.cwd = cwd
        self.env = env
        self.startup_timeout_s = startup_timeout_s
        self.call_timeout_s = call_timeout_s
        self.client_name = client_name
        self.client_version = client_version
        self._process: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._next_id = 0
        self._lock = threading.Lock()

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._process is not None:
            return
        process = subprocess.Popen(
            self.command,
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._process = process
        threading.Thread(target=self._read_stdout, args=(process, self._lines), daemon=True).start()
        threading.Thread(target=self._drain_stderr, args=(process,), daemon=True).start()
        try:
            self.request(
                "initialize",
                {
                    "protocolVersion": _DEFAULT_PROTOCOL,
                    "capabilities": {},
                    "clientInfo": {"name": self.client_name, "version": self.client_version},
                },
                timeout=self.startup_timeout_s,
            )
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except Exception:
            self.close()  # do not leave a half-initialised child as "running"
            raise

    def close(self) -> None:
        process, self._process = self._process, None
        # A pump thread for the old child must not write into the next child's
        # queue, so the queue is replaced and captured per thread.
        self._lines = queue.Queue()
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
        except OSError:
            pass
        try:
            process.terminate()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover - unkillable child
                pass

    def restart(self) -> None:
        """Kill the child and start a fresh one (used after a timeout).

        A timed-out tool call leaves the agent running: killing the process is
        the only way to stop it from continuing to call the model.
        """

        self.close()
        self.start()

    def __enter__(self) -> McpStdioProcess:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    # -- requests ----------------------------------------------------------
    def _send(self, message: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise McpBridgeError("MCP stdio process is not running")
        process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
        process.stdin.flush()

    def request(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None
    ) -> Any:
        timeout = self.call_timeout_s if timeout is None else timeout
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params or {},
                }
            )
            return self._wait_for(request_id, method, timeout)

    def _wait_for(self, request_id: int, method: str, timeout: float) -> Any:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpTimeoutError(f"MCP {method} timed out after {timeout:.0f}s")
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise McpTimeoutError(f"MCP {method} timed out after {timeout:.0f}s") from None
            if line is None:
                raise McpBridgeError(f"MCP {method} failed: server closed stdout")
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue  # tolerate a stray non-protocol line
            if not isinstance(message, dict):
                continue
            if message.get("id") != request_id:
                continue  # notifications and unrelated responses
            if message.get("error"):
                error = message["error"]
                detail = error.get("message", error) if isinstance(error, dict) else error
                raise McpBridgeError(f"MCP {method} error: {detail}")
            return message.get("result")

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> Any:
        return self.request(
            "tools/call",
            {"name": name, "arguments": arguments},
            timeout=self.call_timeout_s if timeout is None else timeout,
        )

    # -- pumps -------------------------------------------------------------
    def _read_stdout(self, process: subprocess.Popen[str], lines: queue.Queue[str | None]) -> None:
        if process.stdout is None:
            lines.put(None)
            return
        for line in process.stdout:
            stripped = line.strip()
            if stripped:
                lines.put(stripped)
        lines.put(None)

    def _drain_stderr(self, process: subprocess.Popen[str]) -> None:
        if process.stderr is None:
            return
        for line in process.stderr:
            sys.stderr.write(f"[mcp] {line}")


class Bridge:
    """Map the app's JSON-RPC calls onto one running stdio MCP server."""

    def __init__(self, process: McpStdioProcess) -> None:
        self.process = process

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        request_id = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}
        if request_id is None:
            return None  # notification: nothing to answer
        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": _DEFAULT_PROTOCOL,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "deep-research-bridge", "version": "0.1"},
                }
            elif method == "tools/list":
                result = self.process.request("tools/list", params, timeout=60.0)
            elif method == "tools/call":
                result = self.process.request("tools/call", params)
            elif method == "ping":
                result = {}
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": f"unsupported method {method!r}"},
                }
        except McpTimeoutError as exc:
            # A timed-out research call keeps the agent running (and spending
            # tokens), so replace the child before answering the client.
            try:
                self.process.restart()
            except Exception as restart_exc:  # pragma: no cover - process startup
                sys.stderr.write(f"[bridge] restart after timeout failed: {restart_exc}\n")
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32000, "message": str(exc)},
            }
        except Exception as exc:  # bridge boundary: report, never crash the server
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32000, "message": str(exc)},
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": result}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cfb-upset-mcp-bridge/0.1"

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        if self.path.rstrip("/") in {"", "/healthz"}:
            self._write(200, {"ok": True})
        else:
            self._write(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._write(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700}})
            return
        if not isinstance(payload, dict):
            self._write(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600}})
            return
        response = self.server.bridge.handle(payload)  # type: ignore[attr-defined]
        if response is None:
            self._write(204, None)
        else:
            self._write(200, response)

    def _write(self, status: int, payload: dict[str, Any] | None) -> None:
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write(f"[bridge] {fmt % args}\n")


def make_server(
    process: McpStdioProcess,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), _Handler)
    server.daemon_threads = True
    server.bridge = Bridge(process)  # type: ignore[attr-defined]
    return server


__all__ = ["Bridge", "McpBridgeError", "McpStdioProcess", "McpTimeoutError", "make_server"]
