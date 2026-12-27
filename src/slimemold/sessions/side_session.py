import json
import os
import re
import secrets
import shlex
import subprocess
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NoReturn

from slimemold.runtime.files import replace_file
from slimemold.runtime.launch_records import state_home
from slimemold.sessions import fork_attach, fork_start, side_records
from slimemold.sessions.attach_start import FAILED, INTERRUPTED, REFUSED, Stop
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

TOPIC_CHARS, NAME_CHARS, AGENT_CAP, SUFFIX_CHARS = 120, 40, 24, 4
ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
MAX_NAME_TRIES = 16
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


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def session_name(agent: str, topic: str | None, *, suffix: str | None = None) -> str:
    agent_slug, topic_slug = _slug(agent), _slug(topic) if topic else ""
    tag = suffix or "".join(secrets.choice(ALPHABET) for _ in range(SUFFIX_CHARS))
    if topic_slug:
        limit = AGENT_CAP if len(agent_slug) + SUFFIX_CHARS + 3 > NAME_CHARS else len(agent_slug)
        agent_part = agent_slug[:limit].rstrip("-")
        if topic_part := topic_slug[: NAME_CHARS - len(agent_part) - 2 - SUFFIX_CHARS].rstrip("-"):
            return f"{agent_part}-{topic_part}-{tag}"
    return f"{agent_slug[: NAME_CHARS - 1 - SUFFIX_CHARS].rstrip('-')}-{tag}"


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


def _side_args(
    original: fork_attach.Original, name: str, home: Path, notice: Path, message: str
) -> tuple[str, ...]:
    if original.harness == "claude":
        return claude_side_arguments(name, original.model, original.effort, notice, message)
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
        name, (original.provider, original.model), original.effort, notice, message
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


def _choose_name(
    directory: Path,
    server: fork_start.Server,
    agent: str,
    topic: str | None,
    reserved: Collection[str] = (),
) -> str:
    existing = set(server.ask("list-sessions", "-F", "#{session_name}").splitlines()) | set(
        reserved
    )
    for _ in range(MAX_NAME_TRIES):
        candidate = session_name(agent, topic)
        if candidate not in existing and not any(
            os.path.lexists(path) for path in side_records.side_file_paths(directory, candidate)
        ):
            return candidate
    raise Refused("state_unusable", "could not pick an unused side session name")


def _cleanup_if_gone(
    directory: Path, name: str, record: ForkRecord, env: Mapping[str, str]
) -> ForkPane | None:
    try:
        current = fork_start.pane_of(record, env, release=False)
    except (*fork_start.RECORD_ERRORS, subprocess.SubprocessError):
        return None
    if current is None:
        side_records.remove_side_files(directory, name)
    return current


def _start_failure(
    directory: Path,
    name: str,
    record: ForkRecord,
    env: Mapping[str, str],
    exc: Exception,
) -> NoReturn:
    current = _cleanup_if_gone(directory, name, record, env)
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
        side_records.prune_stale_sides(directory, edges.env)
        name = _choose_name(directory, server, resolved.agent, topic, target.reserved)
        record_path, meta_path, notice, _ = side_records.side_file_paths(directory, name)
        message = first_message(resolved.agent, name, topic)
        command = (
            str(checked.python),
            "-I",
            "-m",
            "slimemold.launch",
            "--config",
            str(launcher),
            spec.launcher_harness,
            *_side_args(resolved, name, home, notice, message),
        )
        pane_start = PaneStart(
            str(home), str(resolved.cwd), command, checked.names, spec.home_variable
        )
        record = ForkRecord(
            f"side:{name}",
            str(server.socket),
            server.file,
            server.identity,
            secrets.token_hex(16),
            pane_start,
        )
        meta = {
            "schema_version": 1,
            "agent": resolved.agent,
            "name": name,
            "harness": resolved.harness,
            "topic": topic,
            "started_at": edges.now(),
        }
        try:
            replace_file(notice, notice_text(resolved, name), durable=True)
            replace_file(meta_path, json.dumps(meta), durable=True)
            fork_start.write_json_record(directory, record_path.name, record.fields())
        except (OSError, ValueError):
            side_records.remove_side_files(directory, name)
            raise Refused("state_unusable", "could not write the side session's record") from None
        try:
            fork_start.open_pane(server, name, record.mark, record_path)
            pane = fork_start.only_pane(server, record, fork_start.failed_start(KIND))
        except (Refused, *fork_start.RECORD_ERRORS, subprocess.SubprocessError) as exc:
            _start_failure(directory, name, record, edges.env, exc)
        except BaseException:
            _cleanup_if_gone(directory, name, record, edges.env)
            raise
    return _Placed(name, server, record, pane, notice)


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
                fork_start.await_harness(
                    placed.server,
                    placed.record,
                    placed.pane,
                    time.sleep,
                    RunningCheck(spec, ready_file, KIND),
                )
                fork_start.keep_no_longer(placed.server, placed.pane)
            except (Refused, *fork_start.RECORD_ERRORS, subprocess.SubprocessError) as exc:
                _start_failure(directory, placed.name, placed.record, edges.env, exc)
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
