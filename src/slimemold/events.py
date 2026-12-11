import json
from collections.abc import Mapping


def render(event: Mapping[str, object], at: float) -> str:
    return json.dumps({**event, "at": int(at)})
