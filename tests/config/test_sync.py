import json
import os
import time
import tomllib
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest

from slimemold.cli import main
from slimemold.config import sync as sync_mod
from slimemold.config.service_policy import ClockPolicy
from slimemold.config.sync import (
    BEGIN,
    END,
    GONE_DIR,
    check_output_collisions,
    gone_folder_name,
    gone_prompt_moves,
    installed_program,
    launch_operands,
    load_settings,
    merge_config,
    render,
)
from slimemold.providers import provider_out, provider_record, provider_return
from slimemold.runtime.files import replace_file as real_replace_file
from slimemold.runtime.layout import load_agents, parse_agent
from slimemold.runtime.store import NAME, read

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


@pytest.mark.parametrize(
    ("entry", "error"),
    [
        ("", r"expected home or \[homes\].antigravity"),
        ('home = ""', "home: expected a non-empty printable string"),
        ("native_image = false", "native_image: expected a non-empty printable string"),
        ('unknown = "value"', "antigravity_spore: expected a table of path overrides"),
    ],
)
def test_antigravity_spore_rejects_bad_settings(config: Path, entry: str, error: str) -> None:
    save(config, config.read_text() + "[antigravity_spore]\n" + entry)
    with pytest.raises(ValueError, match=error):
        load_settings(config)


def test_antigravity_home_alone_does_not_enable_spores(config: Path) -> None:
    save(config, config.read_text() + 'antigravity = "antigravity"\n')
    assert load_settings(config).antigravity_spore is None


def test_sync_materializes_prompts_and_launch_commands(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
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
    assert (
        f"Moved prompt files of gone agents to {prompts / 'gone'}: {prompts / 'scout.md'}"
        in capsys.readouterr().out
    )
    synced = tomllib.loads(path.read_text())
    assert set(synced["agents"]) == {"author", "reviewer", "handmade"}
    assert synced["extra"] == {"value": 2}
    assert not (prompts / "scout.md").exists()
    assert (prompts / "author.md").read_text() == "# AGENTS.md\n\nFirst\n"
    moved = list((prompts / GONE_DIR).iterdir())
    assert len(moved) == 1
    assert moved[0].name.startswith("scout-")
    assert (moved[0] / "scout.md").read_text() == "# AGENTS.md\n\nFirst\n"


def test_sync_never_moves_its_own_outputs(tmp_path: Path) -> None:
    base = tmp_path
    save(
        base / "config.toml",
        """agents_dir = "agents"
prompt_dir = "prompts"
wrapper_dir = "wrap"
bellhop_config = "prompts/gone.md"
default_cwd = "work"

[homes]
pi = "harness/pi"
""",
    )
    save(base / "agents/keep/agent.toml", MANIFEST)
    config = base / "config.toml"
    assert main(["sync", "--config", str(config)]) == 0
    bellhop = base / "prompts" / "gone.md"
    stale = (
        "[agents.gone]\n"
        'harness = "pi"\n'
        f'cwd = "{base / "work"}"\n'
        f'command = ["{base / "wrap/fleet-pi"}", "provider/model", "low", "{bellhop}"]\n'
        f'env = {{ PI_CODING_AGENT_DIR = "{base / "harness/pi"}" }}\n'
    )
    bellhop.write_text(bellhop.read_text().replace(END, stale + END))
    assert main(["sync", "--config", str(config)]) == 0
    assert bellhop.is_file()
    assert set(tomllib.loads(bellhop.read_text())["agents"]) == {"keep"}
    assert not (base / "prompts" / GONE_DIR).exists()


def test_sync_moves_only_files_the_replaced_entries_named(config: Path) -> None:
    base = config.parent
    root = base / "agents"
    save(root / "gone/agent.toml", MANIFEST)
    save(root / "stay/agent.toml", MANIFEST)
    save(base / "bellhop.toml", '[agents.handmade]\nharness = "pi"\n')
    args = ["sync", "--config", str(config)]
    assert main(args) == 0
    prompts = base / "prompt files"
    stray = prompts / "notes.md"
    stray.write_text("kept")
    handmade = prompts / "handmade.md"
    handmade.write_text("kept")
    nested = prompts / "jobs"
    nested.mkdir()
    old = nested / "gone.md"
    old.write_text("kept")
    (prompts / "gone.md").write_text("hand made")
    (root / "gone/agent.toml").unlink()
    assert main(args) == 0
    assert not (prompts / "gone.md").exists()
    assert stray.read_text() == "kept"
    assert handmade.read_text() == "kept"
    assert old.read_text() == "kept"
    assert (prompts / "stay.md").exists()
    moved = list((prompts / GONE_DIR).iterdir())
    assert [(path / "gone.md").read_text() for path in moved] == ["hand made"]


def test_sync_leaves_a_symlinked_prompt_of_a_gone_agent(config: Path) -> None:
    base = config.parent
    root = base / "agents"
    save(root / "gone/agent.toml", MANIFEST)
    assert main(["sync", "--config", str(config)]) == 0
    prompts = base / "prompt files"
    target = base / "target.md"
    target.write_text("kept")
    (prompts / "gone.md").unlink()
    (prompts / "gone.md").symlink_to(target)
    (root / "gone/agent.toml").unlink()
    assert main(["sync", "--config", str(config)]) == 0
    assert (prompts / "gone.md").is_symlink()
    assert target.read_text() == "kept"
    assert not (prompts / GONE_DIR).exists()


def test_gone_prompt_moves_names_files_and_touches_nothing(config: Path) -> None:
    base = config.parent
    root = base / "agents"
    save(root / "gone/agent.toml", MANIFEST)
    save(root / "stay/agent.toml", MANIFEST)
    assert main(["sync", "--config", str(config)]) == 0
    bellhop = (base / "bellhop.toml").read_text()
    stray = base / "prompt files" / "notes.md"
    stray.write_text("kept")
    (root / "gone/agent.toml").unlink()
    gone = base / "prompt files" / "gone.md"
    before = gone.read_text()
    now = 1_767_000_000.0
    assert gone_prompt_moves(load_settings(config), bellhop, load_agents(root), now) == (
        (gone, base / "prompt files" / GONE_DIR / gone_folder_name("gone", now) / "gone.md"),
    )
    assert gone.read_text() == before
    assert stray.read_text() == "kept"
    assert not (base / "prompt files" / GONE_DIR).exists()


def test_sync_leaves_the_prompt_when_the_moved_name_is_taken(config: Path) -> None:
    base = config.parent
    root = base / "agents"
    save(root / "gone/agent.toml", MANIFEST)
    assert main(["sync", "--config", str(config)]) == 0
    (root / "gone/agent.toml").unlink()
    settings = load_settings(config)
    rendering = render(settings, load_agents(root), lambda _agent: None, {}, 0.0)
    assert len(rendering.prompt_moves) == 1
    target = rendering.prompt_moves[0][1]
    target.parent.mkdir(mode=0o700, parents=True)
    target.write_text("taken")
    assert rendering.write() == ((), (base / "prompt files" / "gone.md",))
    assert (base / "prompt files" / "gone.md").is_file()
    assert target.read_text() == "taken"


def test_sync_goes_on_with_the_other_moves_when_one_fails(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = config.parent
    root = base / "agents"
    save(root / "g1/agent.toml", MANIFEST)
    save(root / "g2/agent.toml", MANIFEST)
    assert main(["sync", "--config", str(config)]) == 0
    (root / "g1/agent.toml").unlink()
    (root / "g2/agent.toml").unlink()
    rendering = render(load_settings(config), load_agents(root), lambda _agent: None, {}, 0.0)
    assert len(rendering.prompt_moves) == 2
    real_rename = os.rename

    def fail_g1(old: os.PathLike[str], new: os.PathLike[str]) -> None:
        if Path(new).name == "g1.md":
            raise OSError(13, "Permission denied")
        real_rename(old, new)

    monkeypatch.setattr(os, "rename", fail_g1)
    moved, stayed = rendering.write()
    prompts = base / "prompt files"
    assert stayed == (prompts / "g1.md",)
    assert moved == (prompts / "g2.md",)
    assert (prompts / "g1.md").is_file()
    assert not (prompts / "g2.md").exists()
    assert list((prompts / GONE_DIR).rglob("*.md")) == [rendering.prompt_moves[1][1]]


def test_sync_moves_the_version_saved_just_before_the_move(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = config.parent
    root = base / "agents"
    save(root / "gone/agent.toml", MANIFEST)
    assert main(["sync", "--config", str(config)]) == 0
    (root / "gone/agent.toml").unlink()
    real_rename = os.rename

    def save_first(old: os.PathLike[str], new: os.PathLike[str]) -> None:
        draft = base / "draft.md"
        draft.write_text("latest")
        draft.replace(old)
        real_rename(old, new)

    monkeypatch.setattr(os, "rename", save_first)
    assert main(["sync", "--config", str(config)]) == 0
    kept = list((base / "prompt files" / GONE_DIR).rglob("*.md"))
    assert [path.read_text() for path in kept] == ["latest"]


def test_sync_moves_a_prompt_behind_a_linked_folder(config: Path) -> None:
    base = config.parent
    root = base / "agents"
    real = base / "real prompts"
    real.mkdir()
    (base / "prompt files").symlink_to(real, target_is_directory=True)
    save(root / "gone/agent.toml", MANIFEST)
    assert main(["sync", "--config", str(config)]) == 0
    assert (real / "gone.md").is_file()
    (root / "gone/agent.toml").unlink()
    assert main(["sync", "--config", str(config)]) == 0
    assert [path.name for path in real.rglob("*.md")] == ["gone.md"]
    assert not (real / "gone.md").exists()


def test_sync_says_which_prompt_stayed(
    config: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = config.parent
    root = base / "agents"
    save(root / "gone/agent.toml", MANIFEST)
    assert main(["sync", "--config", str(config)]) == 0
    (root / "gone/agent.toml").unlink()

    def fail(old: os.PathLike[str], new: os.PathLike[str]) -> None:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(os, "rename", fail)
    assert main(["sync", "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert (
        f"Could not move the prompt file of a gone agent: {base / 'prompt files' / 'gone.md'}"
        in out
    )
    assert (base / "prompt files" / "gone.md").is_file()
    assert list((base / "prompt files" / GONE_DIR).iterdir()) == []


def test_sync_goes_on_when_gone_is_a_plain_file(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = config.parent
    root = base / "agents"
    save(root / "gone/agent.toml", MANIFEST)
    assert main(["sync", "--config", str(config)]) == 0
    (root / "gone/agent.toml").unlink()
    (base / "prompt files" / GONE_DIR).write_text("in the way")
    assert main(["sync", "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert (
        f"Could not move the prompt file of a gone agent: {base / 'prompt files' / 'gone.md'}"
        in out
    )
    assert (base / "prompt files" / "gone.md").is_file()
    assert (base / "prompt files" / GONE_DIR).read_text() == "in the way"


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
        ("a", MANIFEST + 'restart = "05:10"\nrestart_only_idle = "yes"', "restart_only_idle"),
        ("a", MANIFEST + "restart_only_idle = true", "needs restart"),
        ("a", MANIFEST + "restart_only_idle = false", "needs restart"),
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
    monkeypatch.setattr("slimemold.config.service_policy.service_home", lambda: account)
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
    monkeypatch.setattr("slimemold.config.service_policy.service_home", lambda: account)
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

    monkeypatch.setattr("slimemold.scheduler.clock_io.subprocess.run", no_call)
    monkeypatch.setattr("slimemold.config.service_policy.service_home", lambda: tmp_path)
    monkeypatch.setattr(
        "slimemold.config.service_policy.installed_policy",
        lambda: ClockPolicy(frozenset({"sample"})),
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


def test_collision_through_parent_alias_with_missing_directory(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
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
    assert "output collision" in capsys.readouterr().err
    assert list((base / "output").iterdir()) == []
    assert not (base / "bellhop.toml").exists()


def test_collision_through_dangling_parent_alias_is_refused(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = config.parent
    save(base / "agents/sample/agent.toml", MANIFEST)
    (base / "alias").symlink_to(base / "new", target_is_directory=True)
    config.write_text(
        config.read_text()
        .replace('prompt_dir = "prompt files"', 'prompt_dir = "new"')
        .replace('bellhop_config = "bellhop.toml"', 'bellhop_config = "alias/sample.md"')
    )
    assert main(["sync", "--config", str(config)]) == 1
    assert "cannot compare output destinations" in capsys.readouterr().err
    assert not (base / "new").exists()
    assert not (base / "bellhop.toml").exists()


def test_dangling_parent_symlink_is_refused_before_writes(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = config.parent
    save(base / "agents/sample/agent.toml", MANIFEST)
    (base / "alias").symlink_to(base / "missing", target_is_directory=True)
    config.write_text(
        config.read_text().replace(
            'bellhop_config = "bellhop.toml"', 'bellhop_config = "alias/bellhop.toml"'
        )
    )
    assert main(["sync", "--config", str(config)]) == 1
    assert "cannot compare output destinations" in capsys.readouterr().err
    assert not (base / "prompt files").exists()
    assert not (base / "missing").exists()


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


def test_case_alias_collision_is_refused(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = config.parent
    save(base / "agents/sample/agent.toml", MANIFEST)
    directory = base / "prompt files"
    directory.mkdir()
    config.write_text(
        config.read_text().replace(
            'bellhop_config = "bellhop.toml"', 'bellhop_config = "prompt files/SAMPLE.md"'
        )
    )
    assert main(["sync", "--config", str(config)]) == 1
    assert "output collision" in capsys.readouterr().err
    assert list(directory.iterdir()) == []
    assert not (base / "bellhop.toml").exists()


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


@pytest.mark.parametrize(
    ("first_rel", "second_rel"),
    [
        ("sample.md", "sample.md"),
        ("sample.md", "SAMPLE.md"),
        ("stra\u00dfe.md", "STRASSE.md"),
        ("missing/sample.md", "MISSING/sample.md"),
        ("caf\u00e9.md", "cafe\u0301.md"),
        ("caf\u00e9/a.md", "cafe\u0301/a.md"),
        ("CAF\u00c9.md", "cafe\u0301.md"),
        ("\u03b1\u0345\u0301.md", "\u03b1\u0301\u0345.md"),
        ("not-yet/sub/sample.md", "not-yet/sub/sample.md"),
    ],
)
def test_check_output_collisions_refuses_matching_paths(
    tmp_path: Path, first_rel: str, second_rel: str
) -> None:
    outputs = [("first", tmp_path / first_rel), ("second", tmp_path / second_rel)]
    with pytest.raises(ValueError, match=r"output collision: first .* and second "):
        check_output_collisions(outputs)
    assert list(tmp_path.iterdir()) == []


def test_check_output_collisions_follows_parent_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match=r"output collision: first .* and second "):
        check_output_collisions([("first", target / "a.md"), ("second", link / "a.md")])
    with pytest.raises(ValueError, match=r"output collision: first .* and second "):
        check_output_collisions([("first", target / "new/a.md"), ("second", link / "new/A.md")])
    assert list(target.iterdir()) == []


def test_check_output_collisions_allows_distinct_outputs(tmp_path: Path) -> None:
    check_output_collisions(
        [
            ("bellhop config", tmp_path / "bellhop.toml"),
            ("prompt alpha", tmp_path / "prompts/alpha.md"),
            ("prompt beta", tmp_path / "prompts/beta.md"),
            ("schedule", tmp_path / "missing/jobs.schedule"),
        ]
    )
    assert list(tmp_path.iterdir()) == []


def test_check_output_collisions_reports_symlink_loop(tmp_path: Path) -> None:
    first = tmp_path / "loop-a"
    second = tmp_path / "loop-b"
    first.symlink_to(second)
    second.symlink_to(first)
    with pytest.raises(ValueError, match="cannot compare output destinations") as exc:
        check_output_collisions([("first", first / "a.md"), ("second", tmp_path / "b.md")])
    assert str(first / "a.md") in str(exc.value)
    assert str(tmp_path / "b.md") in str(exc.value)


@pytest.mark.parametrize("rel", ["missing/../a.md", "missing/.."])
def test_check_output_collisions_refuses_unresolved_dotdot(tmp_path: Path, rel: str) -> None:
    with pytest.raises(ValueError, match="cannot compare output destinations"):
        check_output_collisions([("first", tmp_path / rel), ("second", tmp_path / "b.md")])
    assert list(tmp_path.iterdir()) == []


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


def test_sync_renders_only_idle_restart_row_and_keeps_others_unchanged(config: Path) -> None:
    base = config.parent
    config.write_text('schedule_file = "jobs.schedule"\n' + config.read_text())
    root = base / "agents"
    save(root / "plain/agent.toml", MANIFEST + 'restart = "05:00"\n')
    save(root / "explicit/agent.toml", MANIFEST + 'restart = "05:05"\nrestart_only_idle = false\n')
    save(
        root / "idle/agent.toml",
        MANIFEST + 'restart = "05:10"\nrestart_only_idle = true\nkeepalive = true\n',
    )
    save(
        root / "waking/agent.toml",
        MANIFEST + 'restart = "05:20"\nrestart_only_idle = true\nwake = "09:00"\n',
    )
    save(base / "bellhop.toml", "")
    assert main(["sync", "--config", str(config)]) == 0
    rows = [
        json.loads(line)
        for line in (base / "jobs.schedule").read_text().splitlines()
        if line and not line.startswith("#")
    ]
    assert rows == [
        {"agent": "explicit", "action": "restart", "cron": "5 5 * * *"},
        {"agent": "idle", "action": "restart", "cron": "10 5 * * *", "only_idle": True},
        {"agent": "idle", "action": "launch", "cron": "*/30 * * * *"},
        {"agent": "plain", "action": "restart", "cron": "0 5 * * *"},
        {"agent": "waking", "action": "restart", "cron": "20 5 * * *", "only_idle": True},
        {"agent": "waking", "action": "launch", "cron": "0 9 * * *"},
    ]


def executable(path: Path) -> Path:
    save(path, "#!/bin/sh\n")
    path.chmod(0o700)
    return path


def installed(runtime: Path) -> Path:
    save(runtime / "lib/python3.13/site-packages/slimemold/launch.py", "")
    save(runtime / "lib/python3.13/site-packages/slimemold/commands/launch.py", "")
    executable(runtime / "bin/python")
    return executable(runtime / "bin/slimemold")


def stable_program(base: Path) -> Path:
    link = base / "stable/slimemold"
    link.parent.mkdir()
    link.symlink_to(installed(base.resolve() / "versions/1"))
    return link


def launcher_file(config: Path) -> None:
    path = config.parent / "launch.toml"
    save(path, f'[pi]\nhome = "{config.parent}"\n')
    path.chmod(0o600)


def without_wrappers(config: Path, extra: str = "") -> None:
    launcher_file(config)
    text = config.read_text().replace('wrapper_dir = "wrap"\n', 'launcher_file = "launch.toml"\n')
    save(config, extra + text)


def rendered(config: Path) -> dict[str, dict[str, object]]:
    save(config.parent / "agents/author/agent.toml", MANIFEST.replace('"pi"', '"codex"'))
    save(config.parent / "agents/reviewer/agent.toml", MANIFEST)
    assert main(["sync", "--config", str(config)]) == 0
    agents: dict[str, dict[str, object]] = tomllib.loads(
        (config.parent / "bellhop.toml").read_text()
    )["agents"]
    return agents


def built_in(config: Path, program: Path, harness: str, agent: str) -> list[str]:
    return [
        *(str(program), "launch", "--config", str(config.parent / "launch.toml"), harness),
        *("provider/model", "high", str(config.parent / f"prompt files/{agent}.md")),
    ]


def test_sync_without_wrappers_starts_agents_through_the_linked_program(config: Path) -> None:
    program = stable_program(config.parent)
    without_wrappers(config, 'program = "stable/slimemold"\n')

    agents = rendered(config)

    assert agents["reviewer"]["command"] == built_in(config, program, "pi", "reviewer")
    codex = built_in(config, program, "codex", "author")
    assert agents["author"]["command"] == codex
    assert agents["author"]["server_command"] == [*codex, "app-server"]


def test_the_program_defaults_to_the_command_that_was_called(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = stable_program(config.parent)
    monkeypatch.setenv("PATH", str(executable(config.parent / "other/slimemold").parent))
    monkeypatch.setattr("sys.argv", [str(program)])
    without_wrappers(config)

    assert rendered(config)["reviewer"]["command"] == built_in(config, program, "pi", "reviewer")


def test_an_automatic_render_keeps_the_program_of_the_last_sync(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = stable_program(config.parent)
    monkeypatch.setattr("sys.argv", [str(program)])
    without_wrappers(config)
    before = rendered(config)

    monkeypatch.setattr("sys.argv", [str(program.resolve())])
    until = int(time.time()) + 3600
    provider_out.take_out(provider_out.Source(config, time.time), "elsewhere", until, "clock")

    after = tomllib.loads((config.parent / "bellhop.toml").read_text())["agents"]
    assert after == before
    assert str(program.resolve()) not in (config.parent / "provider-out.sides.json").read_text()


def test_an_automatic_render_without_a_recorded_program_asks_for_a_sync(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.argv", [str(stable_program(config.parent))])
    without_wrappers(config)
    before = rendered(config)
    (config.parent / provider_out.PROGRAM).unlink()

    until = int(time.time()) + 3600
    with pytest.raises(provider_out.Moved, match="run `slimemold sync` first"):
        provider_out.take_out(provider_out.Source(config, time.time), "elsewhere", until, "clock")
    assert tomllib.loads((config.parent / "bellhop.toml").read_text())["agents"] == before


def test_the_program_is_found_on_the_path(config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    program = stable_program(config.parent)
    monkeypatch.setenv("PATH", str(program.parent))
    monkeypatch.setattr("sys.argv", ["/example/__main__.py"])
    without_wrappers(config)

    assert rendered(config)["reviewer"]["command"] == built_in(config, program, "pi", "reviewer")


def test_the_program_falls_back_to_the_running_runtime(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = installed(config.parent.resolve() / "runtime")
    monkeypatch.setenv("PATH", str(config.parent))
    monkeypatch.setattr("sys.argv", ["/example/__main__.py"])
    monkeypatch.setattr("sys.prefix", str(program.parents[1]))
    without_wrappers(config)

    assert rendered(config)["reviewer"]["command"] == built_in(config, program, "pi", "reviewer")


@pytest.mark.parametrize(
    ("extra", "said"),
    [
        pytest.param("", "cannot locate an installed slimemold", id="not-found"),
        pytest.param(
            'program = "missing"\n', "program: expected an executable file", id="wrong-setting"
        ),
    ],
)
def test_sync_writes_nothing_without_a_usable_program(
    config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: str,
    said: str,
) -> None:
    monkeypatch.setenv("PATH", str(config.parent))
    monkeypatch.setattr("sys.argv", ["/example/__main__.py"])
    monkeypatch.setattr("sys.prefix", str(config.parent))
    without_wrappers(config, extra)
    save(config.parent / "agents/reviewer/agent.toml", MANIFEST)

    assert main(["sync", "--config", str(config)]) == 1
    assert said in capsys.readouterr().err
    assert not (config.parent / "bellhop.toml").exists()


def checkout_program(base: Path) -> Path:
    runtime = base.resolve() / "checkout/.venv"
    save(runtime / "lib/python3.13/site-packages/_editable.pth", str(base / "checkout/src"))
    executable(runtime / "bin/python")
    return executable(runtime / "bin/slimemold")


@pytest.mark.parametrize("source", ["called", "on-path", "running"])
def test_a_program_that_is_not_installed_is_passed_over(
    config: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    checkout = checkout_program(config.parent)
    program = stable_program(config.parent)
    called, on_path, prefix = {
        "called": (checkout, program.parent, config.parent),
        "on-path": (program, checkout.parent, config.parent),
        "running": (checkout, checkout.parent, program.resolve().parents[1]),
    }[source]
    monkeypatch.setattr("sys.argv", [str(called)])
    monkeypatch.setenv("PATH", str(on_path))
    monkeypatch.setattr("sys.prefix", str(prefix))
    expected = program.resolve() if source == "running" else program
    without_wrappers(config)

    assert rendered(config)["reviewer"]["command"] == built_in(config, expected, "pi", "reviewer")


@pytest.mark.parametrize("source", ["setting", "called", "on-path", "running"])
def test_sync_refuses_an_editable_install_and_writes_nothing(
    config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
) -> None:
    checkout = checkout_program(config.parent)
    nowhere = str(config.parent)
    called = str(checkout) if source == "called" else "/example/__main__.py"
    monkeypatch.setattr("sys.argv", [called])
    monkeypatch.setenv("PATH", str(checkout.parent) if source == "on-path" else nowhere)
    monkeypatch.setattr("sys.prefix", str(checkout.parents[1]) if source == "running" else nowhere)
    without_wrappers(config, f'program = "{checkout}"\n' if source == "setting" else "")
    save(config.parent / "agents/reviewer/agent.toml", MANIFEST)

    assert main(["sync", "--config", str(config)]) == 1
    said = {"setting": "is not the slimemold of an installed Slime Mold"}
    assert said.get(source, "cannot locate an installed slimemold") in capsys.readouterr().err
    assert not (config.parent / "bellhop.toml").exists()


@pytest.mark.parametrize(
    "broken",
    [
        "no-python",
        "no-launch-command",
        "launcher-links-outside",
        "program-outside-bin",
        "other-program",
    ],
)
def test_an_incomplete_runtime_is_not_installed(tmp_path: Path, broken: str) -> None:
    program = installed(tmp_path.resolve() / "runtime")
    package = tmp_path / "runtime/lib/python3.13/site-packages/slimemold"
    match broken:
        case "no-python":
            (program.parent / "python").unlink()
        case "no-launch-command":
            (package / "commands/launch.py").unlink()
        case "launcher-links-outside":
            (package / "launch.py").unlink()
            save(tmp_path / "source.py", "")
            (package / "launch.py").symlink_to(tmp_path / "source.py")
        case "program-outside-bin":
            program = executable(tmp_path / "runtime/slimemold")
        case _:
            program = program.parent / "python"

    assert not installed_program(program)


@pytest.mark.parametrize("source", ["setting", "recorded"])
def test_an_automatic_render_does_not_check_the_program_again(
    config: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    program = stable_program(config.parent)
    monkeypatch.setattr("sys.argv", [str(program)])
    without_wrappers(config, 'program = "stable/slimemold"\n' if source == "setting" else "")
    before = rendered(config)
    package = program.resolve().parents[1] / "lib/python3.13/site-packages/slimemold"
    (package / "launch.py").unlink()

    until = int(time.time()) + 3600
    provider_out.take_out(provider_out.Source(config, time.time), "elsewhere", until, "clock")

    assert tomllib.loads((config.parent / "bellhop.toml").read_text())["agents"] == before


def test_wrappers_stay_in_use_beside_a_launcher_file(config: Path) -> None:
    launcher_file(config)
    save(config, 'launcher_file = "launch.toml"\n' + config.read_text())
    assert rendered(config)["reviewer"]["command"] == [
        str(config.parent / "wrap/fleet-pi"),
        *("provider/model", "high", str(config.parent / "prompt files/reviewer.md")),
    ]


def test_a_config_needs_a_launcher_file_or_wrappers(config: Path) -> None:
    save(config, config.read_text().replace('wrapper_dir = "wrap"\n', ""))
    with pytest.raises(ValueError, match="expected launcher_file or wrapper_dir"):
        load_settings(config)


@pytest.mark.parametrize(
    "prefix",
    [
        pytest.param(["/w/fleet-pi"], id="wrapper"),
        pytest.param(["/b/slimemold", "launch", "--config", "/l.toml", "pi"], id="built-in"),
    ],
)
def test_operands_are_read_from_a_launch_command(prefix: list[str]) -> None:
    assert launch_operands([*prefix, "m", "high", "/p.md"]) == ("m", "high", "/p.md")


def _program_with_start(base: Path, *, include_start: bool = True) -> Path:
    program = stable_program(base)
    if include_start:
        commands = program.resolve().parents[1] / "lib/python3.13/site-packages/slimemold/commands"
        save(commands / "start.py", "")
    return program


@pytest.fixture
def managed_config(tmp_path: Path) -> Path:
    path = tmp_path / "config/slimemold/config.toml"
    save(
        path,
        """agents_dir = "agents"
prompt_dir = "prompt files"
wrapper_dir = "wrap"
bellhop_config = "../bellhop/config.toml"
default_cwd = "work"
[homes]
claude = "harness/claude"
codex = "harness/codex"
pi = "harness/pi"
""",
    )
    return path


def test_parse_agent_managed_start_validation() -> None:
    assert parse_agent("a", MANIFEST, []).managed_start is False
    assert parse_agent("a", MANIFEST + "managed_start = true\n", []).managed_start is True
    assert parse_agent("a", MANIFEST + "managed_start = false\n", []).managed_start is False
    with pytest.raises(ValueError, match="managed_start: expected a boolean"):
        parse_agent("a", MANIFEST + 'managed_start = "yes"\n', [])


def test_sync_unconfigured_writes_identical_output_and_never_probes_bellhop(
    config: Path,
) -> None:
    base = config.parent
    save(base / "agents/demo/agent.toml", MANIFEST)
    without_wrappers(config, 'program = "stable/slimemold"\n')
    _program_with_start(base, include_start=False)
    probed: list[str] = []
    settled: list[str] = []

    def fail_probe() -> tuple[str, str]:
        probed.append("probe")
        return "unsupported", "no"

    def fail_settle(name: str, _cfg: Path, _stack: object) -> str | None:
        settled.append(name)
        return "should not run"

    provider_out.sync_available(
        config,
        time.time,
        check_wake_ability=fail_probe,
        settle_managed=fail_settle,
    )
    rendered_text = (base / "bellhop.toml").read_text(encoding="utf-8")
    settings = load_settings(config)
    agents = load_agents(settings.agents_dir)
    expected = render(settings, agents, lambda a: a.own, {}, time.time())
    assert expected.bellhop is None
    assert "wake_command" not in rendered_text
    assert probed == [] and settled == []
    assert main(["sync", "--config", str(config)]) == 0
    assert (base / "bellhop.toml").read_text(encoding="utf-8") == rendered_text


def test_sync_refuses_managed_start_with_wrapper_dir(config: Path) -> None:
    base = config.parent
    save(base / "agents/demo/agent.toml", MANIFEST + "managed_start = true\n")
    bellhop = base / "bellhop.toml"
    save(bellhop, "# unchanged\n")
    with pytest.raises(ValueError, match="requires launcher_file"):
        provider_out.sync_available(
            config,
            time.time,
            check_wake_ability=lambda: pytest.fail("must not probe"),
        )
    assert bellhop.read_text(encoding="utf-8") == "# unchanged\n"


def test_sync_refuses_managed_start_with_mismatched_bellhop_config(config: Path) -> None:
    base = config.parent
    save(base / "agents/demo/agent.toml", MANIFEST + "managed_start = true\n")
    without_wrappers(config, 'program = "stable/slimemold"\n')
    _program_with_start(base)
    bellhop = base / "bellhop.toml"
    save(bellhop, "# unchanged\n")
    with pytest.raises(ValueError, match="bellhop_config does not match"):
        provider_out.sync_available(
            config,
            time.time,
            check_wake_ability=lambda: pytest.fail("must not probe before bellhop_config check"),
        )
    assert bellhop.read_text(encoding="utf-8") == "# unchanged\n"


@pytest.mark.parametrize("ability", ["unsupported", "unknown"])
def test_sync_refuses_switching_on_when_bellhop_lacks_ability(
    managed_config: Path, ability: str
) -> None:
    base = managed_config.parent
    save(base / "agents/demo/agent.toml", MANIFEST + "managed_start = true\n")
    without_wrappers(managed_config, 'program = "stable/slimemold"\n')
    _program_with_start(base)
    bellhop = base.parent / "bellhop/config.toml"
    save(bellhop, "# unchanged\n")

    match = "version string alone does not identify it" if ability == "unsupported" else "unknown"
    with pytest.raises(ValueError, match=match):
        provider_out.sync_available(
            managed_config,
            time.time,
            check_wake_ability=lambda: (ability, "detail"),
        )
    assert bellhop.read_text(encoding="utf-8") == "# unchanged\n"


def test_sync_refuses_switching_on_when_program_lacks_start_command(managed_config: Path) -> None:
    base = managed_config.parent
    save(base / "agents/demo/agent.toml", MANIFEST + "managed_start = true\n")
    without_wrappers(managed_config, 'program = "stable/slimemold"\n')
    _program_with_start(base, include_start=False)
    bellhop = base.parent / "bellhop/config.toml"
    save(bellhop, "# unchanged\n")

    with pytest.raises(ValueError, match="start"):
        provider_out.sync_available(
            managed_config,
            time.time,
            check_wake_ability=lambda: pytest.fail("must not probe before checking program"),
        )
    assert bellhop.read_text(encoding="utf-8") == "# unchanged\n"


def test_sync_managed_start_keeps_codex_commands_stable_link_and_omits_unavailable(
    managed_config: Path,
) -> None:
    base = managed_config.parent
    bellhop = base.parent / "bellhop/config.toml"
    save(
        base / "agents/coder/agent.toml",
        'harness = "codex"\nmodel = "gpt-5"\neffort = "high"\nmanaged_start = true\n',
    )
    without_wrappers(managed_config, 'program = "stable/slimemold"\n')
    program = _program_with_start(base)
    probes: list[str] = []

    def probe() -> tuple[str, str]:
        probes.append("probe")
        return "supported", "ok"

    provider_out.sync_available(
        managed_config,
        time.time,
        check_wake_ability=probe,
        settle_managed=lambda _name, _cfg, _stack: pytest.fail("switching on must not settle"),
    )
    assert probes == ["probe"]
    entry = tomllib.loads(bellhop.read_text(encoding="utf-8"))["agents"]["coder"]
    assert entry["wake_command"] == [
        str(program),
        "start",
        "--config",
        str(managed_config.absolute()),
        "--wake",
        "coder",
    ]
    assert "versions/1" not in entry["wake_command"][0]
    assert "command" in entry and "server_command" in entry and "unavailable" not in entry
    engines = json.loads((base / "provider-out.engines.json").read_text(encoding="utf-8"))
    assert engines["coder"][-1][1] == "openai"

    # Re-sync while already managed does not probe Bellhop again.
    provider_out.sync_available(managed_config, time.time, check_wake_ability=probe)
    assert probes == ["probe"]

    # Provider outage omits command/server_command AND omits unavailable while keeping wake_command.
    until = int(time.time()) + 3600
    provider_out.take_out(provider_out.Source(managed_config, time.time), "openai", until, "clock")
    held_entry = tomllib.loads(bellhop.read_text(encoding="utf-8"))["agents"]["coder"]
    assert held_entry["wake_command"] == entry["wake_command"]
    assert "command" not in held_entry and "server_command" not in held_entry
    assert "unavailable" not in held_entry

    # provider_return.put_back restores command/server_command, keeps wake_command, no unavailable.
    expired = int(time.time()) - 10
    provider_record.save(
        base,
        provider_record.Record(
            {"openai": provider_record.Outage(expired, expired - 60, "clock")},
            {},
            {"coder": ["openai"]},
        ),
    )
    provider_return.put_back(base, bellhop, time.time, lambda _n: {})
    back_entry = tomllib.loads(bellhop.read_text(encoding="utf-8"))["agents"]["coder"]
    assert back_entry["wake_command"] == entry["wake_command"]
    assert "command" in back_entry and "server_command" in back_entry
    assert "unavailable" not in back_entry

    # Switching off refuses when unsettled and succeeds without probing Bellhop once settled.
    save(
        base / "agents/coder/agent.toml",
        'harness = "codex"\nmodel = "gpt-5"\neffort = "high"\nmanaged_start = false\n',
    )
    before_off = bellhop.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="still running"):
        provider_out.sync_available(
            managed_config,
            time.time,
            check_wake_ability=probe,
            settle_managed=lambda name, _cfg, _stack: f"a start of {name} is still running",
        )
    assert bellhop.read_text(encoding="utf-8") == before_off
    assert probes == ["probe"]

    provider_out.sync_available(
        managed_config,
        time.time,
        check_wake_ability=probe,
        settle_managed=lambda _name, _cfg, _stack: None,
    )
    assert probes == ["probe"]
    assert (
        "wake_command" not in tomllib.loads(bellhop.read_text(encoding="utf-8"))["agents"]["coder"]
    )


def test_sync_holds_lock_across_write_and_is_atomic_across_agents(
    managed_config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = managed_config.parent
    bellhop = base.parent / "bellhop/config.toml"
    save(base / "agents/alpha/agent.toml", MANIFEST + "managed_start = true\n")
    save(base / "agents/beta/agent.toml", MANIFEST + "managed_start = true\n")
    without_wrappers(managed_config, 'program = "stable/slimemold"\n')
    _program_with_start(base)
    provider_out.sync_available(
        managed_config, time.time, check_wake_ability=lambda: ("supported", "ok")
    )

    # Switching off refuses whole sync if second agent is blocked; first stays unchanged.
    save(base / "agents/alpha/agent.toml", MANIFEST + "managed_start = false\n")
    save(base / "agents/beta/agent.toml", MANIFEST + "managed_start = false\n")
    before = bellhop.read_text(encoding="utf-8")
    monkeypatch.setattr(
        "slimemold.commands.start.switch_off_blocker",
        lambda name, _cfg, _stack=None: (
            f"a start of {name} is still running" if name == "beta" else None
        ),
    )
    assert main(["sync", "--config", str(managed_config)]) == 1
    assert "beta" in capsys.readouterr().err
    assert bellhop.read_text(encoding="utf-8") == before

    # Lock entered on switch-off stays held while bellhop.toml is replaced.
    events: list[str] = []

    @contextmanager
    def tracked_lock(name: str) -> Iterator[None]:
        events.append(f"lock:{name}")
        try:
            yield
        finally:
            events.append(f"unlock:{name}")

    def tracked_sync_replace(path: Path, text: str, *, durable: bool = False) -> None:
        if path.resolve() == bellhop.resolve():
            events.append("write:bellhop")
        real_replace_file(path, text, durable=durable)

    monkeypatch.setattr(sync_mod, "replace_file", tracked_sync_replace)

    def acquire(name: str, _cfg: Path, stack: ExitStack) -> str | None:
        stack.enter_context(tracked_lock(name))
        return None

    provider_out.sync_available(managed_config, time.time, settle_managed=acquire)
    assert events.index("lock:alpha") < events.index("lock:beta")
    assert events.index("lock:alpha") < events.index("write:bellhop") < events.index("unlock:alpha")
    assert events.index("lock:beta") < events.index("write:bellhop") < events.index("unlock:beta")


def test_sync_handles_missing_and_crlf_bellhop_and_wrapper_added_later(
    managed_config: Path,
) -> None:
    base = managed_config.parent
    save(base / "agents/demo/agent.toml", MANIFEST + "managed_start = true\n")
    without_wrappers(managed_config, 'program = "stable/slimemold"\n')
    _program_with_start(base)
    bellhop = base.parent / "bellhop/config.toml"
    assert not bellhop.exists()
    provider_out.sync_available(
        managed_config, time.time, check_wake_ability=lambda: ("supported", "ok")
    )
    # CRLF + comment outside managed block still works and does not re-probe.
    bellhop.write_bytes(b"# comment\r\n" + bellhop.read_text().replace("\n", "\r\n").encode())
    provider_out.sync_available(
        managed_config,
        time.time,
        check_wake_ability=lambda: pytest.fail("already on must not probe"),
    )
    # Adding wrapper_dir while already on refuses cleanly.
    save(managed_config, 'wrapper_dir = "wrap"\n' + managed_config.read_text())
    with pytest.raises(ValueError, match="requires launcher_file"):
        provider_out.sync_available(managed_config, time.time)


def test_gone_prompt_moves_handles_removed_wake_command_entry(config: Path) -> None:
    base = config.parent
    without_wrappers(config, 'program = "stable/slimemold"\n')
    program = _program_with_start(base)
    save(
        base / "bellhop.toml",
        f"{BEGIN}\n"
        "[agents.demo]\n"
        'harness = "pi"\n'
        f'cwd = "{base / "work"}"\n'
        f'wake_command = ["{program}", "start", "--config", "{config}", "--wake", "demo"]\n'
        f'env = {{ PI_CODING_AGENT_DIR = "{base / "harness/pi"}" }}\n'
        f"{END}\n",
    )
    prompt = base / "prompt files/demo.md"
    save(prompt, "generated\n")
    moves = gone_prompt_moves(
        load_settings(config), (base / "bellhop.toml").read_text(), [], time.time()
    )
    assert len(moves) == 1 and moves[0][0] == prompt


def test_sync_removed_agent_with_wake_command_moves_prompt_without_probing_or_settling(
    config: Path,
) -> None:
    base = config.parent
    save(base / "agents/kept/agent.toml", MANIFEST)
    without_wrappers(config, 'program = "stable/slimemold"\n')
    program = _program_with_start(base)
    save(
        base / "bellhop.toml",
        f"{BEGIN}\n"
        "[agents.old]\n"
        'harness = "pi"\n'
        f'cwd = "{base / "work"}"\n'
        f'wake_command = ["{program}", "start", "--config", "{config}", "--wake", "old"]\n'
        f'env = {{ PI_CODING_AGENT_DIR = "{base / "harness/pi"}" }}\n'
        f"{END}\n",
    )
    prompt = base / "prompt files/old.md"
    save(prompt, "generated\n")

    synced = provider_out.sync_available(
        config,
        time.time,
        check_wake_ability=lambda: pytest.fail("removed agent must not probe"),
        settle_managed=lambda _name, _cfg, _stack: pytest.fail("removed agent must not settle"),
    )
    assert "old" not in tomllib.loads((base / "bellhop.toml").read_text())["agents"]
    assert not prompt.exists()
    assert synced.moved_prompts == (prompt,)
    moved = list((base / "prompt files" / GONE_DIR).glob("old-*/old.md"))
    assert len(moved) == 1


def test_downgraded_program_refuses_sync_and_take_out_with_rollback_hint(
    managed_config: Path,
) -> None:
    base = managed_config.parent
    bellhop = base.parent / "bellhop/config.toml"
    save(
        base / "agents/coder/agent.toml",
        'harness = "codex"\nmodel = "gpt-5"\neffort = "high"\nmanaged_start = true\n',
    )
    without_wrappers(managed_config, 'program = "stable/slimemold"\n')
    program = _program_with_start(base)
    provider_out.sync_available(
        managed_config, time.time, check_wake_ability=lambda: ("supported", "ok")
    )
    before_bellhop = bellhop.read_text(encoding="utf-8")
    record_file = base / "provider-out.json"
    before_record = record_file.read_text(encoding="utf-8") if record_file.exists() else None

    start_py = (
        program.resolve().parents[1] / "lib/python3.13/site-packages/slimemold/commands/start.py"
    )
    start_py.unlink()

    hint = "set managed_start = false and sync with the newer build first"
    with pytest.raises(ValueError, match=hint):
        provider_out.sync_available(managed_config, time.time)
    assert bellhop.read_text(encoding="utf-8") == before_bellhop

    with pytest.raises(ValueError, match=hint):
        provider_out.take_out(
            provider_out.Source(managed_config, time.time),
            "openai",
            int(time.time()) + 3600,
            "clock",
        )
    assert bellhop.read_text(encoding="utf-8") == before_bellhop
    after_record = record_file.read_text(encoding="utf-8") if record_file.exists() else None
    assert after_record == before_record
