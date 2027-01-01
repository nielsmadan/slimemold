import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold.cli import main
from slimemold.commands import common as _cmd_common
from slimemold.commands import watches as watches_cmd
from slimemold.config import service_policy
from slimemold.watches import caller
from slimemold.watches import config as watch_config
from slimemold.watches import store as watch_store


def _write_lead_poll_config(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        'dev = "dev"\n'
        'review = "rev"\n'
        'maintainer = "keeper"\n'
        'alerts_room = "alerts"\n'
        "[reviewers]\n"
        'lead = ["alpha"]\n'
        '[repo."o/project"]\n'
        'lead = "lead"\n'
    )
    return path


def test_pr_claim_refuses_config_for_lead_repo(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _write_lead_poll_config(tmp_path / "poll.toml")
    code = main(["pr", "claim", "https://github.com/o/project/pull/3", "--config", str(cfg)])
    assert code == 2
    err = capsys.readouterr().err
    assert "--config" in err
    assert "o/project" in err


def test_pr_claim_refuses_state_dir_for_lead_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    _write_lead_poll_config(tmp_path / "config" / "slimemold" / "poll.toml")
    code = main(
        [
            "pr",
            "claim",
            "https://github.com/o/project/pull/3",
            "--state-dir",
            str(tmp_path / "state"),
        ]
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "--state-dir" in err
    assert "o/project" in err


def test_self_status_refuses_keep(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["self", "--prefix", str(tmp_path / "opt"), "status", "--", "--keep=1.0.0"])
    assert code == 2
    assert "--keep" in capsys.readouterr().err


def test_pace_pin_refuses_parent_json(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["pace", "--json", "pin", "sub", "slow", "--until", "2099-01-01 00:00"])
    assert exc.value.code == 2
    assert "--json" in capsys.readouterr().err


def test_pace_unpin_refuses_parent_json(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["pace", "--json", "unpin", "sub"])
    assert exc.value.code == 2
    assert "--json" in capsys.readouterr().err


def test_standards_check_refuses_parent_json(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["standards", "--json", "check"])
    assert exc.value.code == 2
    assert "--json" in capsys.readouterr().err


def test_standards_record_refuses_parent_json(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "standards",
                "--json",
                "record",
                "--project",
                "demo",
                "--standard",
                "s1",
                "--status",
                "follows",
            ]
        )
    assert exc.value.code == 2
    assert "--json" in capsys.readouterr().err


def test_restart_force_requires_apply(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["restart", "alpha", "--force"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--force" in err
    assert "--apply" in err


def test_restart_force_unseen_requires_apply(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["restart", "alpha", "--force-unseen"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--force-unseen" in err
    assert "--apply" in err


def test_provider_out_no_session_requires_force(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["provider", "out", "openai", "--until", "2099-01-01 00:00", "--no-session"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--no-session" in err
    assert "--force" in err


def test_provider_back_no_session_requires_force(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["provider", "back", "openai", "--no-session"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--no-session" in err
    assert "--force" in err


class _UnreadStdin:
    def read(self, *_args: object, **_kwargs: object) -> str:
        raise AssertionError("stdin must not be read")


@pytest.mark.parametrize(
    ("subcommand", "extra"),
    [
        pytest.param("snooze", ["P-1", "--until", "2099-01-01T00:00:00Z"], id="snooze"),
        pytest.param("unsnooze", ["P-1"], id="unsnooze"),
        pytest.param("answer", ["P-1", "--confirm"], id="answer"),
        pytest.param("refresh", [], id="refresh"),
        pytest.param("collect", [], id="collect"),
        pytest.param("serve", ["--", "true"], id="serve"),
    ],
)
def test_waiting_as_clock_with_config_exits_one(
    subcommand: str,
    extra: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("sys.stdin", _UnreadStdin())
    code = main(
        ["waiting", subcommand, "--as-clock", "--config", str(tmp_path / "poll.toml"), *extra]
    )
    assert code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert (
        captured.err.strip()
        == "slimemold waiting: --as-clock uses installed policy and fixed config/state locations"
    )


def _seed_watch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    home = tmp_path / "home"
    cfg = home / ".config/slimemold/config.toml"
    state = home / ".local/state/slimemold/clock"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    state.chmod(0o700)
    monkeypatch.setattr(watches_cmd, "_fixed_paths", lambda: (home, cfg, state))
    monkeypatch.setattr(
        watches_cmd,
        "_load_enabled_config",
        lambda _p: watch_config.Settings(enabled=True),
    )
    monkeypatch.setattr(
        caller,
        "verify_caller",
        lambda *_a, **_kw: caller.VerifiedCaller(
            agent="alpha",
            harness="claude",
            session="s1",
            pid=1234,
            start=datetime(2027, 1, 1, tzinfo=UTC),
        ),
    )
    with watch_store.write_transaction(state) as db:
        created = watch_store.create_watch(
            db,
            owner="alpha",
            kind="pr-merged",
            target={"repo": "o/r", "pr": 1},
            interval_seconds=60,
            created_at=1_700_000_000,
            expires_at=1_700_003_600,
            max_per_owner=10,
            max_active=50,
            max_history=100,
        )
    return created.watch_id


def test_watch_list_json_includes_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    watch_id = _seed_watch(tmp_path, monkeypatch)
    assert main(["watch", "list", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "ok"
    assert [w["watch_id"] for w in doc["watches"]] == [watch_id]


def test_watch_show_json_includes_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    watch_id = _seed_watch(tmp_path, monkeypatch)
    assert main(["watch", "show", watch_id, "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "ok"
    assert doc["watch"]["watch_id"] == watch_id


def _patch_paused_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _cmd_common.ClockPaths(
        home=tmp_path,
        config_home=tmp_path / "cfg",
        state_dir=tmp_path / "state",
        env={},
    )
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_cmd_common, "clock_paths", lambda _args: paths)
    monkeypatch.setattr(_cmd_common, "service_paths", lambda _paths: paths)
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("paused", "maintenance"),
    )


def test_cleanup_run_as_clock_paused_plain_without_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_paused_clock(tmp_path, monkeypatch)
    assert main(["cleanup", "run", "--as-clock"]) == 0
    out = capsys.readouterr().out.strip()
    assert out == "slimemold cleanup run: paused (maintenance)"


def test_cleanup_run_as_clock_paused_json_with_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_paused_clock(tmp_path, monkeypatch)
    assert main(["cleanup", "run", "--as-clock", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["event"] == "cleanup-run"
    assert doc["status"] == "paused"
    assert doc["reason"] == "maintenance"
