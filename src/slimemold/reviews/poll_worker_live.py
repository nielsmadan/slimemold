from collections.abc import Mapping

from slimemold.reviews.poll_worker import Holder
from slimemold.runtime.callboard_routes import Roster
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import inventory, rows
from slimemold.spores.attempt_readiness import (
    TRANSPORTS,
    Call,
    harness_process,
    reports_generation,
    service,
)


class Gone(Exception):
    pass


def running(holder: Holder, table: Mapping[int, Process]) -> str | None:
    pins = holder.launch.processes
    if any(not Generation(pin.pid, pin.started_at).live(table) for pin in pins):
        raise Gone("a pinned process of its holder has exited")
    return holder.launch.process_mismatch(table, phase="delivery")


def joined(holder: Holder, roster: Roster | None) -> str | None:
    if roster is None:
        return "Callboard has no store"
    if roster.routes.get(holder.handle) != holder.session:
        return "its handle does not route to its session on Callboard"
    if sum(route == holder.session for route in roster.routes.values()) != 1:
        return "its session has more than one Callboard handle"
    return None


def routed(call: Call, holder: Holder) -> str | None:
    harness, sid = holder.launch.key[1], holder.session
    if not reports_generation(call, harness, sid, harness_process(holder.launch)):
        return "its session is not reported by its harness"
    names = rows(service(call, "bellhop", "agents", "--read-only"), "agents")
    if any(entry.get("agent") in (holder.handle, sid) for entry in names):
        return "a named Bellhop agent overlaps its handle or session"
    listed = service(call, "bellhop", "sessions", "--read-only", "--session", sid)
    found = [r for r in inventory(listed, "sessions") if r.get("session_id") == sid]
    if len(found) != 1:
        return "Bellhop does not list its session exactly once"
    if found[0].get("harness") != harness or found[0].get("agent") is not None:
        return "its session has a different Bellhop route"
    if found[0].get("reachable") is not True or found[0].get("route") not in TRANSPORTS[harness]:
        return "its session is not reachable over its own transport"
    return None


def absent(
    call: Call, holder: Holder, roster: Roster | None, table: Mapping[int, Process]
) -> str | None:
    return running(holder, table) or joined(holder, roster) or routed(call, holder)
