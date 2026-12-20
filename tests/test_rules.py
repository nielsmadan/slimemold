import errno
import hashlib
import json
import os
import stat
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest

from slimemold import rules, service_policy
from slimemold.cli import main

ALERT = "alerts.toml"
FIRST = b'room = "first"\r\n'
SECOND = b'room = "second"\n'
SUCCESS = "Synced 1 agents: example\n"


@dataclass(frozen=True)
class Checkout:
    repo: Path
    config: Path

    def git(self, *args: str) -> str:
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-C",
                str(self.repo),
                *args,
            ],
            env={
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            },
            text=True,
            timeout=10,
        ).strip()

    def commit(self) -> str:
        self.git("add", "-A")
        self.git("commit", "--allow-empty", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def sync(self, *args: str) -> int:
        return main(["sync", "--config", str(self.config), *args])

    def source(self, name: str, data: bytes) -> None:
        directory = self.repo / "rules"
        directory.mkdir(exist_ok=True)
        (directory / name).write_bytes(data)

    def pin(self, commit: str, *args: str) -> int:
        return self.sync("--rules-commit", commit, *args)

    @property
    def alert(self) -> Path:
        return self.config.with_name(ALERT)

    @property
    def current(self) -> Path:
        return self.config.parent / rules.STORE / "current"

    def outputs(self) -> dict[str, bytes]:
        return {
            name: (self.config.parent / name).read_bytes()
            for name in ("launch.toml", "schedule", "prompts/example.md")
        }


@pytest.fixture
def checkout(tmp_path: Path) -> Checkout:
    repo = tmp_path / "repo"
    agent = repo / "definitions" / "example"
    agent.mkdir(parents=True)
    (agent / "agent.toml").write_text(
        'harness="codex"\nmodel="model"\neffort="high"\nkeepalive=true\n'
    )
    config = tmp_path / "clock/config.toml"
    config.parent.mkdir()
    config.write_text(
        'agents_dir="../repo/definitions"\nprompt_dir="prompts"\nwrapper_dir="bin"\n'
        'bellhop_config="launch.toml"\ndefault_cwd="."\nschedule_file="schedule"\n'
        'clock_recipients=["example"]\n[homes]\ncodex="home"\n'
    )
    checkout = Checkout(repo, config)
    checkout.git("init", "-q")
    return checkout


def test_optional_rules_preserve_legacy_sync(
    checkout: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = checkout.commit()
    assert checkout.sync() == 0
    assert capsys.readouterr().out == SUCCESS
    files = checkout.outputs()
    for _ in range(2):
        assert checkout.pin(commit) == 0
        assert capsys.readouterr().out == ""
        assert checkout.outputs() == files
        (checkout.repo / "rules").mkdir(exist_ok=True)
    assert checkout.sync() == 0
    assert capsys.readouterr().out == SUCCESS
    checkout.source(ALERT, FIRST)
    assert checkout.sync() == 0
    assert (
        capsys.readouterr().out
        == "Rules skipped: supply --rules-commit to install rules\n" + SUCCESS
    )
    assert checkout.outputs() == files
    assert not checkout.alert.exists()


def test_refuse_unknown_short_and_ambiguous_names(
    checkout: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.source(ALERT, FIRST)
    first = checkout.commit()
    checkout.git("tag", "ambiguous", first)
    checkout.git("branch", "ambiguous", checkout.commit())
    for name in (
        "1" * len(first),
        first[:10],
        "ambiguous",
        checkout.git("rev-parse", "HEAD^{tree}"),
    ):
        assert checkout.pin(name) == 1
        assert "commit" in capsys.readouterr().err
        assert list(checkout.config.parent.iterdir()) == [checkout.config]


@pytest.mark.parametrize("kind", ["file", "directory", "symlink", "rules symlink"])
def test_unaccepted_tree_entry_refuses_before_writing(
    checkout: Checkout, kind: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert checkout.sync() == 0
    checkout.source(ALERT, FIRST)
    old = checkout.commit()
    assert checkout.pin(old) == 0
    baseline = checkout.outputs()
    original = checkout.current.readlink()
    checkout.source(ALERT, SECOND)
    path = checkout.repo / "rules" / "unexpected"
    match kind:
        case "file":
            path.write_bytes(b"other")
        case "directory":
            path.mkdir()
            (path / "nested").touch()
        case "symlink":
            path = path.with_name(ALERT)
            path.unlink()
            path.symlink_to("../definitions")
        case "rules symlink":
            path = checkout.repo / "rules"
            path.rename(checkout.repo / "other")
            path.symlink_to("other")
    assert checkout.pin(checkout.commit()) == 1
    assert path.name in capsys.readouterr().err
    assert checkout.alert.read_bytes() == FIRST
    assert checkout.current.readlink() == original
    assert checkout.outputs() == baseline


def test_adoption_updates_drift_and_retention(
    checkout: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    assert checkout.sync() == 0
    baseline = checkout.outputs()
    checkout.source(ALERT, FIRST)
    first = checkout.commit()
    checkout.source(ALERT, SECOND)
    checkout.alert.write_bytes(SECOND)
    assert checkout.pin(first) == 1
    assert "alerts.toml: unmanaged" in capsys.readouterr().err
    assert checkout.alert.read_bytes() == SECOND
    assert checkout.outputs() == baseline
    checkout.alert.write_bytes(FIRST)
    assert checkout.pin(first) == 0
    assert capsys.readouterr().out == "alerts.toml: installed\n"
    assert checkout.alert.is_symlink()
    assert checkout.alert.read_bytes() == FIRST
    generation = checkout.current.readlink()
    generations = set(checkout.current.parent.iterdir())
    assert checkout.current.stat().st_mode & 0o777 == 0o700
    assert checkout.alert.stat().st_mode & 0o777 == 0o600
    assert checkout.pin(first) == 0
    assert capsys.readouterr().out == "alerts.toml: unchanged\n"
    assert checkout.current.readlink() == generation
    assert set(checkout.current.parent.iterdir()) == generations
    second = checkout.commit()
    assert checkout.pin(second) == 0
    assert checkout.alert.read_bytes() == SECOND
    manifest = checkout.current / "manifest.json"
    files = {ALERT: {"commit": second, "sha256": hashlib.sha256(SECOND).hexdigest()}}
    assert json.loads(manifest.read_bytes()) == {"commit": second, "files": files}
    checkout.alert.write_bytes(FIRST)
    assert checkout.pin(second) == 1
    assert "alerts.toml: installed bytes differ" in capsys.readouterr().err
    assert checkout.alert.read_bytes() == FIRST
    assert checkout.pin(second, "--overwrite-rules") == 0
    assert checkout.alert.read_bytes() == SECOND
    (checkout.repo / "rules" / ALERT).unlink()
    removed = checkout.commit()
    assert checkout.pin(removed) == 0
    assert "alerts.toml: kept (absent from commit)" in capsys.readouterr().out
    assert checkout.alert.read_bytes() == SECOND
    assert json.loads(manifest.read_bytes()) == {"commit": removed, "files": files}
    assert checkout.outputs() == baseline


def test_invalid_rule_leaves_even_pending_agent_changes_unwritten(
    checkout: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    assert checkout.sync() == 0
    checkout.source(ALERT, FIRST)
    assert checkout.pin(checkout.commit()) == 0
    baseline = checkout.outputs()
    generation = checkout.current.readlink()
    (checkout.repo / "definitions/example/AGENTS.md").write_text("new instructions")
    checkout.source(ALERT, b"wrong = true\n")
    assert checkout.pin(checkout.commit(), "--overwrite-rules") == 1
    assert ALERT in capsys.readouterr().err
    assert checkout.alert.read_bytes() == FIRST
    assert checkout.current.readlink() == generation
    assert checkout.outputs() == baseline


@pytest.fixture
def routed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    def load(path: Path) -> str:
        agent = tomllib.loads(path.read_text())["agent"]
        assert isinstance(agent, str)
        return agent

    def recipients(agent: str) -> frozenset[str]:
        return frozenset([agent])

    monkeypatch.setitem(rules.KINDS, "routes.toml", rules.route_reader(load, recipients))
    anchor = tmp_path / "etc"
    anchor.mkdir(mode=0o700)
    directory = anchor / "slimemold"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(
        service_policy, "installed_policy", lambda: service_policy.read_policy(anchor, os.getuid())
    )
    policy = directory / "clock.toml"
    policy.write_text('clock_recipients=["example","other"]')
    policy.chmod(0o600)
    return policy


def test_each_routed_agent_needs_both_lists(
    checkout: Checkout, routed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.source(ALERT, FIRST)
    checkout.source("routes.toml", b'agent="other"')
    assert checkout.pin(checkout.commit()) == 1
    assert "other missing from clock_recipients" in capsys.readouterr().err
    assert list(checkout.config.parent.iterdir()) == [checkout.config]
    checkout.source("routes.toml", b'agent="example"')
    revision = checkout.commit()
    routed.write_text('clock_recipients=["other"]')
    assert checkout.pin(revision) == 1
    assert "example missing from administrator allowlist" in capsys.readouterr().err
    assert list(checkout.config.parent.iterdir()) == [checkout.config]
    routed.write_text('clock_recipients=["example"]')
    assert checkout.pin(revision) == 0
    assert checkout.config.with_name("routes.toml").read_bytes() == b'agent="example"'
    assert checkout.alert.read_bytes() == FIRST


def change_agent(checkout: Checkout) -> None:
    agent = checkout.repo / "definitions/example"
    (agent / "agent.toml").write_text('harness="codex"\nmodel="new"\neffort="high"\nwake="01:23"\n')
    (agent / "AGENTS.md").write_text("new instructions")


def test_read_only_store_preserves_active_outputs(checkout: Checkout) -> None:
    assert checkout.sync() == 0
    before = checkout.outputs()
    checkout.source(ALERT, FIRST)
    assert checkout.pin(checkout.commit()) == 0
    pointer = checkout.current.readlink()
    manifest = (checkout.current / rules.MANIFEST).read_bytes()
    change_agent(checkout)
    checkout.source(ALERT, SECOND)
    revision = checkout.commit()
    store = checkout.current.parent
    store.chmod(0o500)
    try:
        if os.access(store, os.W_OK):
            pytest.skip("test account can override directory permissions")
        assert checkout.pin(revision) == 1
    finally:
        store.chmod(0o700)
    assert checkout.outputs() == before
    assert checkout.current.readlink() == pointer
    assert (checkout.current / rules.MANIFEST).read_bytes() == manifest
    assert checkout.alert.read_bytes() == FIRST
    assert checkout.pin(revision) == 0
    assert checkout.outputs() == before


@pytest.mark.parametrize("blocked", ["current", "schedule"])
def test_rules_only_with_immutable_destination(checkout: Checkout, blocked: str) -> None:
    if sys.platform != "darwin":
        pytest.skip("requires macOS immutable file flags")
    assert checkout.sync() == 0
    baseline = checkout.outputs()
    checkout.source(ALERT, FIRST)
    assert checkout.pin(checkout.commit()) == 0
    original = checkout.current.readlink()
    manifest = (checkout.current / rules.MANIFEST).read_bytes()
    change_agent(checkout)
    checkout.source(ALERT, SECOND)
    revision = checkout.commit()
    path = checkout.current if blocked == "current" else checkout.config.with_name("schedule")
    flags = path.lstat().st_flags
    os.chflags(path, flags | stat.UF_IMMUTABLE, follow_symlinks=False)
    try:
        assert path.lstat().st_flags & stat.UF_IMMUTABLE
        if blocked == "current":
            assert checkout.pin(revision) == 1
            assert checkout.current.readlink() == original
            assert (checkout.current / rules.MANIFEST).read_bytes() == manifest
            assert checkout.alert.read_bytes() == FIRST
        else:
            assert checkout.pin(revision) == 0
            assert checkout.alert.read_bytes() == SECOND
        assert checkout.outputs() == baseline
    finally:
        os.chflags(path, flags, follow_symlinks=False)
    assert checkout.pin(revision) == 0
    assert checkout.alert.read_bytes() == SECOND
    assert checkout.outputs() == baseline


def test_configured_worktree_cannot_redirect_object_reads(
    checkout: Checkout, tmp_path: Path
) -> None:
    checkout.source(ALERT, FIRST)
    selected = checkout.commit()
    other = Checkout(tmp_path / "other", checkout.config)
    other.repo.mkdir()
    other.git("init", "-q")
    other.source(ALERT, SECOND)
    unrelated = other.commit()
    checkout.git("config", "core.worktree", str(other.repo))
    assert checkout.pin(unrelated) == 1
    assert list(checkout.config.parent.iterdir()) == [checkout.config]
    assert checkout.pin(selected) == 0
    assert checkout.alert.read_bytes() == FIRST


def test_interrupted_switch_preserves_complete_previous_generation(
    checkout: Checkout, routed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    route = checkout.config.with_name("routes.toml")
    assert checkout.sync() == 0
    checkout.source(ALERT, FIRST)
    checkout.source(route.name, b'agent="example"')
    assert checkout.pin(checkout.commit()) == 0
    baseline = checkout.outputs()
    old = checkout.current.readlink()
    checkout.source(ALERT, SECOND)
    checkout.source(route.name, b'agent = "example"')
    change_agent(checkout)
    new = checkout.commit()

    def interrupt(path: Path, target: Path) -> None:
        assert path == checkout.current
        assert (path.parent / target / ALERT).read_bytes() == SECOND
        raise OSError("fixture stopped after staging")

    with monkeypatch.context() as fault:
        fault.setattr(rules, "switch_link", interrupt)
        assert checkout.pin(new) == 1
    assert checkout.current.readlink() == old
    assert (checkout.alert.read_bytes(), route.read_bytes()) == (FIRST, b'agent="example"')
    assert checkout.outputs() == baseline
    assert checkout.pin(new) == 0
    assert checkout.outputs() == baseline
    assert (checkout.alert.read_bytes(), route.read_bytes()) == (SECOND, b'agent = "example"')


def test_pin_selects_history_over_head_index_and_worktree(checkout: Checkout) -> None:
    checkout.source(ALERT, FIRST)
    historical = checkout.commit()
    checkout.source(ALERT, SECOND)
    checkout.commit()
    checkout.source(ALERT, b'room="index"')
    checkout.git("add", "rules")
    checkout.source(ALERT, b'room="working"')
    assert checkout.pin(historical.upper()) == 0
    assert checkout.alert.read_bytes() == FIRST
    manifest = json.loads((checkout.current / rules.MANIFEST).read_bytes())
    assert manifest == {
        "commit": historical,
        "files": {ALERT: {"commit": historical, "sha256": hashlib.sha256(FIRST).hexdigest()}},
    }


@pytest.mark.parametrize("cut", ["alerts.toml", "routes.toml", "final"])
def test_interrupted_first_adoption_retries_without_exposing_new_bytes(
    checkout: Checkout, routed: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    checkout.alert.write_bytes(FIRST)
    checkout.source(ALERT, SECOND)
    checkout.source("routes.toml", b'agent="example"')
    revision = checkout.commit()
    route = checkout.config.with_name("routes.toml")
    replace = os.replace

    def stop(source: Path, destination: Path) -> None:
        if destination.name == cut or (
            cut == "final" and destination == checkout.current and checkout.current.is_symlink()
        ):
            raise OSError("fixture stopped during adoption")
        replace(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", stop)
        assert checkout.pin(revision, "--overwrite-rules") == 1
    assert checkout.alert.read_bytes() == FIRST
    assert not route.exists()
    assert json.loads((checkout.current / rules.MANIFEST).read_bytes()) == {
        "commit": None,
        "files": {},
    }
    assert checkout.pin(revision, "--overwrite-rules") == 0
    assert checkout.alert.read_bytes() == SECOND
    assert route.read_bytes() == b'agent="example"'


@pytest.mark.parametrize(
    "path", ["alerts.toml", "alerts.toml/subdir/config", ".slimemold-rules/future/launch"]
)
@pytest.mark.parametrize("pinned", [False, True])
def test_managed_paths_are_reserved(checkout: Checkout, path: str, pinned: bool) -> None:
    assert checkout.sync() == 0
    checkout.source(ALERT, FIRST)
    original = checkout.commit()
    assert checkout.pin(original) == 0
    previous = checkout.current.readlink()
    baseline = checkout.outputs()
    checkout.config.write_text(
        checkout.config.read_text().replace('"launch.toml"', json.dumps(path))
    )
    checkout.source(ALERT, SECOND)
    assert (checkout.pin(checkout.commit()) if pinned else checkout.sync()) == 1
    assert checkout.current.readlink() == previous
    assert checkout.alert.read_bytes() == FIRST
    assert checkout.outputs() == baseline


def test_unpinned_sync_without_git(checkout: Checkout, monkeypatch: pytest.MonkeyPatch) -> None:
    checkout.source(ALERT, FIRST)
    checkout.commit()
    monkeypatch.setenv("PATH", str(checkout.repo / "empty-path"))
    assert checkout.sync() == 0
    assert checkout.outputs()["schedule"].startswith(b"# Generated by slimemold sync")


def test_rules_only_ignores_invalid_agent_definition(checkout: Checkout) -> None:
    (checkout.repo / "definitions/example/agent.toml").write_text("invalid")
    checkout.source(ALERT, FIRST)
    assert checkout.pin(checkout.commit()) == 0
    assert checkout.alert.read_bytes() == FIRST
    assert {p.name for p in checkout.config.parent.iterdir()} == {
        checkout.config.name,
        ALERT,
        rules.STORE,
    }


def test_busy_installer_refuses_a_second_install(
    checkout: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.source(ALERT, FIRST)
    revision = checkout.commit()
    with rules.install_lock(checkout.config.parent):
        assert checkout.pin(revision) == 1
    assert "another sync" in capsys.readouterr().err
    assert list(checkout.config.parent.iterdir()) == [checkout.config]
    assert checkout.pin(revision) == 0


@pytest.mark.parametrize("target", ["store", "generation"])
def test_nonprivate_managed_directory_is_refused(checkout: Checkout, target: str) -> None:
    checkout.source(ALERT, FIRST)
    assert checkout.pin(checkout.commit()) == 0
    original = checkout.current.readlink()
    path = checkout.current.parent if target == "store" else checkout.current.resolve()
    path.chmod(0o755)
    checkout.source(ALERT, SECOND)
    try:
        assert checkout.pin(checkout.commit()) == 1
    finally:
        path.chmod(0o700)
    assert checkout.current.readlink() == original
    assert checkout.alert.read_bytes() == FIRST


def test_plain_sync_renders_even_during_rule_install(checkout: Checkout) -> None:
    with rules.install_lock(checkout.config.parent):
        assert checkout.sync() == 0
        assert checkout.outputs()["schedule"].startswith(b"# Generated by slimemold sync")


def test_legacy_sync_can_render_when_directory_locks_are_unsupported(
    checkout: Checkout, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(fd: int, mode: int) -> None:
        raise OSError(errno.ENOTSUP, "fixture cannot lock")

    monkeypatch.setattr("slimemold.rules.fcntl.flock", unavailable)
    assert checkout.sync() == 0
    assert checkout.outputs()["schedule"].startswith(b"# Generated by slimemold sync")
    checkout.source(ALERT, FIRST)
    assert checkout.pin(checkout.commit()) == 1
    assert not checkout.alert.exists()


def test_first_install_reserves_rule_as_output_parent(checkout: Checkout) -> None:
    checkout.source(ALERT, FIRST)
    checkout.config.write_text(
        checkout.config.read_text().replace('"prompts"', '"alerts.toml/nested"')
    )
    assert checkout.pin(checkout.commit()) == 1
    assert list(checkout.config.parent.iterdir()) == [checkout.config]


@pytest.mark.parametrize("pin_first", [False, True])
def test_plain_and_pinned_run_independently_in_either_order(
    checkout: Checkout, pin_first: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.source(ALERT, FIRST)
    revision = checkout.commit()
    if not pin_first:
        assert checkout.sync() == 0
        baseline = checkout.outputs()
        change_agent(checkout)
    capsys.readouterr()
    assert checkout.pin(revision) == 0
    assert capsys.readouterr().out == "alerts.toml: installed\n"
    if pin_first:
        assert {p.name for p in checkout.config.parent.iterdir()} == {
            checkout.config.name,
            ALERT,
            rules.STORE,
        }
    else:
        assert checkout.outputs() == baseline
    current = checkout.current.readlink()
    manifest = (checkout.current / rules.MANIFEST).read_bytes()
    checkout.source("unknown.toml", b"invalid")
    assert checkout.sync() == 0
    assert (
        capsys.readouterr().out
        == "Rules skipped: supply --rules-commit to install rules\n" + SUCCESS
    )
    if not pin_first:
        assert all(data != baseline[name] for name, data in checkout.outputs().items())
    assert checkout.alert.read_bytes() == FIRST
    assert checkout.current.readlink() == current
    assert (checkout.current / rules.MANIFEST).read_bytes() == manifest
