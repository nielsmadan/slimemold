import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn, cast
from uuid import UUID

import pytest

from slimemold.runtime.launch_records import AGENT, LAUNCH
from slimemold.sessions import launcher

SESSION = "FC0813C6-0581-4ADD-A42B-2841DA123F04"
HANDLE = f"spore-{UUID(SESSION).hex}"
MESSAGE = "[Bellhop test] one literal argument; $(false)"
PROMPT = 'Synthetic "prompt"\nline two 🐈\n'
SOURCE = Path(launcher.__file__).resolve().parents[2]
FIFO_PROBE = """
import sys
from pathlib import Path
from unittest.mock import patch

source, target, session = sys.argv[1:]
sys.path.insert(0, source)
from slimemold.sessions import launcher

prompt = Path(target)
with patch.object(launcher, 'runtime_python', return_value=Path(sys.executable)), patch.object(launcher, 'check_start'):
    try:
        launcher.prepare_launch('pi', ('provider/model', 'max', target, '--session-id', session), home=prompt.parent)
    except ValueError as error:
        sys.exit(str(error))
"""


def reply(decision: str, reason: str = "fixture reason") -> bytes:
    return json.dumps({"schema_version": 1, "decision": decision, "reason": reason}).encode()


@pytest.fixture(autouse=True)
def isolated_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = tmp_path.resolve() / "venv"
    package = prefix / "site-packages/slimemold"
    (package / "adapters").mkdir(parents=True)
    (package / "adapters/pi.ts").touch()
    source = package / "sessions/launcher.py"
    source.parent.mkdir(parents=True)
    source.touch()
    monkeypatch.setattr(launcher, "__file__", str(source))
    monkeypatch.setattr(
        launcher, "sys", SimpleNamespace(prefix=str(prefix), flags=SimpleNamespace(isolated=1))
    )


@pytest.fixture
def check(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Sequence[str], dict[str, object]]]:
    calls: list[tuple[Sequence[str], dict[str, object]]] = []

    def run(argv: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, reply("allowed"))

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def prompt_file(root: Path, *, dispatched: bool = False) -> Path:
    path = root / "spores" / "attempt" / f"{HANDLE}.md" if dispatched else root / "tester.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(PROMPT)
    return path


def test_claude_gate_and_exact_relay(
    tmp_path: Path, check: list[tuple[Sequence[str], dict[str, object]]]
) -> None:
    prompt = prompt_file(tmp_path)
    relay = tmp_path / "relay file.json"
    tail = ("--session-id", SESSION, "--mcp-config", str(relay), "--", MESSAGE)
    plan = launcher.prepare_launch("claude", ("model", "high", str(prompt), *tail), home=tmp_path)
    python = plan.argv[0]
    assert check == [
        (
            [python, "-I", "-m", "slimemold", "policy", "start-check", "--json"],
            {
                "env": {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
                "stdin": subprocess.DEVNULL,
                "capture_output": True,
                "timeout": 15,
                "check": False,
            },
        )
    ]
    assert plan.role == "claude"
    assert plan.argv[1:] == (
        "-I",
        "-m",
        "slimemold.claude_host",
        "--model",
        "model",
        "--effort",
        "high",
        "--append-system-prompt-file",
        str(prompt),
        "--name",
        "tester",
        *tail,
    )
    assert plan.prompt_file == prompt
    assert plan.native_session_id == UUID(SESSION)
    assert plan.identity_env[AGENT] == "tester"
    assert re.fullmatch(r"[0-9a-f]{32}", plan.identity_env[LAUNCH])
    second = launcher.prepare_launch(
        "claude", ("model", "high", str(prompt), *tail[:4]), home=tmp_path
    )
    assert second.argv[-4:] == tail[:4]
    assert second.identity_env[LAUNCH] != plan.identity_env[LAUNCH]


def test_a_dispatched_claude_worker_starts_unnamed(tmp_path: Path, check: object) -> None:
    prompt = prompt_file(tmp_path, dispatched=True)
    tail = ("--session-id", SESSION, "--mcp-config", str(tmp_path / "relay.json"), "--", MESSAGE)
    plan = launcher.prepare_launch("claude", ("model", "high", str(prompt), *tail), home=tmp_path)
    assert plan.argv[-8:] == ("--append-system-prompt-file", str(prompt), *tail)


@pytest.mark.parametrize("dispatched", [False, True])
def test_pi_preserves_exact_uuid_and_literal_tail(
    tmp_path: Path, check: object, *, dispatched: bool
) -> None:
    prompt = prompt_file(tmp_path, dispatched=dispatched)
    tail = ("--session-id", SESSION, MESSAGE) if dispatched else ("--session-id", SESSION)
    plan = launcher.prepare_launch(
        "pi", ("provider/model", "max", str(prompt), *tail), home=tmp_path
    )
    assert plan.role == "pi"
    assert plan.argv[:2] == ("pi", "-e")
    assert Path(plan.argv[2]).parts[-3:] == ("slimemold", "adapters", "pi.ts")
    assert plan.argv[3:] == (
        "--model",
        "provider/model",
        "--thinking",
        "max",
        "--append-system-prompt",
        str(prompt),
        *(() if dispatched else ("--name", "tester")),
        *tail,
    )
    assert plan.native_session_id == UUID(SESSION)
    assert plan.dispatch_handle == (HANDLE if dispatched else None)
    assert plan.identity_env[AGENT] == prompt.stem


def test_codex_two_roles_and_one_identity(
    tmp_path: Path, check: list[tuple[Sequence[str], dict[str, object]]]
) -> None:
    prompt = prompt_file(tmp_path, dispatched=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(runtime)
    uri = f"unix://{alias}/codex-{HANDLE}-2f7ca337.sock"
    args = ("model", "high", str(prompt))
    server = launcher.prepare_launch(
        "codex", (*args, "app-server", "--listen", uri), home=tmp_path, runtime_dir=alias
    )
    ui = launcher.prepare_launch(
        "codex", (*args, "--remote", uri, MESSAGE), home=tmp_path, runtime_dir=alias
    )
    assert len(check) == 2
    assert (server.role, ui.role) == ("codex-server", "codex-ui")
    assert (server.runtime_dir, ui.runtime_dir) == (runtime.resolve(), runtime.resolve())
    assert server.argv[1:] == (
        "-I",
        "-m",
        "slimemold.codex_host",
        "-c",
        "developer_instructions=" + json.dumps(PROMPT, ensure_ascii=False),
        "-c",
        'model="model"',
        "-c",
        'model_reasoning_effort="high"',
        "app-server",
        "--listen",
        uri,
    )
    assert ui.argv[1:] == (
        "-I",
        "-m",
        "slimemold.codex_host",
        "--dangerously-bypass-hook-trust",
        "--remote",
        uri,
        MESSAGE,
    )
    expected_identity = {AGENT: HANDLE, LAUNCH: "2f7ca337"}
    child_env = dict(server.identity_env)
    child_env[AGENT] = "child-only"
    with pytest.raises(TypeError):
        cast(dict[str, str], server.identity_env)[AGENT] = "child-only"
    assert server.identity_env == ui.identity_env == expected_identity
    assert (server.dispatch_handle, ui.dispatch_handle) == (HANDLE, None)
    assert (server.native_session_id, ui.native_session_id) == (None, None)
    assert "developer_instructions" not in repr(server)
    assert MESSAGE not in repr(ui)


@pytest.mark.parametrize(
    ("code", "stdout", "expected"),
    [
        (75, reply("paused"), (75, "paused", "fixture reason")),
        (69, reply("unavailable"), (69, "unavailable", "fixture reason")),
        (
            0,
            reply("paused"),
            (69, "unavailable", "start-check exited 0 with an unexpected decision"),
        ),
        (
            75,
            reply("allowed"),
            (69, "unavailable", "start-check exited 75 with an unexpected decision"),
        ),
        (2, b"no command", (69, "unavailable", "start-check exited 2 without a valid reply")),
        (
            2,
            reply("allowed"),
            (69, "unavailable", "start-check exited 2 with an unexpected decision"),
        ),
        (0, b"\xff", (69, "unavailable", "start-check exited 0 without a valid reply")),
        (
            0,
            b'{"schema_version":1,"decision":"allowed"}',
            (69, "unavailable", "start-check exited 0 without a valid reply"),
        ),
        (
            0,
            b'{"schema_version":1,"decision":"allowed","reason":42}',
            (69, "unavailable", "start-check exited 0 without a valid reply"),
        ),
        (
            0,
            b'{"schema_version":1,"decision":"paused","decision":"allowed","reason":"r"}',
            (69, "unavailable", "start-check exited 0 without a valid reply"),
        ),
        (
            0,
            b'{"schema_version":true,"decision":"allowed","reason":"r"}',
            (69, "unavailable", "start-check exited 0 without a valid reply"),
        ),
        (
            0,
            b'{"schema_version":2,"decision":"allowed","reason":"r"}',
            (69, "unavailable", "start-check exited 0 without a valid reply"),
        ),
        (
            75,
            reply("paused", "unsafe\nreason"),
            (75, "paused", "start-check gave no printable reason"),
        ),
    ],
)
def test_untrusted_or_held_policy_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    stdout: bytes,
    expected: tuple[int, str, str],
) -> None:
    def run(argv: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, code, stdout)

    monkeypatch.setattr(subprocess, "run", run)
    missing = tmp_path / "does-not-exist.md"
    with pytest.raises(launcher.StartHeld) as held:
        launcher.prepare_launch("pi", ("provider/model", "max", str(missing)), home=tmp_path)
    assert (held.value.exit_code, held.value.decision, held.value.reason) == expected


@pytest.mark.parametrize(
    ("harness", "tail"),
    [
        ("claude", ("--session-id", SESSION, "--mcp-config", "/relay.json")),
        ("pi", ("--session-id", SESSION, MESSAGE)),
        ("codex", ("app-server", "--listen", "unix:///runtime/codex-tester-2f7ca337.sock")),
        ("codex", ("--remote", "unix:///runtime/codex-tester-2f7ca337.sock", MESSAGE)),
        ("opencode", ("--", MESSAGE)),
    ],
)
def test_held_launch_does_not_read_an_existing_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str, tail: tuple[str, ...]
) -> None:
    prompt = prompt_file(tmp_path)

    def reject_prompt(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("the prompt was read before the start check allowed it")

    def run(argv: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, 75, reply("paused"))

    monkeypatch.setattr(launcher, "open", reject_prompt, raising=False)
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(launcher.StartHeld) as held:
        launcher.prepare_launch(
            harness, ("provider/model", "high", str(prompt), *tail), home=tmp_path
        )
    assert held.value.exit_code == 75


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (OSError("should not echo"), "could not run"),
        (subprocess.TimeoutExpired(["python"], 15), "no answer within 15s"),
    ],
)
def test_check_process_failure_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception, reason: str
) -> None:
    def run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise error

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(launcher.StartHeld, match=reason) as held:
        launcher.prepare_launch("claude", (), home=tmp_path)
    assert held.value.exit_code == 69


@pytest.mark.parametrize(
    "uri",
    ["tcp://host:90", "unix:////outside.sock", "unix:///bad/../x.sock", "unix:///other/x.sock"],
)
def test_codex_rejects_nonlocal_or_outside_endpoint(
    tmp_path: Path, check: object, uri: str
) -> None:
    with pytest.raises(ValueError, match=r"Codex socket|Codex endpoint"):
        launcher.prepare_launch(
            "codex",
            ("model", "high", str(prompt_file(tmp_path)), "--remote", uri, MESSAGE),
            home=tmp_path,
            runtime_dir=tmp_path,
        )


def test_codex_has_no_identity_for_another_agent(tmp_path: Path, check: object) -> None:
    plan = launcher.prepare_launch(
        "codex",
        (
            "model",
            "high",
            str(prompt_file(tmp_path)),
            "--remote",
            f"unix://{tmp_path}/codex-other-2f7ca337.sock",
            MESSAGE,
        ),
        home=tmp_path,
    )
    assert plan.identity_env == {}


def test_unpinned_prefix_holds_instead_of_checking_the_alias(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    check: list[tuple[Sequence[str], dict[str, object]]],
) -> None:
    alias = tmp_path / "current"
    alias.symlink_to(tmp_path)
    monkeypatch.setattr("slimemold.sessions.launcher.sys.prefix", str(alias))
    with pytest.raises(launcher.StartHeld, match="resolved runtime") as held:
        launcher.prepare_launch("pi", (), home=tmp_path)
    assert held.value.exit_code == 69
    assert check == []


@pytest.mark.parametrize("problem", ["unisolated", "outside"])
def test_requires_package_in_the_selected_isolated_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    check: list[tuple[Sequence[str], dict[str, object]]],
    problem: str,
) -> None:
    if problem == "outside":
        source = tmp_path / "outside.py"
        source.touch()
        monkeypatch.setattr(launcher, "__file__", str(source))
    else:
        monkeypatch.setattr("slimemold.sessions.launcher.sys.flags.isolated", 0)
    with pytest.raises(launcher.StartHeld, match="isolated Slime Mold package") as held:
        launcher.prepare_launch("pi", (), home=tmp_path)
    assert held.value.exit_code == 69
    assert check == []


def test_rejects_bad_tail_before_opening_the_prompt(tmp_path: Path, check: object) -> None:
    missing = tmp_path / "missing.md"
    with pytest.raises(ValueError, match="expected a Pi session ID"):
        launcher.prepare_launch(
            "pi", ("provider/model", "max", str(missing), "--resume", SESSION), home=tmp_path
        )


def test_does_not_follow_a_final_symlink_when_opening_prompt(tmp_path: Path, check: object) -> None:
    target = tmp_path / "alias.md"
    target.symlink_to(prompt_file(tmp_path))
    with pytest.raises(OSError):
        launcher.prepare_launch(
            "pi", ("provider/model", "max", str(target), "--session-id", SESSION), home=tmp_path
        )


def test_a_pipe_is_not_a_prompt(tmp_path: Path) -> None:
    target = tmp_path / "pipe.md"
    os.mkfifo(target)
    result = subprocess.run(
        [sys.executable, "-I", "-c", FIFO_PROBE, str(SOURCE), str(target), SESSION],
        env={"HOME": str(tmp_path), "PATH": os.defpath},
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert (result.returncode, result.stderr) == (1, b"prompt must be a regular file\n")


@pytest.mark.parametrize("text", ["a" * 1200, "é" * 600, '"' * 600])
def test_codex_refuses_prompt_larger_than_argv_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check: object, text: str
) -> None:
    prompt = prompt_file(tmp_path)
    prompt.write_text(text, encoding="utf-8")
    monkeypatch.setattr(os, "sysconf", lambda _: 1024)
    with pytest.raises(ValueError, match="Codex launch arguments exceed the platform size limit"):
        launcher.prepare_launch(
            "codex",
            (
                "model",
                "high",
                str(prompt),
                "app-server",
                "--listen",
                f"unix://{tmp_path}/socket.sock",
            ),
            home=tmp_path,
        )


def test_codex_quotes_prompt_as_a_toml_string(tmp_path: Path, check: object) -> None:
    text = "synthetic with DEL \x7f and Unicode 🐈\n"
    prompt = prompt_file(tmp_path)
    prompt.write_text(text, encoding="utf-8")
    plan = launcher.prepare_launch(
        "codex",
        ("model", "high", str(prompt), "app-server", "--listen", f"unix://{tmp_path}/socket.sock"),
        home=tmp_path,
    )
    assert tomllib.loads(plan.argv[5]) == {"developer_instructions": text}


def test_rejects_invalid_utf8_late_in_a_path_only_prompt(tmp_path: Path, check: object) -> None:
    prompt = prompt_file(tmp_path)
    prompt.write_bytes(b"valid\n" * 5000 + b"\xff")
    with pytest.raises(ValueError, match="expected a UTF-8 prompt file"):
        launcher.prepare_launch(
            "pi",
            ("provider/model", "high", str(prompt), "--session-id", SESSION),
            home=tmp_path,
        )


@pytest.mark.parametrize("message", ["-literal", "@literal.txt"])
def test_rejects_pi_message_prefix(tmp_path: Path, check: object, message: str) -> None:
    with pytest.raises(ValueError, match="expected a Pi session ID and optional message"):
        launcher.prepare_launch(
            "pi",
            ("provider/model", "max", str(prompt_file(tmp_path)), "--session-id", SESSION, message),
            home=tmp_path,
        )


def test_codex_ui_accepts_separator_before_prompt(tmp_path: Path, check: object) -> None:
    prompt = prompt_file(tmp_path)
    uri = f"unix://{tmp_path}/codex-tester-2f7ca337.sock"
    ui = launcher.prepare_launch(
        "codex",
        ("model", "high", str(prompt), "--remote", uri, "--", MESSAGE),
        home=tmp_path,
        runtime_dir=tmp_path,
    )
    assert ui.role == "codex-ui"
    assert ui.argv[4:] == ("--dangerously-bypass-hook-trust", "--remote", uri, "--", MESSAGE)
    with pytest.raises(ValueError, match="expected a local Codex server or remote UI command"):
        launcher.prepare_launch(
            "codex",
            ("model", "high", str(prompt), "--remote", uri, "--", "   "),
            home=tmp_path,
            runtime_dir=tmp_path,
        )


def test_rejects_codex_ui_option_like_message(tmp_path: Path, check: object) -> None:
    with pytest.raises(ValueError, match="expected a local Codex server or remote UI command"):
        launcher.prepare_launch(
            "codex",
            (
                "model",
                "high",
                str(prompt_file(tmp_path)),
                "--remote",
                f"unix://{tmp_path}/socket.sock",
                "-literal",
            ),
            home=tmp_path,
            runtime_dir=tmp_path,
        )


def test_rejects_relative_claude_relay(tmp_path: Path, check: object) -> None:
    with pytest.raises(ValueError, match="expected a Claude session ID and relay"):
        launcher.prepare_launch(
            "claude",
            (
                "model",
                "high",
                str(prompt_file(tmp_path)),
                "--session-id",
                SESSION,
                "--mcp-config",
                "relative-relay.json",
            ),
            home=tmp_path,
        )


@pytest.mark.parametrize(("model", "effort"), [("-model", "high"), ("model", "-effort")])
def test_rejects_option_like_model_or_effort(
    tmp_path: Path, check: object, model: str, effort: str
) -> None:
    with pytest.raises(ValueError, match="invalid model or effort"):
        launcher.prepare_launch(
            "claude",
            (
                model,
                effort,
                str(prompt_file(tmp_path)),
                "--session-id",
                SESSION,
                "--mcp-config",
                str(tmp_path / "relay.json"),
            ),
            home=tmp_path,
        )


def test_rejects_socket_traversal(tmp_path: Path, check: object) -> None:
    (tmp_path / "child").mkdir()
    with pytest.raises(ValueError, match="socket path without traversal"):
        launcher.prepare_launch(
            "codex",
            (
                "model",
                "high",
                str(prompt_file(tmp_path)),
                "--remote",
                f"unix://{tmp_path}/child/../socket.sock",
                MESSAGE,
            ),
            home=tmp_path,
            runtime_dir=tmp_path,
        )


@pytest.mark.parametrize("uri", ["tcp://local:9", "unix:///runtime/nonprintable\nsocket.sock"])
def test_rejects_invalid_uri_without_containment(tmp_path: Path, check: object, uri: str) -> None:
    with pytest.raises(ValueError, match="expected a local Codex endpoint"):
        launcher.prepare_launch(
            "codex",
            ("model", "high", str(prompt_file(tmp_path)), "--remote", uri, MESSAGE),
            home=tmp_path,
        )


def test_rejects_relative_runtime_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check: object
) -> None:
    monkeypatch.chdir(tmp_path)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    with pytest.raises(ValueError, match="expected an absolute Bellhop runtime directory"):
        launcher.prepare_launch(
            "codex",
            (
                "model",
                "high",
                str(prompt_file(tmp_path)),
                "--remote",
                f"unix://{runtime}/socket.sock",
                MESSAGE,
            ),
            home=tmp_path,
            runtime_dir=Path("runtime"),
        )


@pytest.mark.parametrize("harness", ["pi", "codex"])
@pytest.mark.parametrize(("parent", "stem"), [("standing", HANDLE), ("spores", "tester")])
def test_does_not_classify_a_standing_prompt_as_a_dispatch(
    tmp_path: Path, check: object, harness: str, parent: str, stem: str
) -> None:
    prompt = tmp_path / parent / "attempt" / f"{stem}.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text(PROMPT)
    if harness == "pi":
        model = "provider/model"
        tail = ("--session-id", SESSION, MESSAGE)
    else:
        model = "model"
        tail = ("app-server", "--listen", f"unix://{tmp_path}/codex-{stem}-2f7ca337.sock")
    plan = launcher.prepare_launch(harness, (model, "high", str(prompt), *tail), home=tmp_path)
    assert plan.role == ("pi" if harness == "pi" else "codex-server")
    assert plan.prompt_file == prompt
    assert plan.identity_env[AGENT] == stem
    assert plan.dispatch_handle is None


FORK_MESSAGE = '-- starts like an option; $(false)\n"second" line'


def fork_args(notice: Path, **changes: str) -> tuple[str, ...]:
    values = {
        "--resume": SESSION,
        "--model": "claude-opus-5-6[1m]",
        "--effort": "high",
        "--append-system-prompt-file": str(notice),
        "--system-prompt-snapshot": "off",
        **{f"--{name.replace('_', '-')}": value for name, value in changes.items()},
    }
    return (*(part for pair in values.items() for part in pair), "--", FORK_MESSAGE)


def test_a_fork_resumes_directly_without_an_identity(tmp_path: Path, check: object) -> None:
    notice = prompt_file(tmp_path, dispatched=True)

    plan = launcher.prepare_launch("claude", fork_args(notice), home=tmp_path)

    assert plan.argv == ("claude", "--fallback-model", "", *fork_args(notice))
    assert (plan.role, dict(plan.identity_env), plan.dispatch_handle) == ("claude", {}, None)
    assert (plan.native_session_id, plan.prompt_file) == (UUID(SESSION), notice)


@pytest.mark.parametrize(
    "changes",
    [
        {"resume": "original-session"},
        {"model": " "},
        {"model": "--dangerously-skip-permissions"},
        {"effort": "-x"},
        {"append_system_prompt_file": "notice.md"},
        {"append_system_prompt_file": "/nonexistent/notice.md"},
        {"system_prompt_snapshot": "on"},
        {"settings": "{}"},
    ],
)
def test_a_fork_takes_exactly_its_own_options(
    tmp_path: Path, check: object, changes: dict[str, str]
) -> None:
    args = fork_args(prompt_file(tmp_path), **changes)

    with pytest.raises((ValueError, FileNotFoundError)):
        launcher.prepare_launch("claude", args, home=tmp_path)


def test_a_fork_needs_its_options_in_order_and_one_message(tmp_path: Path, check: object) -> None:
    args = fork_args(prompt_file(tmp_path))
    reordered = (*args[:2], *args[4:6], *args[2:4], *args[6:])

    renamed = ("--settings" if arg == "--append-system-prompt-file" else arg for arg in args)

    for wrong in (reordered, tuple(renamed), args[:-1], args[:-2], (*args, "more"), args[:2]):
        with pytest.raises(ValueError, match="for a fork"):
            launcher.prepare_launch("claude", wrong, home=tmp_path)


@pytest.mark.parametrize("harness", ["codex", "pi"])
def test_only_claude_has_a_form_for_a_fork(tmp_path: Path, check: object, harness: str) -> None:
    with pytest.raises(ValueError, match="invalid model or effort"):
        launcher.prepare_launch(harness, fork_args(prompt_file(tmp_path)), home=tmp_path)


def pi_fork_args(notice: Path, session_path: Path, /, **changes: str) -> tuple[str, ...]:
    message = changes.pop("message", FORK_MESSAGE)
    values = {
        "--session": str(session_path),
        "--provider": "openrouter",
        "--model": "anthropic/claude-opus-5-6:high",
        "--thinking": "low",
        "--append-system-prompt": str(notice),
        **{f"--{name.replace('_', '-')}": value for name, value in changes.items()},
    }
    return (*(part for pair in values.items() for part in pair), "--", message)


def test_a_pi_fork_opens_session_with_adapter_and_no_identity(
    tmp_path: Path, check: object
) -> None:
    notice = prompt_file(tmp_path, dispatched=True)
    session = tmp_path / f"2026-12-26T09-00-00.000Z_{SESSION.lower()}.jsonl"
    args = pi_fork_args(notice, session)

    plan = launcher.prepare_launch("pi", args, home=tmp_path)

    assert plan.argv[:2] == ("pi", "-e")
    assert Path(plan.argv[2]).parts[-3:] == ("slimemold", "adapters", "pi.ts")
    assert plan.argv[3:] == (
        "--slimemold-exact-model",
        "openrouter/anthropic/claude-opus-5-6:high",
        "--slimemold-fork-ready",
        str(launcher.fork_ready_path(notice)),
        *args,
    )
    assert (plan.role, dict(plan.identity_env), plan.dispatch_handle) == ("pi", {}, None)
    assert (plan.native_session_id, plan.prompt_file) == (None, notice)


@pytest.mark.parametrize(
    "changes",
    [
        {"session": "relative.jsonl"},
        {"session": "/fixture/../escape.jsonl"},
        {"session": "/fixture/not-jsonl.txt"},
        {"session": SESSION.lower()},
        {"provider": " "},
        {"provider": "--bad"},
        {"provider": "@bad"},
        {"model": " "},
        {"model": "--bad"},
        {"thinking": "-low"},
        {"append_system_prompt": "notice.md"},
        {"append_system_prompt": "/nonexistent/notice.md"},
        {"message": "   "},
        {"message": "@secret.txt"},
    ],
)
def test_a_pi_fork_takes_exactly_its_own_options(
    tmp_path: Path, check: object, changes: dict[str, str]
) -> None:
    session = tmp_path / f"2026-12-26T09-00-00.000Z_{SESSION.lower()}.jsonl"
    args = pi_fork_args(prompt_file(tmp_path), session, **changes)

    with pytest.raises((ValueError, FileNotFoundError)):
        launcher.prepare_launch("pi", args, home=tmp_path)


def test_a_pi_fork_needs_its_options_in_order_and_one_message(
    tmp_path: Path, check: object
) -> None:
    session = tmp_path / f"2026-12-26T09-00-00.000Z_{SESSION.lower()}.jsonl"
    args = pi_fork_args(prompt_file(tmp_path), session)
    reordered = (*args[:2], *args[4:6], *args[2:4], *args[6:])
    renamed = ("--system-prompt" if arg == "--append-system-prompt" else arg for arg in args)

    for wrong in (reordered, tuple(renamed), args[:-1], args[:-2], (*args, "more"), args[:2]):
        with pytest.raises(ValueError, match="for a fork"):
            launcher.prepare_launch("pi", wrong, home=tmp_path)


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_only_pi_accepts_the_pi_fork_form(tmp_path: Path, check: object, harness: str) -> None:
    session = tmp_path / f"2026-12-26T09-00-00.000Z_{SESSION.lower()}.jsonl"
    args = pi_fork_args(prompt_file(tmp_path), session)

    with pytest.raises(ValueError, match="invalid model or effort"):
        launcher.prepare_launch(harness, args, home=tmp_path)


def codex_fork_args(
    notice: Path,
    cwd: Path,
    /,
    *,
    session: str = SESSION,
    migration_target: str | None = None,
    **changes: str,
) -> tuple[str, ...]:
    message = changes.pop("message", FORK_MESSAGE)
    values = {
        "--provider": "openai",
        "--model": "gpt-6.2-sol",
        "--effort": "high",
        "--cd": str(cwd),
        "--notice-file": str(notice),
        **{f"--{name.replace('_', '-')}": value for name, value in changes.items()},
    }
    migration = ("--dismiss-migration", migration_target) if migration_target is not None else ()
    return (
        "resume",
        session,
        *(part for pair in values.items() for part in pair),
        *migration,
        "--",
        message,
    )


def test_a_codex_fork_resumes_directly_without_an_identity(tmp_path: Path, check: object) -> None:
    text = "Synthetic fork notice with DEL \x7f and Unicode 🐈\n"
    notice = prompt_file(tmp_path, dispatched=True)
    notice.write_text(text, encoding="utf-8")
    cwd = tmp_path / 'work "dir"; 1'
    args = codex_fork_args(notice, cwd)

    plan = launcher.prepare_launch("codex", args, home=tmp_path)

    assert plan.argv == (
        "codex",
        "resume",
        "--dangerously-bypass-hook-trust",
        "--no-daemon",
        "-C",
        str(cwd),
        "-m",
        "gpt-6.2-sol",
        "-c",
        'model_provider="openai"',
        "-c",
        'model_reasoning_effort="high"',
        "-c",
        "developer_instructions=" + json.dumps(text, ensure_ascii=False).replace("\x7f", r"\u007f"),
        "-c",
        "check_for_update_on_startup=false",
        "-c",
        'tui.resume_cwd="current"',
        "-c",
        "notice.hide_rate_limit_model_nudge=true",
        "--",
        SESSION,
        FORK_MESSAGE,
    )
    assert tomllib.loads(plan.argv[13]) == {"developer_instructions": text}
    assert (plan.role, dict(plan.identity_env), plan.dispatch_handle) == ("codex", {}, None)
    assert (plan.native_session_id, plan.prompt_file) == (UUID(SESSION), notice)
    assert "developer_instructions" not in repr(plan)
    assert FORK_MESSAGE not in repr(plan)


def test_a_codex_fork_can_dismiss_a_cached_model_migration(tmp_path: Path, check: object) -> None:
    notice = prompt_file(tmp_path)
    cwd = tmp_path / "work"
    args = codex_fork_args(notice, cwd, model="gpt-5.6-sol", migration_target="gpt-6.2-sol")

    plan = launcher.prepare_launch("codex", args, home=tmp_path)

    assert plan.argv[-5:-3] == (
        "-c",
        'notice.model_migrations={"gpt-5.6-sol" = "gpt-6.2-sol"}',
    )
    assert tomllib.loads(plan.argv[-4]) == {
        "notice": {"model_migrations": {"gpt-5.6-sol": "gpt-6.2-sol"}}
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"session": "not-a-uuid"},
        {"provider": " "},
        {"provider": "--bad"},
        {"model": " "},
        {"model": "--bad"},
        {"effort": "-high"},
        {"cd": "relative/work"},
        {"cd": "/fixture/../escape"},
        {"cd": "/fixture/line\nbreak"},
        {"notice_file": "notice.md"},
        {"notice_file": "/nonexistent/notice.md"},
        {"migration_target": "-bad"},
        {"migration_target": " "},
        {"message": "   "},
        {"sandbox": "danger-full-access"},
    ],
)
def test_a_codex_fork_takes_exactly_its_own_options(
    tmp_path: Path, check: object, kwargs: dict[str, str]
) -> None:
    args = codex_fork_args(prompt_file(tmp_path), tmp_path / "work", **kwargs)

    with pytest.raises((ValueError, FileNotFoundError)):
        launcher.prepare_launch("codex", args, home=tmp_path)


def test_a_codex_fork_needs_its_options_in_order_and_one_message(
    tmp_path: Path, check: object
) -> None:
    args = codex_fork_args(prompt_file(tmp_path), tmp_path / "work")
    reordered = (*args[:2], *args[4:6], *args[2:4], *args[6:])
    renamed = ("--config" if arg == "--notice-file" else arg for arg in args)

    for wrong in (reordered, tuple(renamed), args[:-1], args[:-2], (*args, "more"), args[:2]):
        with pytest.raises(ValueError, match="for a fork"):
            launcher.prepare_launch("codex", wrong, home=tmp_path)


@pytest.mark.parametrize("harness", ["claude", "pi"])
def test_only_codex_accepts_the_codex_fork_form(
    tmp_path: Path, check: object, harness: str
) -> None:
    args = codex_fork_args(prompt_file(tmp_path), tmp_path / "work")

    with pytest.raises(ValueError, match="prompt must be an absolute path"):
        launcher.prepare_launch(harness, args, home=tmp_path)


@pytest.mark.parametrize("text", ["a" * 1200, "é" * 600, '"' * 600])
def test_a_codex_fork_refuses_notice_larger_than_argv_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check: object, text: str
) -> None:
    notice = prompt_file(tmp_path)
    notice.write_text(text, encoding="utf-8")
    monkeypatch.setattr(os, "sysconf", lambda _: 1024)

    with pytest.raises(ValueError, match="Codex launch arguments exceed the platform size limit"):
        launcher.prepare_launch("codex", codex_fork_args(notice, tmp_path / "work"), home=tmp_path)


def test_a_codex_fork_does_not_follow_a_symlink_notice(tmp_path: Path, check: object) -> None:
    target = tmp_path / "alias.md"
    target.symlink_to(prompt_file(tmp_path))

    with pytest.raises(OSError):
        launcher.prepare_launch("codex", codex_fork_args(target, tmp_path / "work"), home=tmp_path)


def test_opencode_plan_without_cwd_and_with_variant(tmp_path: Path, check: object) -> None:
    prompt = prompt_file(tmp_path)
    plan = launcher.prepare_launch(
        "opencode",
        ("openrouter/anthropic/model", "high", str(prompt), "--", MESSAGE),
        home=tmp_path,
    )
    assert plan.role == "opencode"
    assert plan.argv == ("opencode", "--standalone", "--prompt", MESSAGE)
    assert plan.prompt_file == prompt
    assert plan.native_session_id is None
    assert plan.dispatch_handle is None
    assert dict(plan.identity_env) == {
        "OPENCODE_CONFIG_CONTENT": json.dumps(
            {"model": "openrouter/anthropic/model#high", "instructions": [str(prompt)]}
        ),
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    }
    with pytest.raises(TypeError):
        cast(dict[str, str], plan.identity_env)["OPENCODE_DISABLE_AUTOUPDATE"] = "0"


def test_opencode_plan_with_cwd_and_effort_none(tmp_path: Path, check: object) -> None:
    prompt = prompt_file(tmp_path)
    cwd = tmp_path / "work dir"
    plan = launcher.prepare_launch(
        "opencode",
        (
            "provider/model",
            "none",
            str(prompt),
            "--cwd",
            str(cwd),
            "--",
            "-starts-with-dash\nline2",
        ),
        home=tmp_path,
    )
    assert plan.role == "opencode"
    assert plan.argv == (
        "opencode",
        "--standalone",
        "--prompt",
        "-starts-with-dash\nline2",
        str(cwd),
    )
    assert json.loads(plan.identity_env["OPENCODE_CONFIG_CONTENT"]) == {
        "model": "provider/model",
        "instructions": [str(prompt)],
    }


@pytest.mark.parametrize(
    "model",
    [
        "model-without-provider",
        "/model",
        "provider/",
        "provider/my model",
        "provider/model\t1",
        "provider/model#high",
        "provider/model\x00",
        "-provider/model",
        " ",
    ],
)
def test_opencode_rejects_invalid_model(tmp_path: Path, check: object, model: str) -> None:
    prompt = prompt_file(tmp_path)
    with pytest.raises(ValueError, match=r"invalid model or effort|provider/model"):
        launcher.prepare_launch(
            "opencode", (model, "high", str(prompt), "--", MESSAGE), home=tmp_path
        )


@pytest.mark.parametrize(
    "effort",
    [" ", "high extra", "high\t1", "high#variant", "high\x00", "-high", "high\n"],
)
def test_opencode_rejects_invalid_effort(tmp_path: Path, check: object, effort: str) -> None:
    prompt = prompt_file(tmp_path)
    with pytest.raises(ValueError, match=r"invalid model or effort|invalid effort"):
        launcher.prepare_launch(
            "opencode", ("provider/model", effort, str(prompt), "--", MESSAGE), home=tmp_path
        )


@pytest.mark.parametrize(
    "tail",
    [
        (),
        (MESSAGE,),
        ("--",),
        ("--", MESSAGE, "extra"),
        ("--unknown", "/fixture", "--", MESSAGE),
        ("--cwd", "relative/dir", "--", MESSAGE),
        ("--cwd", "/fixture/../escape", "--", MESSAGE),
        ("--cwd", "/fixture/bad\ndir", "--", MESSAGE),
        ("--cwd", "/fixture/bad\x00dir", "--", MESSAGE),
        ("--", ""),
        ("--", "   \n\t "),
        ("--", "hello\x00world"),
    ],
)
def test_opencode_rejects_invalid_tail_and_cwd_and_message(
    tmp_path: Path, check: object, tail: tuple[str, ...]
) -> None:
    prompt = prompt_file(tmp_path)
    with pytest.raises(ValueError):
        launcher.prepare_launch(
            "opencode", ("provider/model", "high", str(prompt), *tail), home=tmp_path
        )


def test_opencode_rejects_bad_tail_before_opening_prompt(tmp_path: Path, check: object) -> None:
    missing = tmp_path / "missing.md"
    with pytest.raises(ValueError, match="expected optional --cwd DIR and -- MESSAGE"):
        launcher.prepare_launch(
            "opencode", ("provider/model", "high", str(missing), MESSAGE), home=tmp_path
        )


def test_opencode_rejects_symlink_and_invalid_utf8_prompt(tmp_path: Path, check: object) -> None:
    link = tmp_path / "link.md"
    link.symlink_to(prompt_file(tmp_path))
    with pytest.raises(OSError):
        launcher.prepare_launch(
            "opencode", ("provider/model", "high", str(link), "--", MESSAGE), home=tmp_path
        )
    bad = tmp_path / "bad.md"
    bad.write_bytes(b"\xff")
    with pytest.raises(ValueError, match="expected a UTF-8 prompt file"):
        launcher.prepare_launch(
            "opencode", ("provider/model", "high", str(bad), "--", MESSAGE), home=tmp_path
        )


def test_opencode_dispatch_pins_the_root_session(tmp_path: Path, check: object) -> None:
    prompt = prompt_file(tmp_path, dispatched=True)
    session = f"ses_{UUID(SESSION).hex}"
    plan = launcher.prepare_launch(
        "opencode",
        (
            "provider/model",
            "low",
            str(prompt),
            "--session",
            session,
            "--cwd",
            str(tmp_path),
            "--",
            MESSAGE,
        ),
        home=tmp_path,
    )
    assert plan.argv == (
        "opencode",
        "--standalone",
        "--prompt",
        MESSAGE,
        "--session",
        session,
        str(tmp_path),
    )
    assert plan.dispatch_handle is None


@pytest.mark.parametrize(
    "role,session",
    [
        ("tester.md", f"ses_{UUID(SESSION).hex}"),
        (f"{HANDLE}.md", "ses_" + "b" * 32),
        ("spore-bad.md", "ses_bad"),
        (f"{HANDLE}.txt", f"ses_{UUID(SESSION).hex}"),
    ],
)
def test_opencode_session_must_match_dispatch_role(
    tmp_path: Path, check: object, role: str, session: str
) -> None:
    prompt = tmp_path / role
    prompt.write_text(PROMPT)
    with pytest.raises(ValueError, match="dispatch attempt"):
        launcher.prepare_launch(
            "opencode",
            (
                "provider/model",
                "low",
                str(prompt),
                "--session",
                session,
                "--cwd",
                str(tmp_path),
                "--",
                MESSAGE,
            ),
            home=tmp_path,
        )
