import json
import os
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from slimemold.cli import main
from slimemold.layout import load_agents, parse_agent
from slimemold.service_policy import ClockPolicy
from slimemold.store import NAME, read
from slimemold.sync import (
    BEGIN,
    ProbeContents,
    check_output_collisions,
    load_settings,
    merge_config,
    probe_output_entries,
)

MANIFEST = 'harness = "pi"\nmodel = "provider/model"\neffort = "high"\n'


def save(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    save(
        path,
        """agents_dir = "agents"
prompt_dir = "prompt files"
wrapper_dir = "wrap"
bellhop_config = "bellhop.toml"
default_cwd = "work"
[homes]
claude = "harness/claude"
codex = "harness/codex"
pi = "harness/pi"
""",
    )
    return path


def test_sync_materializes_prompts_and_launch_commands(config: Path) -> None:
    base = config.parent
    root = base / "agents"
    save(root / "AGENTS.md", "First")
    save(root / "team/AGENTS.md", "Second")
    save(root / "team/reviewer/AGENTS.md", "Third")
    save(root / "team/reviewer/agent.toml", MANIFEST)
    save(root / "tools/author/agent.toml", MANIFEST.replace('"pi"', '"codex"') + 'cwd = "~/dev"')
    save(root / "scout/agent.toml", MANIFEST.replace('"pi"', '"claude"'))
    original = 'tmux_socket = "custom"\n[agents.handmade]\nharness = "pi"\n'
    path = base / "bellhop.toml"
    save(path, original)
    args = ["sync", "--config", str(config)]

    assert main(args) == 0
    rendered = path.read_text()
    assert rendered.startswith(original)
    agents = tomllib.loads(rendered)["agents"]
    assert set(agents) == {"author", "reviewer", "scout", "handmade"}
    prompts = base / "prompt files"
    cmd = [str(base / "wrap/fleet-codex"), "provider/model", "high", str(prompts / "author.md")]
    assert agents["author"] == {
        "command": cmd,
        "server_command": [*cmd, "app-server"],
        "cwd": "~/dev",
        "harness": "codex",
        "env": {"CODEX_HOME": str(base / "harness/codex")},
    }
    assert agents["scout"]["env"] == {"CLAUDE_CONFIG_DIR": str(base / "harness/claude")}
    assert agents["reviewer"]["env"] == {"PI_CODING_AGENT_DIR": str(base / "harness/pi")}
    assert agents["reviewer"]["cwd"] == str(base / "work")
    prompt = prompts / "reviewer.md"
    assert prompt.read_text() == (
        "# AGENTS.md\n\nFirst\n\n# team/AGENTS.md\n\nSecond\n\n# team/reviewer/AGENTS.md\n\nThird\n"
    )
    assert prompt.stat().st_mode & 0o777 == 0o600
    assert (prompts / "author.md").read_text() == "# AGENTS.md\n\nFirst\n"
    assert main(args) == 0
    assert path.read_text() == rendered

    (root / "scout/agent.toml").unlink()
    save(path, rendered + "[extra]\nvalue = 2\n")
    assert main(args) == 0
    synced = tomllib.loads(path.read_text())
    assert set(synced["agents"]) == {"author", "reviewer", "handmade"}
    assert synced["extra"] == {"value": 2}
    assert (prompts / "scout.md").read_text() == "# AGENTS.md\n\nFirst\n"


@pytest.mark.parametrize(
    ("name", "manifest", "error"),
    [
        ("_invalid", MANIFEST, "name"),
        ("a" * 65, MANIFEST, "name"),
        ("a", MANIFEST + "skip = true", "unknown agent keys"),
        ("a", MANIFEST.replace('"pi"', '"other"'), "harness"),
        ("a", MANIFEST.replace('"provider/model"', '"local"'), "provider/model"),
        ("a", MANIFEST.replace('"high"', "1"), "effort"),
        ("a", MANIFEST + 'restart = "24:59"', "HH:MM"),
        ("a", MANIFEST + 'keepalive = "yes"', "keepalive"),
        ("a", MANIFEST + 'wake = "9:10"', "wake: expected HH:MM"),
        ("a", MANIFEST + 'wake = "09:10"\nkeepalive = true', "keepalive already launches"),
        ("a", MANIFEST + 'wake_days = ["wed"]', "needs wake"),
        ("a", MANIFEST + 'wake = "09:10"\nwake_days = []', "wake_days: expected"),
        ("a", MANIFEST + 'wake = "09:10"\nwake_days = "wed"', "wake_days: expected"),
        ("a", MANIFEST + 'wake = "09:10"\nwake_days = ["Wed"]', "wake_days: expected"),
        ("a", MANIFEST + 'wake = "09:10"\nwake_days = [["wed"]]', "wake_days: expected"),
        ("a", MANIFEST + 'wake = "09:10"\nwake_days = ["wed", "wed"]', "wake_days: expected"),
        ("a", MANIFEST + 'cwd = ""', "cwd"),
    ],
)
def test_bad_agent_definition(name: str, manifest: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        parse_agent(name, manifest, [])


def test_unknown_key_does_not_partially_sync(config: Path) -> None:
    root = config.parent / "agents"
    save(root / "a/agent.toml", MANIFEST)
    save(root / "b/agent.toml", MANIFEST + 'effrot = "low"')
    assert main(["sync", "--config", str(config)]) == 1
    assert not (config.parent / "prompt files").exists()
    assert not (config.parent / "bellhop.toml").exists()


def test_fork_settings_are_read_as_paths(config: Path) -> None:
    save(
        config,
        'launcher_file = "launcher.toml"\n'
        + config.read_text()
        + '\n[fork]\nringleader = "~/rl"\n',
    )

    settings = load_settings(config, account_home=Path("/account"))

    assert settings.launcher_file == config.parent / "launcher.toml"
    assert (settings.fork.ringleader, settings.fork.verified) == (Path("/account/rl"), None)


def test_load_settings_expands_tilde_against_account_home_when_home_is_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = tmp_path / "account"
    foreign = tmp_path / "harness-home"
    monkeypatch.setenv("HOME", str(foreign))
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(foreign))
    monkeypatch.setattr("slimemold.service_policy.service_home", lambda: account)
    config = tmp_path / "config.toml"
    save(
        config,
        'agents_dir = "~/agents"\n'
        'prompt_dir = "~/prompts"\n'
        'wrapper_dir = "~/bin"\n'
        'bellhop_config = "~/.config/bellhop/config.toml"\n'
        'default_cwd = "~/work"\n'
        'schedule_file = "~/jobs.schedule"\n'
        "[homes]\n"
        'antigravity = "~/harness/antigravity"\n',
    )
    settings = load_settings(config)
    assert settings.agents_dir == account / "agents"
    assert settings.prompt_dir == account / "prompts"
    assert settings.wrapper_dir == account / "bin"
    assert settings.bellhop_config == account / ".config/bellhop/config.toml"
    assert settings.default_cwd == account / "work"
    assert settings.schedule_file == account / "jobs.schedule"
    assert settings.homes["antigravity"] == account / "harness/antigravity"
    explicit = tmp_path / "explicit"
    assert load_settings(config, account_home=explicit).agents_dir == explicit / "agents"


def test_load_settings_keeps_temporary_home_when_antigravity_home_differs_or_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = tmp_path / "account"
    trial = tmp_path / "trial-home"
    other = tmp_path / "other-antigravity"
    monkeypatch.setattr("slimemold.service_policy.service_home", lambda: account)
    monkeypatch.setenv("HOME", str(trial))
    monkeypatch.delenv("ANTIGRAVITY_HOME", raising=False)
    config = trial / ".config/slimemold/config.toml"
    save(trial / "agents/sample/agent.toml", MANIFEST)
    save(
        config,
        'agents_dir = "~/agents"\n'
        'prompt_dir = "~/prompts"\n'
        'wrapper_dir = "~/bin"\n'
        'bellhop_config = "~/.config/bellhop/config.toml"\n'
        'default_cwd = "~/work"\n'
        "[homes]\n"
        'pi = "~/harness/pi"\n',
    )
    assert load_settings(config).agents_dir == trial / "agents"

    monkeypatch.setenv("ANTIGRAVITY_HOME", str(other))
    assert load_settings(config).agents_dir == trial / "agents"
    assert main(["sync", "--config", str(config)]) == 0
    assert (trial / ".config/bellhop/config.toml").exists()
    assert not (account / ".config/bellhop/config.toml").exists()


def test_an_unknown_fork_setting_is_refused(config: Path) -> None:
    save(config, config.read_text() + '\n[fork]\nother = "x"\n')

    with pytest.raises(ValueError, match="fork: expected a table with ringleader and verified"):
        load_settings(config)


def test_refuses_manual_name_collision(config: Path) -> None:
    original = '[agents.name]\nharness = "codex"\n'
    path = config.parent / "bellhop.toml"
    save(path, original)
    save(config.parent / "agents/name/agent.toml", MANIFEST)
    assert main(["sync", "--config", str(config)]) == 1
    assert path.read_text() == original


def test_sync_publishes_restart_schedule_only_when_configured(config: Path) -> None:
    path = config.parent / "schedule.jsonl"
    save(config.parent / "agents/sample/agent.toml", MANIFEST + 'restart = "04:20"')
    save(config.parent / "agents/other/agent.toml", MANIFEST)
    assert main(["sync", "--config", str(config)]) == 0
    assert not path.exists()
    config.write_text('schedule_file = "schedule.jsonl"\n' + config.read_text())
    assert main(["sync", "--config", str(config)]) == 0
    assert json.loads(path.read_text().splitlines()[1]) == {
        "agent": "sample",
        "action": "restart",
        "cron": "20 4 * * *",
    }
    (config.parent / "agents/sample/agent.toml").write_text(MANIFEST)
    assert main(["sync", "--config", str(config)]) == 0
    assert path.read_text().splitlines() == ["# Generated by slimemold sync"]


def test_sync_adds_and_removes_only_the_opted_in_keepalive(config: Path) -> None:
    config.write_text('schedule_file = "schedule.jsonl"\n' + config.read_text())
    manifest = config.parent / "agents/sample/agent.toml"
    daily = MANIFEST + 'restart = "04:30"\n'
    save(manifest, daily + "keepalive = true\n")
    save(config.parent / "agents/other/agent.toml", MANIFEST)
    schedule = config.parent / "schedule.jsonl"
    assert main(["sync", "--config", str(config)]) == 0
    restart = {"agent": "sample", "action": "restart", "cron": "30 4 * * *"}
    assert [json.loads(row) for row in schedule.read_text().splitlines()[1:]] == [
        restart,
        {"agent": "sample", "action": "launch", "cron": "*/30 * * * *"},
    ]
    save(manifest, daily)
    assert main(["sync", "--config", str(config)]) == 0
    assert [json.loads(row) for row in schedule.read_text().splitlines()[1:]] == [restart]


def test_sync_writes_one_daily_launch_for_an_agent_with_a_wake_time(config: Path) -> None:
    config.write_text('schedule_file = "schedule.jsonl"\n' + config.read_text())
    manifest = config.parent / "agents/sample/agent.toml"
    save(manifest, MANIFEST + 'restart = "04:30"\nwake = "09:05"\n')
    schedule = config.parent / "schedule.jsonl"
    assert main(["sync", "--config", str(config)]) == 0
    assert [json.loads(row) for row in schedule.read_text().splitlines()[1:]] == [
        {"agent": "sample", "action": "restart", "cron": "30 4 * * *"},
        {"agent": "sample", "action": "launch", "cron": "5 9 * * *"},
    ]
    save(manifest, MANIFEST)
    assert main(["sync", "--config", str(config)]) == 0
    assert schedule.read_text().splitlines() == ["# Generated by slimemold sync"]


def test_sync_limits_a_wake_to_the_named_weekdays(config: Path) -> None:
    config.write_text('schedule_file = "schedule.jsonl"\n' + config.read_text())
    manifest = config.parent / "agents/sample/agent.toml"
    save(manifest, MANIFEST + 'wake = "06:15"\nwake_days = ["sat", "sun", "wed"]\n')
    assert main(["sync", "--config", str(config)]) == 0
    rows = (config.parent / "schedule.jsonl").read_text().splitlines()[1:]
    assert [json.loads(row) for row in rows] == [
        {"agent": "sample", "action": "launch", "cron": "15 6 * * 0,3,6"}
    ]


def test_clock_cli_uses_only_installed_policy_and_default_locations(
    config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def no_call(*args: object, **kwargs: object) -> None:
        pytest.fail("unexpected service call")

    monkeypatch.setattr("slimemold.clock_io.subprocess.run", no_call)
    monkeypatch.setattr("slimemold.service_policy.service_home", lambda: tmp_path)
    monkeypatch.setattr(
        "slimemold.service_policy.installed_policy", lambda: ClockPolicy(frozenset({"sample"}))
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "alternate"))
    monkeypatch.setenv("HOME", str(tmp_path / "untrusted-home"))
    args = ["tick", "--as-clock"]
    service = tmp_path / ".config/slimemold/config.toml"
    save(service, config.read_text())
    assert main(args) == 1
    service.write_text(
        'schedule_file="~/jobs.schedule"\nclock_recipients=["sample","other"]\n'
        + service.read_text()
    )
    path = tmp_path / "jobs.schedule"
    save(path, '{"agent":"sample","action":"restart","cron":"* * * * *"}')
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-2])["status"] == "preview"
    save(path, '{"agent":"other","action":"restart","cron":"* * * * *"}')
    assert main(args) == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-2])["status"] == "error"
    assert main([*args, "--apply"]) == 1
    assert json.loads(capsys.readouterr().err)["event"] == "tick"
    for flag in ("--schedule", "--state-dir", "--config"):
        assert main([*args, flag, str(config)]) == 1
    clock = tmp_path / ".local/state/slimemold/clock"
    assert [p.name for p in clock.iterdir()] == [NAME]
    finish = read(clock / NAME).records[-1].entry
    assert (finish.kind, finish.body["exit"]) == ("run-finish", 1)


def test_explicit_config_and_schedule_are_incompatible(config: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["tick", "--config", str(config), "--schedule", "another", "--apply"])
    assert exc.value.code == 2


def test_sync_leaves_handwritten_schedule_intact(config: Path) -> None:
    save(config.parent / "agents/sample/agent.toml", MANIFEST)
    config.write_text('schedule_file="manual.schedule"\n' + config.read_text())
    path = config.parent / "manual.schedule"
    original = b'{"agent":"manual","cron":"1 1 * * *","action":"launch"}\n'
    path.write_bytes(original)
    assert main(["sync", "--config", str(config)]) == 1
    assert path.read_bytes() == original


def test_sync_refuses_schedule_collision(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    save(config.parent / "agents/sample/agent.toml", MANIFEST)
    config.write_text('schedule_file = "prompt files/sample.md"\n' + config.read_text())
    assert main(["sync", "--config", str(config)]) == 1
    error = capsys.readouterr().err
    assert "output collision: prompt sample " in error
    assert f" and schedule {config.parent / 'prompt files/sample.md'}" in error
    assert not (config.parent / "bellhop.toml").exists()
    assert not (config.parent / "prompt files/sample.md").exists()


@pytest.mark.parametrize("alias", [False, True])
@pytest.mark.parametrize("resync", [False, True])
def test_prompt_config_collision_precedes_all_writes(
    config: Path, alias: bool, resync: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    base = config.parent
    save(base / "agents/a/agent.toml", MANIFEST)
    config.write_text('schedule_file = "schedule.jsonl"\n' + config.read_text())
    args = ["sync", "--config", str(config)]
    if alias:
        (base / "prompt files").mkdir()
        (base / "alias").symlink_to(base / "prompt files", target_is_directory=True)
    target = "alias/z.md" if alias else "prompt files/z.md"
    if resync:
        config.write_text(
            config.read_text().replace(
                'bellhop_config = "bellhop.toml"', f'bellhop_config = "{target}"'
            )
        )
        assert main(args) == 0
    else:
        save(base / "prompt files/z.md", 'manual = "preserve"\n')
        save(base / "prompt files/a.md", "preserve other prompt")
        save(base / "schedule.jsonl", "# Generated by slimemold sync\npreserve\n")
    save(base / "agents/a/AGENTS.md", "changed prompt")
    save(base / "agents/a/agent.toml", MANIFEST + 'restart = "04:20"\n')
    save(base / "agents/z/agent.toml", MANIFEST)
    before = {p: p.read_bytes() for p in (base / "prompt files").iterdir()}
    schedule_before = (base / "schedule.jsonl").read_bytes()
    config.write_text(
        config.read_text().replace(
            'bellhop_config = "bellhop.toml"', f'bellhop_config = "{target}"'
        )
    )
    assert main(args) == 1
    error = capsys.readouterr().err
    assert "bellhop config" in error and "prompt z" in error
    assert target in error and "prompt files/z.md" in error
    assert {p: p.read_bytes() for p in (base / "prompt files").iterdir()} == before
    assert (base / "schedule.jsonl").read_bytes() == schedule_before


def test_collision_through_parent_alias_with_missing_directory(config: Path) -> None:
    base = config.parent
    save(base / "agents/sample/agent.toml", MANIFEST)
    (base / "output").mkdir()
    (base / "alias").symlink_to(base / "output", target_is_directory=True)
    config.write_text(
        config.read_text()
        .replace('prompt_dir = "prompt files"', 'prompt_dir = "output/new"')
        .replace('bellhop_config = "bellhop.toml"', 'bellhop_config = "alias/new/sample.md"')
    )
    assert main(["sync", "--config", str(config)]) == 1
    assert not (base / "output/new").exists()


def test_collision_through_dangling_parent_alias_is_refused(config: Path) -> None:
    base = config.parent
    save(base / "agents/sample/agent.toml", MANIFEST)
    (base / "alias").symlink_to(base / "new", target_is_directory=True)
    config.write_text(
        config.read_text()
        .replace('prompt_dir = "prompt files"', 'prompt_dir = "new"')
        .replace('bellhop_config = "bellhop.toml"', 'bellhop_config = "alias/sample.md"')
    )
    assert main(["sync", "--config", str(config)]) == 1
    assert not (base / "new").exists()


def test_distinct_hard_link_destinations_are_allowed(config: Path) -> None:
    base = config.parent
    save(base / "agents/sample/agent.toml", MANIFEST)
    config.write_text(
        config.read_text().replace(
            'bellhop_config = "bellhop.toml"', 'bellhop_config = "prompt files/config.toml"'
        )
    )
    config_path = base / "prompt files/config.toml"
    save(config_path, 'manual = "preserve"\n')
    prompt = base / "prompt files/sample.md"
    prompt.hardlink_to(config_path)
    assert main(["sync", "--config", str(config)]) == 0
    assert tomllib.loads(config_path.read_text())["manual"] == "preserve"
    assert prompt.read_text() == ""
    assert config_path.stat().st_ino != prompt.stat().st_ino


def test_case_alias_collision_uses_filesystem_rules(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = config.parent
    save(base / "agents/sample/agent.toml", MANIFEST)
    directory = base / "prompt files"
    directory.mkdir()
    marker = directory / "CaseProbe"
    marker.touch()
    insensitive = (directory / "caseprobe").exists()
    marker.unlink()
    config.write_text(
        config.read_text().replace(
            'bellhop_config = "bellhop.toml"', 'bellhop_config = "prompt files/SAMPLE.md"'
        )
    )
    result = main(["sync", "--config", str(config)])
    if insensitive:
        assert result == 1
        assert "output collision" in capsys.readouterr().err
        assert list(directory.iterdir()) == []
    else:
        assert result == 0
        assert (directory / "SAMPLE.md").is_file()
        assert (directory / "sample.md").is_file()


def test_prompt_leaf_symlink_is_still_refused(config: Path) -> None:
    base = config.parent
    save(base / "agents/sample/agent.toml", MANIFEST)
    save(base / "target", "preserve")
    (base / "prompt files").mkdir()
    (base / "prompt files/sample.md").symlink_to(base / "target")
    assert main(["sync", "--config", str(config)]) == 1
    assert (base / "target").read_text() == "preserve"


def test_later_prompt_symlink_does_not_replace_earlier_prompt(config: Path) -> None:
    base = config.parent
    save(base / "agents/a/agent.toml", MANIFEST)
    save(base / "agents/z/agent.toml", MANIFEST)
    save(base / "prompt files/a.md", "preserve")
    save(base / "schedule.jsonl", "# Generated by slimemold sync\n")
    (base / "prompt files/z.md").symlink_to(base / "schedule.jsonl")
    config.write_text('schedule_file = "schedule.jsonl"\n' + config.read_text())
    assert main(["sync", "--config", str(config)]) == 1
    assert (base / "prompt files/a.md").read_text() == "preserve"
    assert (base / "schedule.jsonl").read_text() == "# Generated by slimemold sync\n"


def test_schedule_bellhop_collision_precedes_writes(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = config.parent
    save(base / "agents/a/agent.toml", MANIFEST)
    config.write_text('schedule_file = "bellhop.toml"\n' + config.read_text())
    assert main(["sync", "--config", str(config)]) == 1
    error = capsys.readouterr().err
    assert "output collision: bellhop config " in error
    assert f" and schedule {base / 'bellhop.toml'}" in error
    assert not (base / "prompt files/a.md").exists()
    assert not (base / "bellhop.toml").exists()


@pytest.mark.parametrize("parent_alias", [False, True])
def test_output_comparison_uses_filesystem_georgian_equivalence(
    tmp_path: Path, parent_alias: bool
) -> None:
    first_name, second_name = "\u10a0", "\u10d0"
    check = tmp_path / "comparison"
    check.mkdir()
    save(check / first_name, "fixture")
    aliases = (check / second_name).exists()
    target = tmp_path / "outputs"
    target.mkdir()
    first = target / first_name / "file" if parent_alias else target / first_name
    second = target / second_name / "file" if parent_alias else target / second_name
    outputs = [("first", first), ("second", second)]
    if aliases:
        with pytest.raises(ValueError, match="output collision"):
            check_output_collisions(outputs)
    else:
        check_output_collisions(outputs)
    assert list(target.iterdir()) == []


def test_probe_refuses_uncreated_parent_with_dotdot(tmp_path: Path) -> None:
    outputs = [
        ("first", tmp_path / "missing/../first"),
        ("second", tmp_path / "second"),
    ]
    with pytest.raises(ValueError, match="cannot compare output destination"):
        check_output_collisions(outputs)
    assert list(tmp_path.iterdir()) == []


def test_probe_closes_file_when_stat_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    original_open = os.open
    original_fstat = os.fstat
    created: list[int] = []

    def record_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        fd = original_open(path, flags, mode, dir_fd=dir_fd)
        if flags & os.O_CREAT:
            created.append(fd)
        return fd

    def fail_stat(fd: int) -> os.stat_result:
        raise OSError("fixture stat failure")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", record_open)
            patch.setattr(os, "fstat", fail_stat)
            with pytest.raises(OSError, match="fixture stat failure"):
                probe_output_entries(
                    root_fd, [("prompt", tmp_path / "sample.md", ())], ProbeContents()
                )
        assert len(created) == 1
        with pytest.raises(OSError):
            original_fstat(created[0])
    finally:
        os.close(root_fd)


def test_probe_reports_original_failure_when_cleanup_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_fstat = os.fstat

    def fail_file_stat(fd: int) -> os.stat_result:
        info = original_fstat(fd)
        if stat.S_ISREG(info.st_mode):
            raise OSError("fixture stat failure")
        return info

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", fail_file_stat)
        with pytest.raises(ValueError, match=r"fixture stat failure.*probe cleanup incomplete"):
            check_output_collisions([("first", tmp_path / "a"), ("second", tmp_path / "b")])
    assert not (tmp_path / "a").exists()
    assert not (tmp_path / "b").exists()


def test_probe_cleanup_preserves_unrecognized_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def inject_foreign(
        root_fd: int, outputs: list[tuple[str, Path, tuple[str, ...]]], contents: ProbeContents
    ) -> None:
        probe_output_entries(root_fd, outputs, contents)
        fd = os.open("foreign", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=root_fd)
        with os.fdopen(fd, "w") as stream:
            stream.write("preserve")

    monkeypatch.setattr("slimemold.sync.probe_output_entries", inject_foreign)
    with pytest.raises(ValueError, match="cannot compare output destinations"):
        check_output_collisions([("first", tmp_path / "a"), ("second", tmp_path / "b")])
    scratch = list(tmp_path.iterdir())
    assert len(scratch) == 1
    assert [path.name for path in scratch[0].iterdir()] == ["foreign"]
    assert (scratch[0] / "foreign").read_text() == "preserve"


def test_probe_cleanup_refuses_replaced_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def replace_entry(
        root_fd: int, outputs: list[tuple[str, Path, tuple[str, ...]]], contents: ProbeContents
    ) -> None:
        probe_output_entries(root_fd, outputs, contents)
        fd = os.open("replacement", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=root_fd)
        with os.fdopen(fd, "w") as stream:
            stream.write("preserve")
        os.replace("replacement", "a", src_dir_fd=root_fd, dst_dir_fd=root_fd)

    monkeypatch.setattr("slimemold.sync.probe_output_entries", replace_entry)
    with pytest.raises(ValueError, match="probe file changed"):
        check_output_collisions([("first", tmp_path / "a"), ("second", tmp_path / "b")])
    scratch = list(tmp_path.iterdir())
    assert len(scratch) == 1
    assert (scratch[0] / "a").read_text() == "preserve"


def test_probe_cleans_deep_paths_with_low_descriptor_limit(tmp_path: Path) -> None:
    script = """
import resource
import sys
from pathlib import Path
from slimemold.sync import check_output_collisions
resource.setrlimit(resource.RLIMIT_NOFILE, (32, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
root = Path(sys.argv[1])
parent = root.joinpath(*(f"d{i}" for i in range(48)))
check_output_collisions([("first", parent / "a"), ("second", parent / "b")])
assert list(root.iterdir()) == []
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_refuses_partial_managed_block() -> None:
    with pytest.raises(ValueError, match="markers"):
        merge_config(BEGIN + "\n", [])


def test_refuses_duplicate_names(tmp_path: Path) -> None:
    for group in ("first", "second"):
        save(tmp_path / group / "same/agent.toml", MANIFEST)
    with pytest.raises(ValueError, match="duplicate agent"):
        load_agents(tmp_path)


def test_refuses_external_prompt_layer(tmp_path: Path) -> None:
    root = tmp_path / "agents"
    save(root / "sample/agent.toml", MANIFEST)
    save(tmp_path / "outside.md", "out of scope")
    (root / "AGENTS.md").symlink_to(tmp_path / "outside.md")
    with pytest.raises(ValueError, match="regular file"):
        load_agents(root)


def test_missing_checkout_does_not_remove_registered_agents(config: Path) -> None:
    path = config.parent / "bellhop.toml"
    original = merge_config("", ['[agents.example]\nharness = "pi"'])
    save(path, original)
    assert main(["sync", "--config", str(config)]) == 1
    assert path.read_text() == original


def test_sync_accepts_antigravity_agent_and_strength(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    save(
        cfg,
        """agents_dir = "agents"
prompt_dir = "prompts"
wrapper_dir = "wrap"
bellhop_config = "bellhop.toml"
default_cwd = "work"
[homes]
claude = "harness/claude"
antigravity = "harness/antigravity"
""",
    )
    root = tmp_path / "agents"
    save(root / "AGENTS.md", "Shared role")
    save(
        root / "strengths.toml",
        '[strong.google]\nharness = "antigravity"\nmodel = "gemini-example"\neffort = "medium"\n',
    )
    save(
        root / "lead/agent.toml",
        'harness = "antigravity"\nmodel = "gemini-example"\neffort = "medium"\n',
    )
    save(
        root / "backup/agent.toml",
        'harness = "claude"\nmodel = "sonnet"\neffort = "high"\nstrength = "strong"\n',
    )
    bellhop = tmp_path / "bellhop.toml"
    save(bellhop, "")
    assert main(["sync", "--config", str(cfg)]) == 0
    agents = tomllib.loads(bellhop.read_text())["agents"]
    assert agents["lead"] == {
        "command": [
            str(tmp_path / "wrap/fleet-antigravity"),
            "gemini-example",
            "medium",
            str(tmp_path / "prompts/lead.md"),
        ],
        "cwd": str(tmp_path / "work"),
        "harness": "antigravity",
        "env": {"ANTIGRAVITY_HOME": str(tmp_path / "harness/antigravity")},
    }
    assert agents["backup"]["env"] == {
        "CLAUDE_CONFIG_DIR": str(tmp_path / "harness/claude"),
        "ANTIGRAVITY_HOME": str(tmp_path / "harness/antigravity"),
    }
