from collections.abc import Mapping
from pathlib import Path

from slimemold.config.service_policy import StartDecision
from slimemold.runtime.self_exit import Process, ancestors
from slimemold.sessions.terminal import bound_sessions


def calling_agent(store: Path, pid: int, table: Mapping[int, Process]) -> str | None:
    chain = ancestors(pid, table)
    bound = bound_sessions(store)
    by_owner: dict[int, list[str]] = {}
    for agent, binding in sorted(bound.items()):
        if binding.owner is None:
            raise ValueError("a live binding has no recorded process")
        by_owner.setdefault(binding.owner, []).append(agent)
    for ancestor in chain:
        agents = by_owner.get(ancestor)
        if not agents:
            continue
        if len(agents) > 1:
            raise ValueError("two live bindings share a recorded process")
        return agents[0]
    return None


def pause_refusal(pause: StartDecision, *, paused: bool) -> str | None:
    if pause.decision == "unavailable":
        return f"the pause could not be checked ({pause.reason}); repair that first"
    if paused and pause.decision != "paused":
        return f"starts are not paused ({pause.reason}); set the pause first"
    if not paused and pause.decision != "allowed":
        return f"starts are still paused ({pause.reason}); lift the pause first"
    return None


def refusal(typed: bool, agent: str | None, pause: StartDecision, *, paused: bool) -> str | None:
    if not typed:
        return "standard input is not a terminal; run it yourself from one"
    if agent is not None:
        return f"it was started from inside an agent's session ({agent}); run it yourself"
    return pause_refusal(pause, paused=paused)


def restart_grant_refusal(reason: str) -> str:
    return (
        f"the restart grant could not be read ({reason}); repair /etc/slimemold/restart.toml first"
    )


def restart_refusal(
    typed: bool,
    agent: str | None,
    pause: StartDecision,
    *,
    callers: frozenset[str],
    target: str | None,
) -> str | None:
    if agent is None:
        return refusal(typed, None, pause, paused=False)
    if agent not in callers:
        return (
            f"agent {agent} is not listed under callers in /etc/slimemold/restart.toml; "
            "run it yourself from a terminal"
        )
    if target is None:
        return f"agent {agent} may restart one other agent, not --all"
    if target == agent:
        return f"agent {agent} may not restart itself; name another agent"
    return pause_refusal(pause, paused=False)
