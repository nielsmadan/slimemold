from collections.abc import Mapping


def event_message(event: Mapping[str, object]) -> dict[str, object] | None:
    sid = event.get("session_id")
    kind = event.get("hook_event_name")
    if event.get("agent_id") or event.get("agent_type") or not isinstance(sid, str):
        return None
    if kind in ("SessionStart", "SessionEnd", "UserPromptSubmit", "Stop"):
        return {"event": kind, "session": sid}
    args, result = event.get("tool_input"), event.get("tool_response")
    if not (
        kind in ("PreToolUse", "PostToolUse")
        and isinstance(event.get("tool_use_id"), str)
        and event.get("tool_name") == "Bash"
        and isinstance(args, dict)
        and args.get("command") == "slimemold exit"
    ):
        return None
    receipt: dict[str, object] = {"event": kind, "session": sid, "call": event["tool_use_id"]}
    if kind == "PostToolUse":
        if not isinstance(result, dict) or not isinstance(result.get("stdout"), str):
            return None
        receipt["output"] = result["stdout"].strip()
    return receipt
