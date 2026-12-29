import json
import os
import signal
import subprocess
import sys
import time
from contextlib import closing as closing_connection
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit


def write(path: str, data: object) -> None:
    temporary = Path(path + ".tmp")
    temporary.write_text(json.dumps(data))
    temporary.replace(path)


args = sys.argv[1:]
assert args[0] == "--settings"
settings = json.loads(args[1])
assert args[2] == "--model" and args[4] == "--effort" and args[6] == "--fixture-role"
model, effort, role = args[3], args[5], Path(args[7])
assert args[8] == "--session-id" and args[10] == "--mcp-config" and args[12] == "--"
session = args[9]
relay = Path(args[11])
assert relay.is_absolute()
assert json.loads(relay.read_text()) == {
    "mcpServers": {"bellhop": {"command": "bellhop", "args": ["_relay"]}}
}
assert relay.stat().st_mode & 0o777 == 0o600
assert os.isatty(0)
info = {
    "agent": role.stem,
    "session": session,
    "pid": os.getpid(),
    "harness": "claude",
    "model": model,
    "effort": effort,
    "role": str(role),
    "relay": str(relay),
    "brief": args[13],
    "home": os.environ["CLAUDE_CONFIG_DIR"],
    "inherited": "FIXTURE_EXTRA" in os.environ,
}


def post(kind: str, **fields: object) -> None:
    url = settings["hooks"][kind][0]["hooks"][0]["url"]
    data = json.dumps({"hook_event_name": kind, "session_id": info["session"], **fields}).encode()
    endpoint = urlsplit(url)
    assert endpoint.scheme == "http" and endpoint.hostname == "127.0.0.1"
    with closing_connection(HTTPConnection(endpoint.hostname, endpoint.port, timeout=5)) as http:
        http.request("POST", endpoint.path, data, {"Content-Type": "application/json"})
        reply = http.getresponse()
        assert reply.status == 200
        reply.read()


def closing(*_: object) -> None:
    with Path("shutdowns").open("a") as record:
        record.write(str(info["session"]) + "\n")


signal.signal(signal.SIGTERM, closing)
assert "SessionStart" not in settings["hooks"]
assert settings["hooks"]["Notification"][0]["matcher"] == "idle_prompt"
write("native.json", info)
while not Path("stop").exists():
    if Path("allow-exit").exists() and Path("shutdowns").exists():
        break
    if Path("switch").exists():
        post("SessionEnd", reason="clear")
        info["session"] = Path("switch").read_text()
        Path("switch").unlink()
        post("UserPromptSubmit")
        post("Stop", background_tasks=[], session_crons=[])
        post("Notification", notification_type="idle_prompt")
        write("native.json", info)
    if Path("command.json").exists():
        command = json.loads(Path("command.json").read_text())
        Path("command.json").unlink()
        post("UserPromptSubmit")
        argv = (
            ["callboard", *command[1:]]
            if command[0] == "callboard"
            else [sys.executable, "-I", "worker-command.py", *command]
        )
        result = subprocess.run(argv, capture_output=True, text=True, timeout=25, check=False)
        write("reply.json", [result.returncode, result.stdout, result.stderr])
        # The controller can hold the native Stop until after it has queued the receipt.
        finish = command[:2] == ["spore", "finish"]
        ready = command[:2] == ["spore", "answer"]
        joined = command[:2] == ["callboard", "join"] and Path("hold-join").exists()
        held = finish or (ready and Path("hold-ready").exists()) or joined
        if held:
            while not Path("allow-stop").exists() and not Path("stop").exists():
                time.sleep(0.025)
        post("Stop", background_tasks=[], session_crons=[])
        if held:
            Path("finish-stop" if finish else "join-stop" if joined else "ready-stop").touch()
            while not Path("allow-idle").exists() and not Path("stop").exists():
                time.sleep(0.025)
        post("Notification", notification_type="idle_prompt")
        if ready:
            Path("ready-idle").touch()
    time.sleep(0.025)
