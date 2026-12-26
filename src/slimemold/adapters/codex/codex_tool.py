import copy
import json
import os
import socket
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from slimemold.adapters.codex.codex_transport import parent_pid
from slimemold.runtime.self_exit import peer_pid

TOOL = {
    "name": "exit",
    "description": "After saving state, request graceful exit of this bound Codex launch only.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_THREAD_ID = 128
MAX_PACKET = 1024 * 1024


class OutcomeUnknown(Exception):
    pass


def request(thread: str) -> str:
    server = os.getppid()
    endpoint = Path(os.environ["SLIMEMOLD_CODEX_CHANNEL"])
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(8)
        conn.connect(str(endpoint))
        if peer_pid(conn) != parent_pid(server):
            raise ValueError("channel does not belong to this server's launcher")
        try:
            conn.sendall(json.dumps({"op": "exit", "thread": thread}).encode() + b"\n")
            with conn.makefile("rb") as stream:
                reply = json.loads(stream.readline(1024))
        except (OSError, ValueError, RecursionError) as exc:
            raise OutcomeUnknown("delivery outcome unknown; let the clock verify teardown") from exc
    if reply not in ({"status": "refused"}, {"status": "requested"}):
        raise OutcomeUnknown("invalid acknowledgment; delivery outcome unknown")
    if reply == {"status": "refused"}:
        raise ValueError("launcher could not confirm this tool, binding and terminal")
    return "slimemold exit: requested"


def respond(packet: dict[str, Any], deliver: Callable[[str], str]) -> dict[str, Any] | None:
    if "id" not in packet:
        return None
    response: dict[str, Any] = {"jsonrpc": "2.0", "id": packet["id"]}
    params = packet.get("params", {})
    if not isinstance(params, dict):
        return {**response, "error": {"code": -32602, "message": "invalid params"}}
    match packet.get("method"):
        case "initialize":
            version = params.get("protocolVersion")
            response["result"] = {
                "protocolVersion": version if version in PROTOCOLS else PROTOCOLS[0],
                "serverInfo": {"name": "slimemold", "version": "1"},
                "capabilities": {"tools": {}},
            }
        case "ping":
            response["result"] = {}
        case "tools/list":
            response["result"] = {"tools": [copy.deepcopy(TOOL)]}
        case "tools/call":
            meta = params.get("_meta")
            thread = meta.get("threadId") if isinstance(meta, dict) else None
            try:
                if params.get("name") != "exit" or params.get("arguments", {}) != {}:
                    raise ValueError("exit takes no target or arguments")
                if not isinstance(thread, str) or not thread or len(thread) > MAX_THREAD_ID:
                    raise ValueError("missing native Codex thread identity")
                text, failed = deliver(thread), False
            except OutcomeUnknown as exc:
                text, failed = f"slimemold exit: {exc}", True
            except (OSError, KeyError, ValueError, subprocess.SubprocessError) as exc:
                text, failed = f"slimemold exit: refused: {exc}", True
            response["result"] = {"isError": failed, "content": [{"type": "text", "text": text}]}
        case _:
            response["error"] = {"code": -32601, "message": "method not found"}
    return response


def main() -> None:
    while raw := sys.stdin.buffer.readline(MAX_PACKET + 1):
        if len(raw) > MAX_PACKET:
            return
        try:
            packet = json.loads(raw)
        except (ValueError, RecursionError):
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "parse error"},
                    }
                ),
                flush=True,
            )
            continue
        if (
            not isinstance(packet, dict)
            or packet.get("jsonrpc") != "2.0"
            or not isinstance(packet.get("method"), str)
        ):
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "invalid request"},
                    }
                ),
                flush=True,
            )
            continue
        if reply := respond(packet, request):
            print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
