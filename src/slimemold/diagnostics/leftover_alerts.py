import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from pathlib import Path

from slimemold.diagnostics.alerts import Alert, exchange
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name
from slimemold.runtime.leftover_sessions import FINDING_LIMIT, HARNESSES, generation
from slimemold.sessions.leftover_inventory import inspect

CONFIG = "leftover-alerts.toml"
STATE = "leftover-alerts.json"
SCAN_TIMEOUT = 5
MAX_KEYS = 4096
KEY_PREFIX = "slimemold-leftover-"
KEY_LIMIT = 384 * 1024
REASONS = {
    "duplicate": "another launch is bound",
    "unbound": "no live binding",
    "ended": "processes remain after the recorded end",
    "finished": "finish requested; still running",
}


def enabled(path: Path) -> bool:
    raw = read_file(path, 1024, follow=True)
    if raw is None:
        return False
    data = tomllib.loads(raw.decode("utf-8"))
    if data.keys() != {"enabled"} or not isinstance(data["enabled"], bool):
        raise ValueError(f"{path.name}: expected only enabled = true or false")
    return data["enabled"]


def load_handled(path: Path) -> set[str]:
    raw = read_file(path, KEY_LIMIT, private=True)
    if raw is None:
        return set()
    try:
        data = json.loads(raw)
        keys = (
            data.get("handled") if isinstance(data, dict) and data.keys() == {"handled"} else None
        )
        if (
            isinstance(keys, list)
            and len(keys) <= MAX_KEYS
            and all(
                isinstance(key, str) and re.fullmatch(rf"{KEY_PREFIX}[0-9a-f]{{64}}", key)
                for key in keys
            )
            and len(set(keys)) == len(keys)
        ):
            return set(keys)
    except (ValueError, RecursionError):
        pass
    raise ValueError("unreadable leftover alert state; left alone")


def save_handled(path: Path, keys: AbstractSet[str]) -> None:
    replace_file(path, json.dumps({"handled": sorted(keys)}) + "\n", durable=True)


def finding_alert(finding: dict[str, object]) -> Alert:
    identifier, agent, harness, reason, launch, live = (
        finding.get(key) for key in ("id", "agent", "harness", "reason", "launch_id", "processes")
    )
    if (
        not isinstance(agent, str)
        or not valid_name(agent)
        or not isinstance(harness, str)
        or harness not in HARNESSES
        or not isinstance(identifier, str)
        or not re.fullmatch(rf"{agent}\.{harness}\.[0-9a-f]{{32}}", identifier)
        or not isinstance(reason, str)
        or reason not in REASONS
        or not isinstance(launch, str)
        or not re.fullmatch(r"[0-9a-f]{8}|[0-9a-f]{32}", launch)
        or not isinstance(live, list)
        or not live
        or any(not isinstance(item, dict) for item in live)
    ):
        raise ValueError("invalid leftover finding")
    for item in live:
        generation(item)
    key = hashlib.sha256(identifier.encode()).hexdigest()
    if reason == "finished":
        task, lead, receipt = (finding.get(field) for field in ("task", "lead", "finish_receipt"))
        if (
            not isinstance(task, str)
            or not task.strip()
            or not isinstance(lead, str)
            or not valid_name(lead)
            or (
                receipt is not None
                and (not isinstance(receipt, str) or not re.fullmatch(r"[0-9a-f]{32}", receipt))
            )
        ):
            raise ValueError("invalid leftover finding")
        close = (
            f"slimemold spore close {receipt}" if receipt is not None else "slimemold spore close"
        )
        text = (
            f"{agent}: leftover {harness} launch {launch} ({REASONS[reason]}; "
            f"task {task}, lead {lead}). Lead closes it with {close}. See slimemold health --json."
        )
    else:
        text = (
            f"{agent}: leftover {harness} launch {launch} ({REASONS[reason]}). "
            "See slimemold health --json."
        )
    return Alert(f"{KEY_PREFIX}{key}", text, 0)


def complete_alerts(report: object) -> list[Alert] | None:
    if not isinstance(report, dict) or report.get("status") != "ok" or report.get("issues") != []:
        return None
    findings = report.get("findings")
    if (
        not isinstance(findings, list)
        or len(findings) > FINDING_LIMIT
        or any(not isinstance(finding, dict) for finding in findings)
    ):
        raise ValueError("invalid leftover findings")
    alerts = [finding_alert(finding) for finding in findings]
    if len({alert.key for alert in alerts}) != len(alerts):
        raise ValueError("duplicate leftover finding")
    return alerts


class ScanUnavailable(RuntimeError):
    def __init__(self, issue: str, message: str):
        super().__init__(message)
        self.issue = issue


def observe(directory: Path, store: Path, env: Mapping[str, str], timeout: float) -> object:
    try:
        with tempfile.TemporaryDirectory(prefix="leftover-alert-", dir=directory.parent) as scratch:
            code, printed, _ = exchange(
                [
                    sys.executable,
                    "-I",
                    "-m",
                    "slimemold.leftover_alerts",
                    str(directory),
                    str(store),
                    scratch,
                ],
                env,
                None,
                timeout,
            )
    except subprocess.TimeoutExpired:
        raise ScanUnavailable(
            "observation_timeout", "leftover-session observation timed out"
        ) from None
    except OSError as exc:
        raise ScanUnavailable(
            "observation_failed", f"leftover-session observation failed: {exc}"
        ) from exc
    if code != 0:
        raise ScanUnavailable("observation_failed", "leftover-session observation failed")
    try:
        return json.loads(printed)
    except (ValueError, RecursionError):
        raise ScanUnavailable(
            "observation_invalid", "invalid leftover-session observation"
        ) from None


if __name__ == "__main__":
    directory, store, scratch_dir = map(Path, sys.argv[1:])
    print(json.dumps(inspect(directory, store, int(time.time()), scratch_dir=scratch_dir)))
