import socket
import sqlite3
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path

from slimemold.reviews import poll_stalled, task_list, work
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.layout import Agent
from slimemold.runtime.leftover_sessions import StoreVersion, dispatch_attempt
from slimemold.runtime.self_exit import processes
from slimemold.sessions import terminal
from slimemold.spores.attempt_snapshot import Snapshot, Version, read_snapshot, read_version

REPORT_SECONDS = 5
READ_SECONDS = task_list.SECONDS + REPORT_SECONDS + terminal.PROCESS_TIMEOUT + 1
Generation = tuple[str, tuple[int, datetime]]


def generation_rows(reported: terminal.Reported) -> dict[Generation, list[terminal.Record]]:
    grouped: dict[Generation, list[terminal.Record]] = {}
    for (harness, _), rows in reported.items():
        for row in rows:
            pin = terminal.reported_process(terminal.part(row, "process"))
            if row.get("running") is False or pin is None:
                continue
            pid, started = pin
            try:
                identity = pid, datetime.fromisoformat(started)
            except ValueError:
                continue
            grouped.setdefault((harness, identity), []).append(row)
    return grouped


@dataclass(frozen=True)
class Evidence:
    bound: Mapping[str, terminal.Binding]
    table: terminal.Table
    reporter: terminal.Reported
    hostname: str
    now: int
    generations: Mapping[Generation, Sequence[terminal.Record]]

    def idle_since(self, binding: terminal.Binding) -> int | None:
        identity = terminal.process_identity(binding)
        rows = () if identity is None else self.generations.get((binding.harness, identity), ())
        since = 0
        for row in rows:
            if (
                row.get("running") is not True
                or row.get("phase") != "idle"
                or not no_subagents(row)
                or not terminal.local_report(row, terminal.part(row, "process"), self.hostname)
            ):
                return None
            observed_at = work.timestamp(row.get("observedAt"))
            if observed_at is None or observed_at < 0:
                return None
            since = max(since, observed_at)
        return since if rows else None

    def managed(self, agent: Agent) -> poll_stalled.Session:
        binding = self.bound.get(agent.name)
        if binding is None:
            return poll_stalled.Session(terminal.NOT_RUNNING)
        harnesses = {engine.harness for engine in agent.engines}
        if binding.harness not in harnesses or not terminal.process_matches(binding, self.table):
            return poll_stalled.Session(terminal.UNKNOWN)
        row = terminal.its_record(binding, self.reporter)
        if row is None or binding.session_id is None:
            return poll_stalled.Session(terminal.UNKNOWN)
        native = terminal.native_binding(binding.harness, binding.session_id, row, self.hostname)
        if native is None or terminal.process_identity(native) != terminal.process_identity(
            binding
        ):
            return poll_stalled.Session(terminal.UNKNOWN)
        since = self.idle_since(native)
        return poll_stalled.Session(
            "idle" if since is not None else terminal.UNKNOWN,
            since,
            present=True,
            session_id=binding.session_id,
        )

    def busy_owners(self, snapshot: Snapshot, hours: int) -> frozenset[str]:
        labels = terminal.dispatch_labels(snapshot, self.table)
        busy: set[str] = set()
        for raw in snapshot["attempts"]:
            attempt = dispatch_attempt(raw)
            lead = str(raw["lead"])
            if (worker := work.worker_state(raw, attempt, self.table, self.now)) is None:
                if (
                    attempt.start
                    and not (attempt.start.roots or attempt.generations)
                    and not (
                        attempt.state == "verified_exit"
                        or "exited" in (raw.get("retirement"), raw.get("failed_start_retirement"))
                    )
                ):
                    busy.add(lead)
                continue
            if worker[0] == "starting" or attempt.key is None or attempt.session is None:
                busy.add(lead)
                continue
            key = (attempt.key[1], attempt.session)
            label, rows = labels.get(key), self.reporter.get(key, ())
            if label is None or len(rows) != 1:
                busy.add(lead)
                continue
            row = rows[0]
            native = terminal.native_binding(*key, row, self.hostname)
            if not (
                native is not None
                and native.owner == label[0].pid
                and terminal.process_matches(native, self.table)
                and poll_stalled.quiet(self.idle_since(native), self.now, hours)
            ):
                busy.add(lead)
        return frozenset(busy)


def no_subagents(row: terminal.Record) -> bool:
    count = terminal.part(row, "activity").get("subagents")
    return type(count) is int and count == 0


@dataclass(frozen=True)
class Observation:
    observation_time: int
    activity: poll_stalled.Activity
    store: Path
    bindings: StoreVersion
    state: Path
    dispatch: Version

    def current(self) -> bool:
        return (
            terminal.bindings_unchanged(self.store, self.bindings)
            and read_version(self.state) == self.dispatch
        )


def observe(
    agents: Sequence[Agent], state: Path, env: Mapping[str, str], hours: int | None, deadline: float
) -> Observation | None:
    try:
        store = binding_store(env)
        version, bound = terminal.binding_snapshot(store, include_starting=True)
        snapshot = read_snapshot(state)
        if (
            snapshot is None
            or deadline - time.monotonic() < REPORT_SECONDS + terminal.PROCESS_TIMEOUT
        ):
            return None
        reported, problems, usable = terminal.reporter_answer(
            partial(terminal.command, timeout=REPORT_SECONDS, env=env)
        )
        if not usable or problems or deadline - time.monotonic() < terminal.PROCESS_TIMEOUT:
            return None
        hostname = socket.gethostname()
        evidence = Evidence(
            bound,
            processes(),
            reported,
            hostname,
            int(time.time()),
            generation_rows(reported),
        )
        activity = poll_stalled.Activity(
            {agent.name: evidence.managed(agent) for agent in agents},
            evidence.busy_owners(snapshot, hours) if hours is not None else frozenset(),
        )
        answer = Observation(evidence.now, activity, store, version, state, snapshot["version"])
        return answer if answer.current() else None
    except (
        OSError,
        sqlite3.Error,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
        subprocess.SubprocessError,
    ):
        return None
