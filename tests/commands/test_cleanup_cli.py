import json
import os
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest

from fixtures.cleanup_fixture import age, cargo
from slimemold.cli import main
from slimemold.commands import cleanup_cli, common
from slimemold.commands.common import ClockPaths
from slimemold.config import service_policy
from slimemold.diagnostics import cleanup_store, cleanup_use
from slimemold.diagnostics.cleanup_config import Mode, Settings
from slimemold.runtime.store import NAME as HISTORY


class Desk:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.state = self.root / "state"
        self.config = self.root / "cleanup.toml"
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.write("apply")

    def write(self, mode: str, more: str = "") -> None:
        self.config.write_text(f'mode = "{mode}"\n{more}scratch_roots = ["{self.scratch}"]\n')

    def target(self) -> Path:
        path = cargo(self.scratch / "target")
        age(path, 1_000_000_000)
        return path

    def main(self, *args: str) -> int:
        config = ["--config", str(self.config)] if args[0] == "run" else []
        return main(["cleanup", *args, *config, "--state-dir", str(self.state)])

    def runs(self) -> list[Path]:
        return sorted((self.state / "cleanup/runs").glob("*.json"))


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Desk:
    tools = tmp_path / "tools"
    tools.mkdir()
    reporter = tools / "hooklinesinker"
    reporter.write_text('#!/bin/sh\necho \'{"protocol": 1, "sessions": [], "problems": []}\'\n')
    lsof = tools / "lsof"
    lsof.write_text(
        f"#!/bin/sh\nprintf 'p{os.getpid()}\\ncpython\\n'\nprintf 'n%s\\n' {tmp_path}/scratch\n"
    )
    for script in (reporter, lsof):
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(cleanup_use, "LSOF", str(lsof))
    monkeypatch.setattr(cleanup_cli, "temporary_directories", tuple)
    later = datetime.now(UTC) + timedelta(days=30)
    real = cleanup_cli.tools
    monkeypatch.setattr(
        cleanup_cli,
        "tools",
        lambda *args, **more: replace(real(*args, **more), clock=lambda: later),
    )
    return Desk(tmp_path)


def test_apply_removes_records_and_reports(desk: Desk, capsys: pytest.CaptureFixture[str]) -> None:
    target = desk.target()

    assert desk.main("run", "--apply", "--json") == 0

    record = json.loads(capsys.readouterr().out)
    assert [row["path"] for row in record["deleted"]] == [str(target)]
    assert not target.exists()
    [saved] = desk.runs()
    stored = json.loads(saved.read_text())
    assert {"event": "cleanup-run", "status": "ok", **stored} == record
    with closing(sqlite3.connect(desk.state / HISTORY)) as db:
        rows = "".join(str(row) for row in db.execute("SELECT * FROM events"))
    assert "cleanup-run" in rows

    assert desk.main("report", "--json") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["deleted"]["allocated_bytes"] == record["total_deleted_bytes"]
    assert report["latest"] == stored


@pytest.mark.parametrize(
    ("mode", "dry_run", "apply", "scheduled", "expected"),
    [
        pytest.param("apply", False, False, False, "dry_run", id="no-flag"),
        pytest.param("apply", True, False, True, "dry_run", id="scheduled-dry-run"),
        pytest.param("dry_run", False, False, True, "dry_run", id="scheduled-in-dry-run-mode"),
        pytest.param("apply", False, True, False, "apply", id="apply"),
        pytest.param("apply", False, False, True, "apply", id="scheduled"),
    ],
)
def test_deleting_takes_the_mode_and_a_request(
    mode: Mode, dry_run: bool, apply: bool, scheduled: bool, expected: str
) -> None:
    chosen = cleanup_cli.chosen_mode(
        Settings(mode=mode), dry_run=dry_run, apply=apply, scheduled=scheduled
    )

    assert chosen == expected


def test_run_without_a_flag_only_lists(desk: Desk, capsys: pytest.CaptureFixture[str]) -> None:
    target = desk.target()

    assert desk.main("run") == 0
    assert capsys.readouterr().out.startswith("Would delete: 1\n")
    assert target.is_dir()


def test_shared_temporary_directory_is_refused(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cleanup_cli, "temporary_directories", lambda: (desk.scratch,))
    target = desk.target()

    assert desk.main("run", "--apply") == 1
    assert "shared temporary" in capsys.readouterr().err
    assert target.is_dir()


def test_search_path_holds_what_the_system_lists(tmp_path: Path) -> None:
    (tmp_path / "paths.d").mkdir()
    (tmp_path / "paths").write_text("/usr/local/bin\n")
    (tmp_path / "paths.d/10-tool").write_text("/opt/tool/bin\n")

    found = cleanup_cli.search_path(Path("/home/me"), {"PATH": "/usr/bin"}, tmp_path)

    assert found.split(":") == [
        "/usr/bin",
        "/home/me/.local/bin",
        "/home/me/bin",
        "/usr/local/bin",
        "/opt/tool/bin",
    ]


def test_scheduled_run_removes_in_apply_mode(desk: Desk) -> None:
    target = desk.target()

    assert desk.main("run", "--scheduled") == 0
    assert not target.exists()


def test_apply_is_refused_in_dry_run_mode(desk: Desk, capsys: pytest.CaptureFixture[str]) -> None:
    desk.write("dry_run")
    target = desk.target()

    assert desk.main("run", "--apply") == 1
    assert "--apply needs mode" in capsys.readouterr().err
    assert target.is_dir()
    assert desk.runs() == []


def test_unusable_session_reporter_keeps_everything_and_fails_the_run(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    (desk.root / "tools/hooklinesinker").write_text("#!/bin/sh\nexit 3\n")
    target = desk.target()

    assert desk.main("run", "--apply", "--json") == 1

    record = json.loads(capsys.readouterr().out)
    assert record["kept"][0]["reason"] == "in_use_unknown"
    assert "live sessions could not be listed" in record["errors"][0]
    assert target.is_dir()


def test_missing_config_does_nothing(desk: Desk, capsys: pytest.CaptureFixture[str]) -> None:
    desk.config.unlink()

    assert desk.main("run", "--apply") == 0
    assert capsys.readouterr().out == "slimemold cleanup run: unconfigured\n"


def test_second_run_does_not_wait(desk: Desk, capsys: pytest.CaptureFixture[str]) -> None:
    target = desk.target()

    with cleanup_store.lock(desk.state):
        assert desk.main("run", "--apply") == 0

    assert capsys.readouterr().out == "slimemold cleanup run: busy\n"
    assert target.is_dir()


def test_report_as_text_names_sizes_and_reasons(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    (desk.scratch / "notes").mkdir()
    desk.main("run")
    capsys.readouterr()

    assert desk.main("report") == 0

    printed = capsys.readouterr().out
    assert "Last 14 days: 1 runs" in printed
    assert f"{desk.scratch}/notes  not_a_recognized_artifact" in printed


class Spawned:
    def __init__(self) -> None:
        self.calls: list[tuple[Sequence[str], Mapping[str, str]]] = []

    def __call__(self, argv: Sequence[str], env: Mapping[str, str]) -> None:
        self.calls.append((argv, env))


def paths(desk: Desk) -> ClockPaths:
    folder = desk.root / "config/slimemold"
    folder.mkdir(parents=True, exist_ok=True)
    desk.config = folder / "cleanup.toml"
    return ClockPaths(desk.root / "home", desk.root / "config", desk.state, {"PATH": "/usr/bin"})


def at(hour: int, day: int = 30) -> datetime:
    return datetime(2026, 3, day, hour, 30, tzinfo=UTC)


def test_clock_starts_one_run_a_day(desk: Desk) -> None:
    clock, spawned = paths(desk), Spawned()
    desk.write("apply", 'at = "04:00"\nzone = "Europe/Berlin"\n')

    started = [
        cleanup_cli.start_due(clock, {}, moment, spawned)
        for moment in (at(1), at(2), at(3), at(1, 31), at(2, 31))
    ]

    assert started == ["not-due", "started", "not-due", "not-due", "started"]


def test_clock_hands_only_the_github_token_to_the_run(desk: Desk) -> None:
    clock, spawned = paths(desk), Spawned()
    desk.write("apply", 'at = "00:00"\n')
    secrets = {"GH_TOKEN": "a", "GH_TOKEN_ACME": "b", "OTHER_TOKEN": "c"}

    cleanup_cli.start_due(clock, secrets, at(1), spawned)

    [(argv, env)] = spawned.calls
    assert argv[-4:] == ("cleanup", "run", "--as-clock", "--scheduled")
    assert env == {"PATH": "/usr/bin", "GH_TOKEN": "a", "GH_TOKEN_ACME": "b"}


def test_slot_just_before_midnight_is_served_after_it(desk: Desk) -> None:
    clock, spawned = paths(desk), Spawned()
    desk.write("apply", 'at = "23:58"\n')

    cleanup_cli.start_due(clock, {}, at(12, 29), spawned)

    assert cleanup_cli.start_due(clock, {}, at(0, 30), spawned) == "started"


def test_broken_config_starts_one_run_a_day_that_will_fail(desk: Desk) -> None:
    clock, spawned = paths(desk), Spawned()
    desk.config.write_text("mode = [")

    started = [cleanup_cli.start_due(clock, {}, at(hour), spawned) for hour in (1, 2)]

    assert started == ["started", "not-due"]


def test_config_without_a_time_is_not_scheduled(desk: Desk) -> None:
    clock, spawned = paths(desk), Spawned()
    desk.write("apply")

    assert cleanup_cli.start_due(clock, {}, at(12), spawned) == "skipped"
    assert spawned.calls == []


def as_clock(
    desk: Desk,
    monkeypatch: pytest.MonkeyPatch,
    *decisions: Literal["allowed", "paused", "unavailable"],
) -> int:
    clock = replace(paths(desk), env=dict(os.environ))
    desk.write("apply")
    answers = iter(decisions)
    monkeypatch.setattr(common, "clock_paths", lambda _: clock)
    monkeypatch.setattr(common, "service_paths", lambda found: found)
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision(next(answers, decisions[-1]), "maintenance"),
    )
    return main(["cleanup", "run", "--as-clock", "--scheduled", "--json"])


def test_paused_service_deletes_nothing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = desk.target()

    assert as_clock(desk, monkeypatch, "paused") == 0
    assert json.loads(capsys.readouterr().out)["status"] == "paused"
    assert target.is_dir()


def test_pause_after_the_start_deletes_nothing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = desk.target()

    assert as_clock(desk, monkeypatch, "allowed", "paused") == 0
    assert json.loads(capsys.readouterr().out)["kept"][0]["reason"] == "service_paused"
    assert target.is_dir()


def test_service_policy_that_becomes_unreadable_fails_the_run(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = desk.target()

    assert as_clock(desk, monkeypatch, "allowed", "unavailable") == 1
    assert target.is_dir()


def test_open_task_of_the_account_counts_with_another_state_folder(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Path, ...]] = []
    monkeypatch.setattr(cleanup_use, "look", lambda clocks, *_: seen.append(clocks))
    monkeypatch.setattr(common, "clock_state_dir", lambda _: desk.root / "account")
    clock = paths(desk)

    cleanup_cli.tools(clock, Settings(), as_clock=False).look()

    assert seen == [(desk.state, desk.root / "account")]


def test_unreadable_service_policy_fails_the_run(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = desk.target()

    assert as_clock(desk, monkeypatch, "unavailable") == 1
    assert target.is_dir()
