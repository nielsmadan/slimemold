import json
import re
from dataclasses import dataclass

from slimemold.fleet_cycle.cycle_record import plain
from slimemold.fleet_cycle.cycle_shutdown import CONTINUES_FOR

LIMIT = 4096
MENTION = b'"request"'


@dataclass(frozen=True)
class Request:
    id: str
    at: int


def parsed(raw: bytes, whole: bool) -> Request | None:
    try:
        data = json.loads(raw.decode("utf-8")) if whole else None
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        if MENTION in raw:
            raise ValueError(f"a request must be one JSON object of at most {LIMIT} bytes")
        return None
    if "request" not in data:
        return None
    if data["request"] != "shutdown":
        raise ValueError(f"unknown request {plain(data['request'])!r}")
    cycle_id, at = data.get("id"), data.get("at")
    if not isinstance(cycle_id, str) or not re.fullmatch(r"[0-9a-f]{32}", cycle_id):
        raise ValueError("id must be 32 lowercase hexadecimal digits")
    if type(at) is not int or at < 0:
        raise ValueError("at must be a time in whole seconds")
    return Request(cycle_id, at)


def refusal(request: Request, now: int) -> str | None:
    if request.at > now:
        return "the marker is dated in the future"
    if now - request.at >= CONTINUES_FOR:
        return "the marker is older than a shutdown notice stays valid"
    return None
