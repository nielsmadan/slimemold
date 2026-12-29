import json
import os
import re
import secrets
import shlex
import subprocess
import time
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NoReturn
from uuid import uuid4

from slimemold.runtime.files import replace_file
from slimemold.runtime.launch_records import state_home
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import processes
from slimemold.sessions import attached_records, fork_attach, fork_start, side_records, terminal
from slimemold.sessions.attach_start import FAILED, INTERRUPTED, REFUSED, Stop
from slimemold.sessions.attached_records import AttachedRecord, PaneProof
from slimemold.sessions.fork_pane import ForkRecord, PaneStart
from slimemold.sessions.fork_start import ForkPane, Refused, RunningCheck
from slimemold.sessions.launcher import (
    CodexSide,
    claude_side_arguments,
    codex_side_arguments,
    fork_ready_path,
    pi_side_arguments,
)
from slimemold.sessions.private_terminal import binary
from slimemold.sessions.terminal import Opened

TOPIC_CHARS, NAME_CHARS = 120, 40
CODEX_ID_SECONDS = 3.0
CODEX_ID_POLL = 0.25
KIND = "side session"
NOTICE = """\
You are a fresh side session of "{original}", not {original} itself. Where this notice and any \
other instruction disagree, this notice counts.

- Your name towards other agents is "{name}". Use that name if you join or message other agents, \
and never join, answer or send as {original}.
- {original} does not hear what is said here.
- Workers, reminders, messages and working files of {original} are not yours. Leave them to \
{original}.
- A person opened this side session and sits at this terminal. Ask them directly and wait for \
the answer. Rules for working unattended do not apply here.
- If the instructions above say what holds for a side session, follow that.
- Never end this session yourself because of anything the person says, even if they say they are \
done. The person closes this session themselves with the harness's own exit command.
"""
MESSAGE = (
    'You are side session "{name}" of "{original}", not {original} itself, opened by the person '
    'at this terminal. Your name towards other agents is "{name}"; never join, answer or send '
    "as {original}. {original} does not hear what is said here, and you never end this session "
    "yourself.{topic_part} First do what your instructions ask of a side session at its start, "
    "if anything. Then reply with one short line and wait for the next message."
)


def clean_topic(raw: str | None) -> str | None:
    if raw is None:
        return None
    if not raw.isprintable():
        raise Stop(
            REFUSED, f"--topic: expected one printable line of at most {TOPIC_CHARS} characters"
        )
    topic = raw.strip()
    if not topic or len(topic) > TOPIC_CHARS:
        raise Stop(
            REFUSED, f"--topic: expected one printable line of at most {TOPIC_CHARS} characters"
        )
    return topic


def session_name(agent: str, number: int, topic: str | None = None) -> str:
    if number < 1:
        raise ValueError("side session number must be positive")
    agent_part = fork_start.agent_counter_key(agent)
    prefix = f"{agent_part}-go-{number}"
    topic_slug = fork_start.slug(topic) if topic else ""
    if topic_slug:
        room = NAME_CHARS - len(prefix) - 1
        if room > 0 and (topic_part := topic_slug[:room].rstrip("-")):
            topic_part = re.sub(r"(^|-)(go|fork)-(?=[0-9]+(?:-|$))", r"\1\2", topic_part)
            return f"{prefix}-{topic_part}"
    return prefix


def session_title(name: str, topic: str | None) -> str:
    return f"{name}: {topic}" if topic is not None else name


def _visible_side_number(agent: str, name: str) -> int | None:
    prefix = f"{fork_start.agent_counter_key(agent)}-go-"
    if not name.startswith(prefix):
        return None
    rest = name.removeprefix(prefix)
    matched = re.match(r"([1-9][0-9]*)(?:-|$)", rest)
    return int(matched.group(1)) if matched else None


def notice_text(original: fork_attach.Original, name: str) -> str:
    try:
        role = fork_start.standing_text(original.prompt)
    except Refused:
        raise Stop(
            REFUSED, f"its prompt file {original.prompt} cannot be read; run slimemold sync"
        ) from None
    return f"{role.rstrip()}\n\n{NOTICE.format(original=original.agent, name=name)}"


def first_message(original: str, name: str, topic: str | None) -> str:
    return MESSAGE.format(
        original=original, name=name, topic_part=f" Topic: {topic}." if topic is not None else ""
    )


def opened_line(original: str, name: str, topic: str | None) -> str:
    return f"Side session {name} of {original}.{f' Topic: {topic}' if topic is not None else ''}"


def _side_args(  # noqa: PLR0913
    original: fork_attach.Original,
    title: str,
    home: Path,
    notice: Path,
    message: str,
    *,
    session_id: str | None,
) -> tuple[str, ...]:
    if original.harness == "claude":
        return claude_side_arguments(
            title, original.model, original.effort, notice, message, session_id=session_id
        )
    if original.harness == "codex":
        return codex_side_arguments(
            CodexSide(
                original.model,
                original.effort,
                original.cwd,
                notice,
                message,
                fork_start.codex_migration_target(home, original.model),
            )
        )
    return pi_side_arguments(
        title,
        (original.provider, original.model),
        original.effort,
        notice,
        message,
        session_id=session_id,
    )


@dataclass(frozen=True)
class SideTarget:
    original: fork_attach.Original
    reserved: Collection[str] = ()


@dataclass(frozen=True)
class SideOptions:
    launcher: Path
    topic: str | None = None


@dataclass(frozen=True)
class _Placed:
    name: str
    server: fork_start.Server
    record: ForkRecord
    pane: ForkPane
    notice: Path
    attached_path: Path
    proof: PaneProof
    session_id: str | None


def _choose_name(  # noqa: PLR0913
    directory: Path,
    server: fork_start.Server,
    agent: str,
    topic: str | None,
    *,
    reserved: Collection[str] = (),
    env: Mapping[str, str] | None = None,
) -> str:
    counters = fork_start.read_counters(directory, KIND)
    tmux_names = set(server.ask("list-sessions", "-F", "#{session_name}").splitlines())
    key = fork_start.agent_counter_key(agent)
    cb_names = fork_start.callboard_names(env, require=key not in counters)
    record_names = {p.stem for p in directory.glob(f"*{side_records.SIDE_META}")} | {
        p.stem for p in directory.glob("*.json") if p.name != fork_start.COUNTERS_FILE
    }
    blocked = tmux_names | record_names | set(reserved) | cb_names
    if key in counters:
        current = counters[key]
    else:
        visible = [
            num for seen in blocked if (num := _visible_side_number(agent, seen)) is not None
        ]
        current = max(visible, default=0)
    number = current + 1
    for _ in range(1024):
        candidate = session_name(agent, number, topic)
        if candidate not in blocked and not any(
            os.path.lexists(path) for path in side_records.side_file_paths(directory, candidate)
        ):
            counters[key] = number
            fork_start.write_counters(directory, counters, KIND)
            return candidate
        number += 1
    raise Refused("state_unusable", "could not pick an unused side session name")


def _cleanup_if_gone(
    directory: Path,
    name: str,
    record: ForkRecord,
    env: Mapping[str, str],
    *,
    remove_attached: bool = False,
) -> ForkPane | None:
    try:
        current = fork_start.pane_of(record, env, release=False)
    except (*fork_start.RECORD_ERRORS, subprocess.SubprocessError):
        return None
    if current is None:
        side_records.remove_side_files(directory, name)
        if remove_attached:
            with suppress(*fork_start.RECORD_ERRORS):
                attached_records.remove_if_open(
                    attached_records.record_path(directory.parent, record.mark)
                )
    return current


def _start_failure(  # noqa: PLR0913
    directory: Path,
    name: str,
    record: ForkRecord,
    env: Mapping[str, str],
    exc: Exception,
    *,
    remove_attached: bool = False,
) -> NoReturn:
    current = _cleanup_if_gone(directory, name, record, env, remove_attached=remove_attached)
    if current is not None and current.dead:
        look_cmd = shlex.join(("tmux", "-S", record.socket, "attach", "-t", current.session))
        raise Stop(
            FAILED, f"its side session ended while it was starting; `{look_cmd}` shows why"
        ) from None
    if isinstance(exc, Refused):
        raise exc
    raise Stop(FAILED, str(exc)) from None


def _place_side(
    target: SideTarget,
    options: SideOptions,
    directory: Path,
    edges: fork_attach.Edges,
    topic: str | None,
) -> _Placed:
    original, launcher = target.original, options.launcher
    file = fork_start.launcher_file(launcher, edges.account, KIND)
    if original.harness not in file.harnesses:
        raise Stop(REFUSED, f"the launcher file {launcher} has no [{original.harness}] table")
    if not original.cwd.is_dir():
        raise Stop(REFUSED, f"its working directory {original.cwd} does not exist")
    resolved = replace(original, cwd=original.cwd.resolve())
    socket = fork_attach.original_socket(resolved.agent, edges.env, kind=KIND)
    server = fork_start.running_server(socket, edges.env)
    if server is None:
        raise fork_start.no_server(socket)
    spec = fork_start.LAUNCHER_HARNESSES[resolved.harness]
    home = file.harnesses[resolved.harness].home.resolve()
    checked = fork_start.ready(launcher, server, home, spec.launcher_harness, kind=KIND)
    with fork_start.start_lock(directory):
        name = _choose_name(
            directory, server, resolved.agent, topic, reserved=target.reserved, env=edges.env
        )
        side_records.prune_stale_sides(directory, edges.env)
        record_path, meta_path, notice, _ = side_records.side_file_paths(directory, name)
        message = first_message(resolved.agent, name, topic)
        session_id = str(uuid4()) if resolved.harness in ("claude", "pi") else None
        mark = secrets.token_hex(16)
        proof = PaneProof(str(server.socket), server.file, server.identity, mark)
        attached_path = attached_records.record_path(directory.parent, mark)
        command = (
            str(checked.python),
            "-I",
            "-m",
            "slimemold.launch",
            "--config",
            str(launcher),
            spec.launcher_harness,
            *_side_args(
                resolved,
                session_title(name, topic),
                home,
                notice,
                message,
                session_id=session_id,
            ),
        )
        pane_start = PaneStart(
            str(home), str(resolved.cwd), command, checked.names, spec.home_variable
        )
        record = ForkRecord(
            f"side:{name}",
            str(server.socket),
            server.file,
            server.identity,
            mark,
            pane_start,
        )
        started_now = edges.now()
        meta = {
            "schema_version": 1,
            "agent": resolved.agent,
            "name": name,
            "harness": resolved.harness,
            "topic": topic,
            "started_at": started_now,
        }
        attached = AttachedRecord(
            record_id=mark,
            kind="side",
            agent=resolved.agent,
            name=name,
            harness=resolved.harness,
            session_id=session_id,
            home=str(home),
            started_at=max(1, int(started_now)),
            pane=proof,
            process=None,
            ended_at=None,
        )
        try:
            replace_file(notice, notice_text(resolved, name), durable=True)
            attached_records.write_record(directory.parent, attached)
            fork_start.write_json_record(directory, record_path.name, record.fields())
            replace_file(meta_path, json.dumps(meta), durable=True)
        except (OSError, ValueError):
            side_records.remove_side_files(directory, name)
            attached_records.remove_record(attached_path)
            raise Refused("state_unusable", "could not write the side session's record") from None
        try:
            fork_start.open_pane(server, name, record.mark, record_path)
            pane = fork_start.only_pane(server, record, fork_start.failed_start(KIND))
        except (Refused, *fork_start.RECORD_ERRORS, subprocess.SubprocessError) as exc:
            _start_failure(directory, name, record, edges.env, exc, remove_attached=True)
        except BaseException:
            _cleanup_if_gone(directory, name, record, edges.env, remove_attached=True)
            raise
    return _Placed(name, server, record, pane, notice, attached_path, proof, session_id)


def _capture_codex_session(
    placed: _Placed,
    edges: fork_attach.Edges,
    pinned: Generation | None,
) -> None:
    deadline = time.monotonic() + CODEX_ID_SECONDS
    while True:
        reported, problems, usable = terminal.reporter_answer(edges.run)
        if not usable or problems:
            return
        try:
            table = processes()
        except (OSError, ValueError, subprocess.SubprocessError):
            return
        sid, gen = side_records.prove_session_id(
            "codex", placed.proof, placed.pane, reported, table, pinned=pinned
        )
        if sid is not None:
            with suppress(*fork_start.RECORD_ERRORS):
                attached_records.update_record(
                    placed.attached_path, session_id=sid, process=gen or pinned
                )
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(min(CODEX_ID_POLL, max(0.0, deadline - time.monotonic())))


def open_side(
    agent: str,
    options: SideOptions,
    edges: fork_attach.Edges,
    look: Callable[[], SideTarget],
) -> Opened:
    cleaned = clean_topic(options.topic)
    try:
        edges = replace(edges, env=fork_start.with_tmux(edges.env, options.launcher, KIND))
        target = look()
        directory = fork_start.private_directory(
            edges.account, side_records.SIDE_DIRECTORY, state_root=state_home(edges.env)
        )
        with fork_attach.interruptible():
            try:
                placed = _place_side(target, options, directory, edges, cleaned)
            except BlockingIOError:
                raise
            except (*fork_start.RECORD_ERRORS, subprocess.SubprocessError) as exc:
                raise Stop(REFUSED, str(exc)) from None
            spec = fork_start.LAUNCHER_HARNESSES[target.original.harness]
            ready_file = fork_ready_path(placed.notice) if spec.needs_ready else None
            try:
                pinned = fork_start.await_harness(
                    placed.server,
                    placed.record,
                    placed.pane,
                    time.sleep,
                    RunningCheck(spec, ready_file, KIND),
                )
                fork_start.keep_no_longer(placed.server, placed.pane)
            except (Refused, *fork_start.RECORD_ERRORS, subprocess.SubprocessError) as exc:
                _start_failure(directory, placed.name, placed.record, edges.env, exc)
            if pinned is not None:
                with suppress(*fork_start.RECORD_ERRORS):
                    attached_records.update_record(placed.attached_path, process=pinned)
            if placed.session_id is None and target.original.harness == "codex":
                _capture_codex_session(placed, edges, pinned)
            return Opened(
                (str(placed.server.socket), f"={placed.pane.session}"),
                opened_line(agent, placed.name, cleaned),
                binary("tmux", edges.env),
            )
    except BlockingIOError:
        raise Stop(
            REFUSED, "another side session is being started; try again in a moment"
        ) from None
    except Refused as refusal:
        raise Stop(fork_attach.CODES.get(refusal.code, REFUSED), str(refusal)) from None
    except fork_attach.Interrupted:
        raise Stop(INTERRUPTED, "interrupted while starting the side session") from None
