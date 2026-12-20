import json
import tomllib
from pathlib import Path

import pytest

from slimemold.cli import main
from slimemold.layout import load_agents, parse_agent
from slimemold.service_policy import ClockPolicy
from slimemold.store import NAME, read
from slimemold.sync import BEGIN, merge_config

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


def test_sync_refuses_schedule_collision(config: Path) -> None:
    save(config.parent / "agents/sample/agent.toml", MANIFEST)
    config.write_text('schedule_file = "prompt files/sample.md"\n' + config.read_text())
    assert main(["sync", "--config", str(config)]) == 1
    assert not (config.parent / "bellhop.toml").exists()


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
