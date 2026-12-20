import json
import os
import pty
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

from slimemold import cycle_gate, terminal, terminal_fork
from slimemold.cli import main
from slimemold.self_exit import Process, processes

SID = "8e1de1b0-1212-4c64-bf91-123456789abc"
START = "2027-01-15T07:00:00+00:00"


def setup_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, list[list[str]]]:
    monkeypatch.setattr(
        os,
        "environ",
        {"PATH": str(tmp_path), "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path)},
    )
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(
        terminal_fork,
        "processes",
        lambda: {os.getpid(): Process(0, datetime.fromisoformat(START), "sh")},
    )
    monkeypatch.setattr(cycle_gate, "calling_agent", lambda *a: None)
    folder = tmp_path / "agents" / "cedar"
    folder.mkdir(parents=True)
    (folder / "agent.toml").write_text(
        'harness = "pi"\nmodel = "provider/model"\neffort = "high"\n'
    )
    config = tmp_path / "config.toml"
    config.write_text(
        'agents_dir = "agents"\nprompt_dir = "prompts"\nwrapper_dir = "bin"\n'
        'bellhop_config = "bellhop/config.toml"\ndefault_cwd = "."\n[homes]\npi = "pi"\n'
    )
    bellhop_config = tmp_path / "bellhop" / "config.toml"
    bellhop_config.parent.mkdir()
    bellhop_config.write_text(
        f'[agents.cedar]\nharness = "pi"\nenv = {{ PI_CODING_AGENT_DIR = "{tmp_path / "pi"}" }}\n'
    )
    path = tmp_path / "pi" / "sessions" / "--project--" / f"2026_{SID}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"type": "session", "id": SID}) + "\n")
    binding = terminal.Binding("pi", SID, terminal.Target("/srv/fleet", "cedar", "%1"), 100, START)
    seen = terminal.Seen(
        {"cedar": binding},
        {"/srv/fleet": {"%1": (terminal.Pane(90, "$1", "cedar"),)}},
        {
            1: Process(0, datetime.fromisoformat(START), "init"),
            90: Process(1, datetime.fromisoformat(START), "sh"),
            100: Process(90, datetime.fromisoformat(START), "pi"),
        },
    )
    monkeypatch.setattr(terminal, "looked", lambda *a, **k: (seen, []))
    monkeypatch.setattr(terminal_fork, "store_version", lambda *_: None)
    monkeypatch.setattr(terminal, "bindings_unchanged", lambda *_: True)
    report = {
        "agent": "pi",
        "running": True,
        "remoteHost": None,
        "session": {"id": SID, "transcriptPath": None},
        "process": {"pid": 100, "startedAt": START},
    }
    monkeypatch.setattr(
        terminal, "reported_sessions", lambda *a, **k: ({("pi", SID): [report]}, [])
    )
    output = tmp_path / "args.json"
    launcher = tmp_path / "tmx"
    launcher.write_text(
        f"#!{sys.executable}\nimport json,sys\n"
        f'open({str(output)!r}, "w").write(json.dumps(sys.argv[1:]))\n'
        f'print(json.dumps({{"schema_version":1,"status":"started","harness":"pi",'
        f'"source_session_id":{SID!r},"tmux_session":"forked","tmux_target":"$7"}}))\n'
    )
    launcher.chmod(0o755)
    tmux = tmp_path / "tmux"
    tmux.write_text(
        f"#!{sys.executable}\nimport sys\n"
        'assert sys.argv[1:] == ["display-message", "-p", "-t", "$7", "#{session_id} #{session_name}"]\n'
        'print("$7 forked")\n'
    )
    tmux.chmod(0o755)
    entered: list[list[str]] = []
    monkeypatch.setattr(os, "execvp", lambda cmd, args: entered.append(args))
    return config, path, entered


def test_normal_command_uses_unique_null_report_path_and_exact_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, path, entered = setup_fork(tmp_path, monkeypatch)
    main(["fork", "cedar", "--config", str(config)])
    assert json.loads((tmp_path / "args.json").read_text()) == [
        "fork",
        "pi",
        "--source-id",
        SID,
        "--source-file",
        str(path),
        "-C",
        str(tmp_path),
    ]
    assert entered == [["tmux", "attach-session", "-t", "$7"]]


def test_existing_tmux_switches_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    monkeypatch.setitem(os.environ, "TMUX", "/srv/operator,1,0")
    main(["fork", "cedar", "--config", str(config)])
    assert entered == [["tmux", "switch-client", "-t", "$7"]]


@pytest.mark.parametrize("case", ["duplicate", "header", "symlink", "reported"])
def test_source_refuses_conflicting_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    config, path, entered = setup_fork(tmp_path, monkeypatch)
    if case == "duplicate":
        other = path.parent.parent / "other" / path.name
        other.parent.mkdir()
        other.write_text(path.read_text())
    elif case == "header":
        path.write_text('{"type":"session","id":"other"}\n')
    elif case == "symlink":
        outside = tmp_path / "outside"
        outside.write_text(path.read_text())
        path.unlink()
        path.symlink_to(outside)
    else:
        report = {
            "agent": "pi",
            "running": True,
            "remoteHost": None,
            "session": {"id": SID, "transcriptPath": "/elsewhere"},
            "process": {"pid": 100, "startedAt": START},
        }
        monkeypatch.setattr(
            terminal, "reported_sessions", lambda *a, **k: ({("pi", SID): [report]}, [])
        )
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()


def test_replaced_binding_is_not_launched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    original = terminal.looked
    calls = iter([original(os.environ, terminal.command), (terminal.Seen({}, {}, {}), [])])
    monkeypatch.setattr(terminal, "looked", lambda *a, **k: next(calls))
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()


@pytest.mark.parametrize(
    "reply",
    [
        "{}",
        (
            '{"schema_version":1,"schema_version":1,"status":"started","harness":"pi",'
            f'"source_session_id":"{SID}","tmux_session":"forked","tmux_target":"$7"}}'
        ),
        "not json",
        json.dumps(
            {
                "schema_version": 1,
                "status": "started",
                "harness": "pi",
                "source_session_id": SID,
                "tmux_session": "forked",
                "tmux_target": "$(touch /tmp/bad)",
            }
        ),
    ],
)
def test_bad_launcher_reply_never_attaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    launcher = tmp_path / "tmx"
    launcher.write_text(f"#!{sys.executable}\nprint({reply!r})\n")
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []


def test_missing_launcher_reports_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    (tmp_path / "tmx").unlink()
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert "launcher unavailable" in capsys.readouterr().err
    assert entered == []


def test_mismatched_target_name_is_not_entered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    (tmp_path / "tmux").write_text(f'#!{sys.executable}\nprint("$7 other")\n')
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert (tmp_path / "args.json").exists()


def test_non_pi_agent_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    manifest = tmp_path / "agents" / "cedar" / "agent.toml"
    manifest.write_text('harness = "codex"\nmodel = "model"\neffort = "high"\n')
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()


def test_ambiguous_report_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    original = terminal.reported_sessions

    def twice(
        run: terminal.Run, *, strict: bool = False
    ) -> tuple[dict[tuple[str, str], list[terminal.Record]], list[str]]:
        found, problems = original(run, strict=strict)
        return {key: values * 2 for key, values in found.items()}, problems

    monkeypatch.setattr(terminal, "reported_sessions", twice)
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()


def test_other_conversation_on_same_process_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    original = terminal.reported_sessions

    def ambiguous(
        run: terminal.Run, *, strict: bool = False
    ) -> tuple[dict[tuple[str, str], list[terminal.Record]], list[str]]:
        found, problems = original(run, strict=strict)
        other = dict(found[("pi", SID)][0])
        other["session"] = {"id": "another"}
        return {**found, ("pi", "another"): [other]}, problems

    monkeypatch.setattr(terminal, "reported_sessions", ambiguous)
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()


def test_duplicate_binding_at_final_check_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    first, problems = terminal.looked(os.environ, terminal.command)
    assert first.bound is not None
    second = terminal.Seen({**first.bound, "other": first.bound["cedar"]}, first.panes, first.table)
    observations = iter([(first, problems), (second, [])])
    monkeypatch.setattr(terminal, "looked", lambda *a, **k: next(observations))
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()


def test_session_report_replaced_during_selection_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    original = terminal.reported_sessions
    responses = iter([original(terminal.command), ({}, [])])
    monkeypatch.setattr(terminal, "reported_sessions", lambda *a, **k: next(responses))
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()


def test_foreign_bellhop_config_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    monkeypatch.setitem(os.environ, "XDG_CONFIG_HOME", str(tmp_path / "elsewhere"))
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []


def test_no_terminal_does_not_create_fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()


def test_valid_structured_error_is_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    launcher = tmp_path / "tmx"
    reply = {
        "schema_version": 1,
        "status": "error",
        "error": {"code": "invalid_source", "message": "source unavailable"},
    }
    launcher.write_text(
        f"#!{sys.executable}\nimport sys\nprint({json.dumps(reply)!r})\nsys.exit(1)\n"
    )
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert "source unavailable" in capsys.readouterr().err
    assert entered == []


def test_uncertain_launch_error_is_shown_and_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    launcher = tmp_path / "tmx"
    calls = tmp_path / "calls"
    reply = {
        "schema_version": 1,
        "status": "error",
        "error": {"code": "launch_failed", "message": "check pi-fork-example"},
    }
    launcher.write_text(
        f'#!{sys.executable}\nimport sys\nopen({str(calls)!r}, "a").write("call\\n")\nprint({json.dumps(reply)!r})\nsys.exit(1)\n'
    )
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert calls.read_text() == "call\n"
    assert "check pi-fork-example" in capsys.readouterr().err
    assert entered == []


@pytest.fixture
def synthetic_owner() -> object:
    process = subprocess.Popen(["/bin/sleep", "60"])
    try:
        yield process.pid
    finally:
        process.terminate()
        process.wait(timeout=5)


def test_cli_with_synthetic_bellhop_reporter_and_launcher(
    tmp_path: Path, synthetic_owner: int
) -> None:
    process = processes()[synthetic_owner]
    folder = tmp_path / "agents" / "cedar"
    folder.mkdir(parents=True)
    (folder / "agent.toml").write_text('harness = "pi"\nmodel = "p/m"\neffort = "high"\n')
    config = tmp_path / "config.toml"
    config.write_text(
        'agents_dir = "agents"\nprompt_dir = "prompts"\nwrapper_dir = "bin"\nbellhop_config = "config/bellhop/config.toml"\ndefault_cwd = "."\n[homes]\npi = "pi"\n'
    )
    bellhop_config = tmp_path / "config" / "bellhop" / "config.toml"
    bellhop_config.parent.mkdir(parents=True)
    bellhop_config.write_text(
        f'[agents.cedar]\nharness = "pi"\nenv = {{ PI_CODING_AGENT_DIR = "{tmp_path / "pi"}" }}\n'
    )
    session_file = tmp_path / "pi" / "sessions" / "--project--" / f"2026_{SID}.jsonl"
    session_file.parent.mkdir(parents=True)
    session_file.write_text(json.dumps({"type": "session", "id": SID}) + "\n")
    db_path = tmp_path / "state" / "bellhop" / "bellhop.sqlite"
    db_path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('schema_version', '3')")
        db.execute(
            "CREATE TABLE bindings (agent TEXT, harness TEXT, session_id TEXT, state TEXT, tmux_target TEXT, pid INTEGER, app_server_pid INTEGER, process_started_at TEXT)"
        )
        db.execute(
            "INSERT INTO bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "cedar",
                "pi",
                SID,
                "live",
                "-S /srv/fleet cedar:%1",
                synthetic_owner,
                None,
                process.start.isoformat(),
            ),
        )
    db_path.chmod(0o600)
    report = {
        "protocol": 1,
        "sessions": [
            {
                "protocol": 1,
                "agent": "pi",
                "running": True,
                "remoteHost": None,
                "session": {"id": SID, "transcriptPath": str(session_file)},
                "process": {
                    "pid": synthetic_owner,
                    "startedAt": process.start.isoformat(),
                    "host": socket.gethostname(),
                },
            }
        ],
        "problems": [],
    }
    reply = {
        "schema_version": 1,
        "status": "started",
        "harness": "pi",
        "source_session_id": SID,
        "tmux_session": "forked",
        "tmux_target": "$7",
    }
    scripts = {
        "hooklinesinker": f"print({json.dumps(report)!r})",
        "tmx": f"print({json.dumps(reply)!r})",
        "tmux": f'import sys\nargs=sys.argv[1:]\nif "list-panes" in args: print("%1 {synthetic_owner} $1 cedar")\nelif "display-message" in args: print("$7 forked")\nelif args == ["attach-session", "-t", "$7"]: print("ENTERED $7")\nelse: sys.exit(9)',
    }
    for name, body in scripts.items():
        path = tmp_path / name
        path.write_text(f"#!{sys.executable}\n{body}\n")
        path.chmod(0o755)
    master, slave = pty.openpty()
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from slimemold.cli import main; sys.exit(main())",
                "fork",
                "cedar",
                "--config",
                str(config),
            ],
            stdin=slave,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            env={
                "HOME": os.environ["HOME"],
                "PATH": str(tmp_path),
                "XDG_CONFIG_HOME": str(tmp_path / "config"),
                "XDG_STATE_HOME": str(tmp_path / "state"),
            },
        )
    finally:
        os.close(master)
        os.close(slave)
    assert (result.returncode, result.stdout, result.stderr) == (0, "ENTERED $7\n", "")
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT session_id FROM bindings WHERE agent='cedar'").fetchone() == (
            SID,
        )


def test_store_changed_during_final_probe_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    original = terminal.looked
    probes: list[int] = []

    def observe(*args: object, **kwargs: object) -> tuple[terminal.Seen, list[str]]:
        probes.append(1)
        return original(os.environ, terminal.command)

    monkeypatch.setattr(terminal, "looked", observe)
    monkeypatch.setattr(terminal, "bindings_unchanged", lambda *_: len(probes) < 2)
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()


def test_deeply_nested_launcher_response_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    (tmp_path / "tmx").write_text(f'#!{sys.executable}\nprint("[" * 2000 + "]" * 2000)\n')
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert "a fork may have been created" in capsys.readouterr().err
    assert entered == []


def test_fleet_agent_cannot_launch_user_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    monkeypatch.setattr(cycle_gate, "calling_agent", lambda *a: "cedar")
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()


def test_session_environment_cannot_launch_user_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    monkeypatch.setitem(os.environ, "PI_SESSION_ID", SID)
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()


@pytest.mark.parametrize("during_target", [False, True])
def test_interrupt_warns_without_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    during_target: bool,
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    reply = {
        "schema_version": 1,
        "status": "started",
        "harness": "pi",
        "source_session_id": SID,
        "tmux_session": "forked",
        "tmux_target": "$7",
    }
    calls: list[object] = []

    def interrupted(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if during_target and len(calls) == 1:
            return subprocess.CompletedProcess([], 0, json.dumps(reply), "")
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        main(["fork", "cedar", "--config", str(config)])
    error = capsys.readouterr().err
    assert "a fork may have been created" in error
    if during_target:
        assert "$7" in error
    assert len(calls) == (2 if during_target else 1)
    assert entered == []


def test_other_store_with_same_uuid_is_not_selected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, source, entered = setup_fork(tmp_path, monkeypatch)
    source.write_text(json.dumps({"type": "session", "id": SID}) + '\n{"marker":"live"}\n')
    stale = tmp_path / "stale" / "sessions" / source.parent.name / source.name
    stale.parent.mkdir(parents=True)
    stale.write_text(json.dumps({"type": "session", "id": SID}) + '\n{"marker":"stale"}\n')
    config.write_text(config.read_text().replace('pi = "pi"', 'pi = "stale"'))
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()


def test_new_bellhop_config_with_null_report_path_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    monkeypatch.setattr(
        terminal_fork,
        "config_version",
        lambda *_: (1, 1, 1, 2_000_000_000_000_000_000, 2_000_000_000_000_000_000),
    )
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()


def test_unbound_agent_ancestor_cannot_launch_user_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, entered = setup_fork(tmp_path, monkeypatch)
    record = {
        "agent": "pi",
        "running": True,
        "remoteHost": None,
        "session": {"id": SID},
        "process": {"pid": os.getpid(), "startedAt": START},
    }
    monkeypatch.setattr(
        terminal, "reported_sessions", lambda *a, **k: ({("pi", SID): [record]}, [])
    )
    assert main(["fork", "cedar", "--config", str(config)]) == 1
    assert entered == []
    assert not (tmp_path / "args.json").exists()
