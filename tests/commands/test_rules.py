import errno
import hashlib
import json
import os
import stat
import sys
import tomllib
from pathlib import Path

import pytest

from fixtures.rules_fixture import ALERT, LIST, Checkout, install_policy, list_bytes, sync_config
from slimemold.commands import rules
from slimemold.config import recipient_list, rule_store
from slimemold.config.sync import load_settings
from slimemold.diagnostics import (
    alert_copies,
    alerts,
    cleanup_config,
    digest,
    leftover_alerts,
    leftover_coverage,
    resource_delivery,
    standards_config,
    usage_config,
)
from slimemold.providers import pace_config
from slimemold.reviews import (
    poll,
    poll_idle,
    poll_ready,
    poll_red_reminders,
    poll_releases,
    poll_stalled,
    reviewed_merges,
    stale_pulls,
    task_list,
    updates,
    waiting,
    work,
)
from slimemold.sessions import attached_idle
from slimemold.spores import accept_merges

COPIES = alert_copies.CONFIG
FIRST = b'room = "first"\r\n'
SECOND = b'room = "second"\n'
DIGEST = (
    b'room = "digest"\nat = "08:00"\nmarkdown = true\ntext_job = "digest"\n'
    b'rate_limit_sessions = ["unrouted"]\n'
    b'[next]\nunrouted = "~/notes.md"\n'
    b'[tasks]\nfinished_command = ["/opt/example/list", "completed"]\n'
    b'asked_field = "requested_by"\nasked_value = "operator"\n'
    b'plan_command = ["/opt/example/list", "planned"]\n'
    b'owner_field = "assignee"\norder_field = "rank"\n'
)
TASKS = (
    b'list_command = ["/opt/example/list-waiting"]\narea_field = "area"\n'
    b'triage_recipient = "example"\nallowed_tags = []\n[recipients]\ndocs = "other"\n'
)
WORK = (
    b'list_command = ["/opt/example/list-open"]\n'
    b'owner_field = "assignee"\n'
    b'extra_owners = ["unrouted"]\n'
)
PACE = b'[subscriptions.blue]\nprovider = "sample"\naccount = "blue"\nweekly = "week"\n'
STANDARDS = (
    b'command = ["/usr/local/bin/check-standards"]\nstale_after_days = 8\ntimeout_seconds = 60\n'
)
SUCCESS = "Synced 1 agents: example\n"


@pytest.fixture
def checkout(tmp_path: Path) -> Checkout:
    repo = tmp_path / "repo"
    agent = repo / "definitions" / "example"
    agent.mkdir(parents=True)
    (agent / "agent.toml").write_text(
        'harness="codex"\nmodel="model"\neffort="high"\nkeepalive=true\n'
    )
    (tmp_path / "clock").mkdir()
    config = sync_config(tmp_path / "clock/config.toml", "../repo/definitions", ["example"])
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
def policy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    return install_policy(monkeypatch, tmp_path / "etc", ["example", "other"])


@pytest.fixture
def routed(monkeypatch: pytest.MonkeyPatch, policy: Path) -> Path:
    def load(path: Path) -> str:
        agent = tomllib.loads(path.read_text())["agent"]
        assert isinstance(agent, str)
        return agent

    def recipients(agent: str) -> frozenset[str]:
        return frozenset([agent])

    monkeypatch.setitem(rules.KINDS, "routes.toml", rules.route_reader(load, recipients))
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
        rule_store.STORE,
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

    monkeypatch.setattr("slimemold.commands.rules.fcntl.flock", unavailable)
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
    assert capsys.readouterr().out == "alerts.toml: installed, new\n"
    if pin_first:
        assert {p.name for p in checkout.config.parent.iterdir()} == {
            checkout.config.name,
            ALERT,
            rule_store.STORE,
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


POLL = b"""dev = "dev-account"
review = "review-account"
maintainer = "owner"
alerts_room = "room"

[reviewers]
example = ["other"]

[repo."owner/one"]
lead = "example"
merged = ["other"]

[repo."owner/two"]
owners = ["example", "other"]
review = "author"
"""
READY = b'list_command = ["/opt/example/list-ready"]\nowner_field = "who"\nabsent_minutes = 5\n'
CLEANUP = b'mode = "dry_run"\nwork_roots = ["/srv/work"]\nclone_roots = ["/srv/clones"]\n'
RELEASES = b'commits = 10\ndays = 14\nmin_days_between = 1\nremind_days = 7\nrepos = ["o/r"]\n'
SET = {
    COPIES: b'agents = ["example"]\n',
    ALERT: FIRST,
    attached_idle.CONFIG: b"idle_hours = 24\n",
    cleanup_config.CONFIG: CLEANUP,
    "digest.toml": DIGEST,
    leftover_alerts.CONFIG: b"enabled = true\n",
    leftover_coverage.CONFIG: b"enabled = false\n",
    "pace.toml": PACE,
    "poll.toml": POLL,
    "ready-tasks.toml": READY,
    LIST: list_bytes("example", "other"),
    "red-reminders.toml": b"remind_days = 3\n",
    "releases.toml": RELEASES,
    "resources.toml": b'monitor = "other"\n',
    reviewed_merges.CONFIG: b'maintainer_label = "Pat"\n',
    "stale-pulls.toml": b"quiet_days = 3\n",
    "stalled-tasks.toml": b"quiet_hours = 12\n",
    "standards.toml": STANDARDS,
    "tasks.toml": TASKS,
    "updates.toml": b'bots = ["dependabot"]\n',
    "usage.toml": b'at = "06:00"\nzone = "Europe/Berlin"\n[roots]\nclaude = "~/claude/projects"\n',
    waiting.CONFIG: b'maintainer_names = ["Ada", "the maintainer"]\n',
    "work.toml": WORK,
    poll_idle.CONFIG: b"idle_minutes = 20\n",
}
NEXT = {
    COPIES: b"agents = []\n",
    ALERT: SECOND,
    attached_idle.CONFIG: (
        b'idle_hours = 48\nexclusion_command = ["/opt/example/check-excluded", "{session}"]\n'
    ),
    cleanup_config.CONFIG: CLEANUP.replace(b"dry_run", b"apply"),
    "digest.toml": DIGEST.replace(b'"08:00"', b'"09:00"'),
    leftover_alerts.CONFIG: b"enabled = false\n",
    leftover_coverage.CONFIG: b"enabled = true\n",
    "pace.toml": PACE + b"slow = 1\n",
    "poll.toml": POLL.replace(b'"dev-account"', b'"next-account"'),
    "ready-tasks.toml": READY.replace(b"5", b"10"),
    LIST: list_bytes("other", "example"),
    "red-reminders.toml": b"remind_days = 5\n",
    "releases.toml": RELEASES.replace(b"commits = 10", b"commits = 20"),
    "resources.toml": b'monitor = "example"\n',
    reviewed_merges.CONFIG: b'maintainer_label = "Sam"\n',
    "stale-pulls.toml": b"quiet_days = 5\n",
    "stalled-tasks.toml": b"quiet_hours = 6\n",
    "standards.toml": STANDARDS.replace(b"timeout_seconds = 60", b"timeout_seconds = 90"),
    "tasks.toml": TASKS.replace(b"allowed_tags = []", b'allowed_tags = ["gpu"]'),
    "updates.toml": b'bots = ["renovate"]\nnotify = true\n',
    "usage.toml": b'at = "07:00"\nzone = "UTC"\n[roots]\nclaude = "~/claude/projects"\n',
    waiting.CONFIG: b'maintainer_names = ["Sam"]\n',
    "work.toml": WORK.replace(b'["unrouted"]', b'["unrouted", "other-owner"]'),
    poll_idle.CONFIG: b"",
}
INVALID = {
    COPIES: (b'agents = "example"\n', "expected only agents, a list of different agent names"),
    ALERT: (b"wrong = true\n", "expected only room, the name of the room alerts go to"),
    attached_idle.CONFIG: (
        b"idle_hours = 0\n",
        "expected idle_hours, a whole number of at least 1",
    ),
    cleanup_config.CONFIG: (b'work_roots = ["/srv/work"]\n', "work_roots need clone_roots"),
    "digest.toml": (
        DIGEST.replace(b'asked_value = "operator"\n', b""),
        f"tasks: {digest.TASKS_EXPECTED}; asked_field and asked_value must be set together",
    ),
    leftover_alerts.CONFIG: (
        b'enabled = "yes"\n',
        "expected only enabled = true or false",
    ),
    leftover_coverage.CONFIG: (
        b"extra = true\n",
        "expected only enabled = true or false",
    ),
    LIST: (
        b"clock_recipients = []\n",
        "expected only clock_recipients, a nonempty list of agent names",
    ),
    "pace.toml": (PACE + b"stop = 1\n", "blue: stop must be at or below slow"),
    "poll.toml": (
        b'dev = "dev-account"\n',
        "alerts_room: expected the name of the room that reaches the maintainer",
    ),
    "ready-tasks.toml": (READY.replace(b"5", b"0"), poll_ready.EXPECTED),
    "red-reminders.toml": (
        b"remind_days = 0\n",
        "expected only remind_days, a whole number of at least 1",
    ),
    "releases.toml": (RELEASES.replace(b"days = 14", b"days = 0"), poll_releases.EXPECTED),
    "resources.toml": (
        b"monitor = 3\n",
        ("must contain only monitor, a configured agent name, and an optional disk table"),
    ),
    reviewed_merges.CONFIG: (
        b'maintainer_label = " Pat "\n',
        "expected only maintainer_label (1-64 printable characters)",
    ),
    "stale-pulls.toml": (
        b"quiet_days = 0\n",
        "expected only quiet_days, a whole number of at least 1",
    ),
    "stalled-tasks.toml": (
        b'quiet_hours = 12\ncommand = ["not-allowed"]\n',
        "expected only quiet_hours, a whole number of at least 1",
    ),
    "standards.toml": (
        b'command = ["relative/check"]\n',
        "command[0] must be an absolute path without '..'",
    ),
    "tasks.toml": (TASKS.replace(b'area_field = "area"\n', b""), task_list.EXPECTED),
    "updates.toml": (b"bots = []\n", "bots: expected at least one login"),
    "usage.toml": (
        b'at = "06:00"\n[roots]\ncodex = ["relative"]\n',
        "root must be an absolute path without '..'",
    ),
    waiting.CONFIG: (
        b'maintainer_names = [""]\n',
        "maintainer_names holds something that is not a name",
    ),
    "work.toml": (
        b'list_command = ["/opt/example/list-open"]\nextra = true\n',
        "invalid work settings",
    ),
    poll_idle.CONFIG: (b"idle_minutes = 0\n", "expected a positive integer idle_minutes"),
}
READERS = {
    COPIES: alert_copies.load_agents,
    ALERT: alerts.load_room,
    attached_idle.CONFIG: attached_idle.load_settings,
    cleanup_config.CONFIG: lambda path: cleanup_config.load_settings(path, home=path.parent),
    "digest.toml": digest.load_settings,
    leftover_alerts.CONFIG: leftover_alerts.enabled,
    leftover_coverage.CONFIG: leftover_alerts.enabled,
    pace_config.CONFIG: pace_config.load_settings,
    "poll.toml": poll.load_settings,
    LIST: recipient_list.installed,
    "resources.toml": resource_delivery.monitor_name,
    poll_red_reminders.CONFIG: poll_red_reminders.load_remind_days,
    poll_releases.CONFIG: poll_releases.load_settings,
    reviewed_merges.CONFIG: reviewed_merges.load_label,
    stale_pulls.CONFIG: stale_pulls.load_quiet_days,
    standards_config.CONFIG: standards_config.load_settings,
    poll_ready.CONFIG: poll_ready.settings,
    poll_stalled.CONFIG: poll_stalled.settings,
    task_list.CONFIG: task_list.settings,
    updates.NAME: updates.load_settings,
    usage_config.CONFIG: lambda path: usage_config.load_settings(path, account_home=path.parent),
    waiting.CONFIG: waiting.names,
    work.CONFIG: work.settings,
    poll_idle.CONFIG: poll_idle.settings,
}
EXCLUDED = [
    "config.toml",
    "digest-tasks.toml",
    "unrelated.toml",
]


UNLISTED_SET = {name: data for name, data in SET.items() if name != LIST}


def allow(checkout: Checkout, *names: str) -> None:
    text = checkout.config.read_text()
    start = text.index("clock_recipients=")
    end = text.index("\n", start)
    checkout.config.write_text(f"{text[:start]}clock_recipients={json.dumps(names)}{text[end:]}")


@pytest.fixture
def full(checkout: Checkout, policy: Path) -> Checkout:
    allow(checkout, "example", "other")
    return checkout


def publish(checkout: Checkout, contents: dict[str, bytes]) -> str:
    for name, data in contents.items():
        checkout.source(name, data)
    return checkout.commit()


def installed_set(checkout: Checkout) -> dict[str, bytes]:
    return {name: checkout.config.with_name(name).read_bytes() for name in SET}


def lines(statuses: dict[str, str]) -> str:
    return "".join(f"{name}: {status}\n" for name, status in statuses.items())


def test_full_set_installs_in_one_run_and_each_clock_reader_follows_its_link(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    revision = publish(full, SET)
    assert full.pin(revision) == 0
    assert capsys.readouterr().out == lines(dict.fromkeys(SET, "installed, new"))
    config = full.config.parent
    assert all((config / name).is_symlink() for name in SET)
    assert installed_set(full) == SET
    manifest = json.loads((full.current / rules.MANIFEST).read_bytes())
    assert manifest["files"].keys() == SET.keys()
    assert alerts.load_room(config / ALERT) == "first"
    settings = poll.load_settings(config / "poll.toml")
    assert settings is not None
    assert [repo.slug for repo in settings.repos] == ["owner/one", "owner/two"]
    assert accept_merges.scoped_settings(config / "poll.toml")[0] == settings
    assert resource_delivery.monitor_name(config / "resources.toml") == "other"
    bots = updates.load_settings(config / "updates.toml")
    assert bots is not None and bots.bots == ("dependabot",)
    assert READERS.keys() == rules.KINDS.keys()
    assert all(read(config / name) is not None for name, read in READERS.items())


@pytest.mark.parametrize("name", sorted(INVALID))
def test_one_invalid_file_refuses_the_whole_set(
    full: Checkout, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    data, message = INVALID[name]
    assert full.pin(publish(full, {**SET, name: data})) == 1
    assert capsys.readouterr().err == f"slimemold sync: {name}: {message}\n"
    assert list(full.config.parent.iterdir()) == [full.config]
    assert full.pin(publish(full, SET)) == 0
    capsys.readouterr()
    generation = full.current.readlink()
    assert full.pin(publish(full, {**NEXT, name: data}), "--overwrite-rules") == 1
    assert capsys.readouterr().err == f"slimemold sync: {name}: {message}\n"
    assert installed_set(full) == SET
    assert full.current.readlink() == generation


OUTSIDER = {
    "alert copies": (COPIES, b'agents = ["example", "outsider"]\n'),
    "reviewers key": (
        "poll.toml",
        POLL.replace(b'example = ["other"]', b'example = ["other"]\noutsider = ["example"]'),
    ),
    "reviewers value": (
        "poll.toml",
        POLL.replace(b'example = ["other"]', b'example = ["other", "outsider"]'),
    ),
    "lead": ("poll.toml", POLL + b'\n[repo."owner/three"]\nlead = "outsider"\nreview = "author"\n'),
    "owners": ("poll.toml", POLL.replace(b'["example", "other"]', b'["example", "outsider"]')),
    "merged": ("poll.toml", POLL.replace(b'merged = ["other"]', b'merged = ["outsider"]')),
    "monitor": ("resources.toml", b'monitor = "outsider"\n'),
    "task recipient": ("tasks.toml", TASKS.replace(b'docs = "other"', b'docs = "outsider"')),
    "triage recipient": (
        "tasks.toml",
        TASKS.replace(b'triage_recipient = "example"', b'triage_recipient = "outsider"'),
    ),
}


@pytest.mark.parametrize("place", OUTSIDER)
def test_every_routed_agent_needs_both_recipient_lists(
    full: Checkout, policy: Path, place: str, capsys: pytest.CaptureFixture[str]
) -> None:
    name, data = OUTSIDER[place]
    assert data != SET[name]
    revision = publish(full, {**UNLISTED_SET, name: data})
    assert full.pin(revision) == 1
    assert f"{name}: outsider missing from clock_recipients" in capsys.readouterr().err
    assert list(full.config.parent.iterdir()) == [full.config]
    allow(full, "example", "other", "outsider")
    assert full.pin(revision) == 1
    assert f"{name}: outsider missing from administrator allowlist" in capsys.readouterr().err
    assert list(full.config.parent.iterdir()) == [full.config]
    policy.write_text('clock_recipients=["example","other","outsider"]')
    assert full.pin(revision) == 0
    assert full.config.with_name(name).read_bytes() == data


def test_identical_hand_written_set_is_adopted(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, data in SET.items():
        full.config.with_name(name).write_bytes(data)
    assert full.pin(publish(full, SET)) == 0
    assert capsys.readouterr().out == lines(dict.fromkeys(SET, "installed"))
    assert all(full.config.with_name(name).is_symlink() for name in SET)
    assert installed_set(full) == SET


def test_every_differing_file_is_named_in_one_refusal(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, data in SET.items():
        full.config.with_name(name).write_bytes(data)
    for name in ("poll.toml", "updates.toml"):
        full.config.with_name(name).write_bytes(b"# local\n" + SET[name])
    revision = publish(full, SET)
    assert full.pin(revision) == 1
    err = capsys.readouterr().err
    assert "poll.toml: unmanaged file differs" in err
    assert "updates.toml: unmanaged file differs" in err
    assert not full.config.with_name(rule_store.STORE).exists()
    assert full.config.with_name(ALERT).read_bytes() == FIRST
    assert full.pin(revision, "--overwrite-rules") == 0
    assert installed_set(full) == SET
    generation = full.current.readlink()
    drifted = {ALERT: NEXT[ALERT], "resources.toml": NEXT["resources.toml"]}
    for name, data in drifted.items():
        full.config.with_name(name).write_bytes(data)
    assert full.pin(revision) == 1
    err = capsys.readouterr().err
    assert "alerts.toml: installed bytes differ from manifest" in err
    assert "resources.toml: installed bytes differ from manifest" in err
    assert full.current.readlink() == generation
    assert installed_set(full) == {**SET, **drifted}


def test_switch_files_new_kept_and_switched_off_by_hand(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    assert full.pin(publish(full, {ALERT: FIRST})) == 0
    assert capsys.readouterr().out == "alerts.toml: installed, new\n"
    assert full.pin(publish(full, SET)) == 0
    assert capsys.readouterr().out == lines(
        {name: "unchanged" if name == ALERT else "installed, new" for name in sorted(SET)}
    )
    (full.repo / "rules/updates.toml").unlink()
    dropped = full.commit()
    assert full.pin(dropped) == 0
    assert "updates.toml: kept (absent from commit)\n" in capsys.readouterr().out
    assert full.config.with_name("updates.toml").read_bytes() == SET["updates.toml"]
    full.config.with_name("updates.toml").unlink()
    assert full.pin(dropped) == 0
    assert "updates.toml: forgotten (removed by hand, absent from commit)\n" in (
        capsys.readouterr().out
    )
    manifest = json.loads((full.current / rules.MANIFEST).read_bytes())
    assert manifest["files"].keys() == SET.keys() - {"updates.toml"}
    assert full.pin(dropped) == 0
    assert capsys.readouterr().out == lines(dict.fromkeys(sorted(manifest["files"]), "unchanged"))
    full.config.with_name("poll.toml").unlink()
    assert full.pin(dropped) == 1
    assert "poll.toml: managed file was removed by hand" in capsys.readouterr().err
    assert not full.config.with_name("poll.toml").exists()
    assert full.pin(dropped, "--overwrite-rules") == 0
    assert "poll.toml: installed, new\n" in capsys.readouterr().out
    assert full.config.with_name("poll.toml").read_bytes() == POLL


@pytest.mark.parametrize("side", ["before", "after"])
def test_kill_on_either_side_of_the_switch_leaves_one_complete_set(
    full: Checkout, monkeypatch: pytest.MonkeyPatch, side: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert full.pin(publish(full, SET)) == 0
    old = full.current.readlink()
    revision = publish(full, NEXT)
    replace = os.replace

    def killed(source: Path, destination: Path) -> None:
        if Path(destination) == full.current and side == "before":
            raise OSError("fixture killed before the switch")
        replace(source, destination)
        if Path(destination) == full.current:
            raise OSError("fixture killed after the switch")

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", killed)
        assert full.pin(revision) == 1
    capsys.readouterr()
    if side == "before":
        assert full.current.readlink() == old
        assert installed_set(full) == SET
    else:
        assert full.current.readlink() != old
        assert installed_set(full) == NEXT
    assert full.pin(revision) == 0
    status = "installed" if side == "before" else "unchanged"
    assert capsys.readouterr().out == lines(dict.fromkeys(SET, status))
    assert installed_set(full) == NEXT


@pytest.mark.parametrize("name", EXCLUDED)
def test_hand_written_configs_and_link_refusing_switches_are_refused(
    full: Checkout, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert full.pin(publish(full, {**SET, name: b"enabled = true\n"})) == 1
    assert f"refused rules entry {name!r}" in capsys.readouterr().err
    assert list(full.config.parent.iterdir()) == [full.config]


def test_plain_sync_is_unchanged_by_a_full_rules_directory(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    assert full.sync() == 0
    assert capsys.readouterr().out == SUCCESS
    baseline = full.outputs()
    entries = sorted(p.name for p in full.config.parent.iterdir())
    publish(full, {**SET, **dict.fromkeys(EXCLUDED, b"x = 1\n")})
    assert full.sync() == 0
    assert (
        capsys.readouterr().out
        == "Rules skipped: supply --rules-commit to install rules\n" + SUCCESS
    )
    assert full.outputs() == baseline
    assert sorted(p.name for p in full.config.parent.iterdir()) == entries


POLL_FIELDS = {
    "dev": "GitHub login",
    "review": "GitHub login",
    "maintainer": "GitHub login",
    "alerts_room": "room",
    "maintainer_notices": "boolean",
    "commit_emails": "email addresses",
    "reviewers": "agents",
    "repo": "repository tables",
}
REPO_FIELDS = {
    "lead": "agents",
    "owners": "agents",
    "merged": "agents",
    "review": "review mode",
    "requested": "review mode",
    "ignored_status": "commit status",
    "ignored_workflows": "workflow names",
}


GUARD_CASES = {"reviewers": {"reviewers key", "reviewers value"}}


def test_every_agent_field_of_the_poll_has_a_recipient_guard_case() -> None:
    assert POLL_FIELDS.keys() == poll.TOP
    assert REPO_FIELDS.keys() == poll.REPO
    fields = [
        name
        for table in (POLL_FIELDS, REPO_FIELDS)
        for name, kind in table.items()
        if kind == "agents"
    ]
    cases = set().union(*(GUARD_CASES.get(name, {name}) for name in fields))
    assert cases == {place for place, (name, _) in OUTSIDER.items() if name == "poll.toml"}


def test_a_kept_file_is_checked_against_the_recipient_lists_again(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    assert full.sync() == 0
    assert full.pin(publish(full, UNLISTED_SET)) == 0
    generation = full.current.readlink()
    (full.repo / "rules/poll.toml").unlink()
    (full.repo / "rules/resources.toml").unlink()
    dropped = full.commit()
    allow(full, "example")
    assert full.pin(dropped) == 1
    assert capsys.readouterr().err == (
        "slimemold sync: poll.toml: other missing from clock_recipients\n"
    )
    assert full.current.readlink() == generation
    allow(full, "example", "other")
    assert full.pin(dropped) == 0
    assert capsys.readouterr().out == lines(
        {
            COPIES: "unchanged",
            ALERT: "unchanged",
            attached_idle.CONFIG: "unchanged",
            cleanup_config.CONFIG: "unchanged",
            "digest.toml": "unchanged",
            leftover_alerts.CONFIG: "unchanged",
            leftover_coverage.CONFIG: "unchanged",
            "pace.toml": "unchanged",
            "poll.toml": "kept (absent from commit)",
            "ready-tasks.toml": "unchanged",
            "red-reminders.toml": "unchanged",
            "releases.toml": "unchanged",
            "resources.toml": "kept (absent from commit)",
            reviewed_merges.CONFIG: "unchanged",
            "stale-pulls.toml": "unchanged",
            "stalled-tasks.toml": "unchanged",
            "standards.toml": "unchanged",
            "tasks.toml": "unchanged",
            "updates.toml": "unchanged",
            "usage.toml": "unchanged",
            waiting.CONFIG: "unchanged",
            "work.toml": "unchanged",
            poll_idle.CONFIG: "unchanged",
        }
    )


def test_a_link_left_dangling_by_an_interrupted_reinstatement_is_forgotten(
    full: Checkout, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    revision = publish(full, SET)
    assert full.pin(revision) == 0
    link = full.config.with_name("poll.toml")
    link.unlink()
    replace = os.replace
    switches = []

    def killed(source: Path, destination: Path) -> None:
        if Path(destination) == full.current:
            switches.append(source)
            if len(switches) == 2:
                raise OSError("fixture killed before the final switch")
        replace(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", killed)
        assert full.pin(revision, "--overwrite-rules") == 1
    assert link.is_symlink()
    assert not link.exists()
    (full.repo / "rules/poll.toml").unlink()
    capsys.readouterr()
    assert full.pin(full.commit()) == 0
    assert "poll.toml: forgotten (removed by hand, absent from commit)\n" in (
        capsys.readouterr().out
    )
    manifest = json.loads((full.current / rules.MANIFEST).read_bytes())
    assert manifest["files"].keys() == SET.keys() - {"poll.toml"}


def test_first_work_install_interrupted_before_final_switch_is_not_dangling(
    full: Checkout, monkeypatch: pytest.MonkeyPatch
) -> None:
    revision = publish(full, {work.CONFIG: WORK})
    replace = os.replace
    switches = []

    def killed(source: Path, destination: Path) -> None:
        if Path(destination) == full.current:
            switches.append(source)
            if len(switches) == 2:
                raise OSError("fixture killed before the final switch")
        replace(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", killed)
        assert full.pin(revision) == 1
    link = full.config.with_name(work.CONFIG)
    assert link.is_symlink()
    assert work.settings(link) is not None
    assert full.pin(revision) == 0
    assert link.read_bytes() == WORK


def test_usage_rule_uses_installed_homes_during_validation_and_after_sync(full: Checkout) -> None:
    revision = publish(full, {usage_config.CONFIG: b'at = "06:00"\n'})
    assert full.pin(revision) == 0
    settings = usage_config.load_settings(full.config.with_name(usage_config.CONFIG))
    assert settings is not None
    assert settings.roots == {"codex": (full.config.parent / "home",)}


def test_first_usage_install_interrupted_before_final_switch_is_not_dangling(
    full: Checkout, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = SET[usage_config.CONFIG]
    revision = publish(full, {usage_config.CONFIG: raw})
    replace = os.replace
    switches = []

    def killed(source: Path, destination: Path) -> None:
        if Path(destination) == full.current:
            switches.append(source)
            if len(switches) == 2:
                raise OSError("fixture killed before the final switch")
        replace(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", killed)
        assert full.pin(revision) == 1
    link = full.config.with_name(usage_config.CONFIG)
    assert link.is_symlink()
    assert usage_config.load_settings(link, account_home=full.config.parent) is not None
    assert full.pin(revision) == 0
    assert link.read_bytes() == raw


ROUTE = TASKS.replace(b'docs = "other"', b'docs = "outsider"')


def test_one_commit_adds_an_agent_to_the_list_and_routes_work_to_it(
    full: Checkout, policy: Path
) -> None:
    policy.write_text('clock_recipients=["example","other","outsider"]')
    assert full.pin(publish(full, SET)) == 0
    revision = publish(
        full, {LIST: list_bytes("example", "other", "outsider"), "tasks.toml": ROUTE}
    )
    assert full.pin(revision) == 0
    assert full.config.with_name("tasks.toml").read_bytes() == ROUTE
    assert recipient_list.installed(full.config) == frozenset({"example", "other", "outsider"})


@pytest.mark.parametrize("kept", [False, True])
def test_a_list_that_drops_a_routed_agent_is_refused_with_nothing_written(
    full: Checkout, kept: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    assert full.pin(publish(full, SET)) == 0
    capsys.readouterr()
    generation = full.current.readlink()
    if kept:
        for name in SET:
            if name != LIST:
                (full.repo / "rules" / name).unlink()
    assert full.pin(publish(full, {LIST: list_bytes("example")})) == 1
    assert f"missing from clock_recipients in {LIST}" in capsys.readouterr().err
    assert full.current.readlink() == generation
    assert installed_set(full) == SET


@pytest.mark.parametrize("installed_first", [False, True])
def test_a_list_that_drops_a_nudge_member_is_refused(
    full: Checkout, installed_first: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    text = full.config.read_text()
    full.config.write_text(f'{text}[nudge]\nmembers = ["other", "example"]\n')
    if installed_first:
        assert full.pin(publish(full, {LIST: list_bytes("example", "other")})) == 0
        capsys.readouterr()
    before = sorted(p.name for p in full.config.parent.iterdir())
    assert full.pin(publish(full, {LIST: list_bytes("example")})) == 1
    assert capsys.readouterr().err == (
        f"slimemold sync: {LIST}: other missing but in [nudge] members of the sync config; "
        "take it out of members first\n"
    )
    assert sorted(p.name for p in full.config.parent.iterdir()) == before


def test_a_nudge_member_the_config_key_omits_does_not_stop_a_sync_without_a_list_file(
    full: Checkout,
) -> None:
    allow(full, "example")
    text = full.config.read_text()
    full.config.write_text(f'{text}[nudge]\nmembers = ["other"]\n')
    assert full.pin(publish(full, {ALERT: FIRST})) == 0


def test_an_uncommitted_hand_written_list_decides_the_route_check(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    full.config.with_name(LIST).write_bytes(list_bytes("example"))
    assert full.pin(publish(full, {"tasks.toml": TASKS})) == 1
    assert f"other missing from clock_recipients in {LIST}" in capsys.readouterr().err
    full.config.with_name(LIST).write_text("clock_recipients = []\n")
    assert full.pin(publish(full, {"tasks.toml": TASKS})) == 1
    assert f"{LIST}: expected only clock_recipients" in capsys.readouterr().err
    assert not full.config.with_name("tasks.toml").exists()


def test_an_edited_list_is_repaired_with_overwrite_rules(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    revision = publish(full, {LIST: list_bytes("example")})
    assert full.pin(revision) == 0
    full.config.with_name(LIST).write_text("clock_recipients = [\n")
    assert full.pin(revision) == 1
    assert full.pin(revision, "--overwrite-rules") == 0
    assert recipient_list.installed(full.config) == frozenset({"example"})


@pytest.mark.parametrize("command", ["plain", "pinned"])
def test_sync_names_how_the_two_lists_differ_and_who_has_a_schedule_but_no_entry(
    full: Checkout, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    revision = publish(full, {LIST: list_bytes("other", "third")})
    assert full.sync() == 0
    assert full.pin(revision) == 0
    capsys.readouterr()
    assert (full.sync() if command == "plain" else full.pin(revision)) == 0
    assert capsys.readouterr().err == (
        "slimemold sync: warning: clock_recipients in the sync config differs from "
        f"{LIST}, which decides (only in {LIST}: third; only in the sync config: example)\n"
        "slimemold sync: warning: example has a schedule but is missing from "
        f"{LIST}, so the clock will not start it\n"
    )


def test_sync_says_that_an_equal_config_key_is_unused_and_is_quiet_without_it(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    revision = publish(full, {LIST: list_bytes("example", "other")})
    assert full.sync() == 0
    assert full.pin(revision) == 0
    assert capsys.readouterr().err == (
        f"slimemold sync: warning: clock_recipients in the sync config is unused: {LIST} decides\n"
    )
    text = full.config.read_text()
    full.config.write_text(
        "".join(line for line in text.splitlines(True) if not line.startswith("clock_recipients"))
    )
    assert full.pin(revision) == 0
    assert capsys.readouterr().err == ""


def test_plain_sync_warns_of_a_damaged_list(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    full.config.with_name(LIST).write_text("wrong = true\n")
    assert full.sync() == 0
    err = capsys.readouterr().err
    assert err.startswith(f"slimemold sync: warning: {LIST}: expected only clock_recipients")
    assert err.endswith("Until then the clock messages nobody\n")


@pytest.mark.parametrize("name", [ALERT, LIST])
def test_a_first_install_stopped_before_the_last_switch(
    full: Checkout, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    revision = publish(full, {name: SET[name]})
    replace = os.replace
    switches: list[Path] = []

    def stop(source: Path, destination: Path) -> None:
        if destination == full.current:
            switches.append(destination)
        if len(switches) == 2:
            raise OSError("fixture stopped before the last switch")
        replace(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", stop)
        assert full.pin(revision) == 1
    path = full.config.with_name(name)
    assert path.is_symlink()
    assert json.loads((full.current / rules.MANIFEST).read_bytes()) == {
        "commit": None,
        "files": {},
    }
    if name == LIST:
        assert path.read_bytes() == SET[name]
    else:
        assert not path.exists()
    assert full.pin(revision) == 0
    assert path.read_bytes() == SET[name]


@pytest.mark.parametrize("cut", [LIST, "final"])
def test_an_interrupted_adoption_of_a_hand_written_list_keeps_its_bytes(
    full: Checkout, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    path = full.config.with_name(LIST)
    path.write_bytes(list_bytes("example", "other"))
    revision = publish(full, {LIST: list_bytes("example", "other", "third")})
    replace = os.replace

    def stop(source: Path, destination: Path) -> None:
        if destination.name == cut or (
            cut == "final" and destination == full.current and full.current.is_symlink()
        ):
            raise OSError("fixture stopped during adoption")
        replace(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", stop)
        assert full.pin(revision, "--overwrite-rules") == 1
    assert path.read_bytes() == list_bytes("example", "other")
    assert full.pin(revision, "--overwrite-rules") == 0
    assert path.read_bytes() == list_bytes("example", "other", "third")


def test_a_list_removed_by_the_rollback_steps_leaves_the_config_key_deciding(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    assert full.pin(publish(full, {LIST: list_bytes("example")})) == 0
    path = full.config.with_name(LIST)
    (full.repo / "rules" / LIST).unlink()
    revision = full.commit()
    path.unlink()
    capsys.readouterr()
    assert full.pin(revision) == 0
    assert f"{LIST}: forgotten" in capsys.readouterr().out
    settings = load_settings(full.config)
    assert recipient_list.listed(full.config, settings) == settings.config_recipients
    assert settings.config_recipients


def test_plain_sync_warns_of_a_nudge_member_the_list_leaves_out(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    assert full.pin(publish(full, {LIST: list_bytes("example", "other")})) == 0
    text = full.config.read_text()
    full.config.write_text(f'{text}[nudge]\nmembers = ["third"]\n')
    capsys.readouterr()
    assert full.sync() == 0
    assert (
        f"third is in [nudge] members of the sync config but missing from {LIST}, "
        "so the nudge run fails\n"
    ) in capsys.readouterr().err


def test_plain_sync_warns_of_an_agent_named_for_copies_that_the_list_leaves_out(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    assert full.pin(publish(full, {LIST: list_bytes("example")})) == 0
    full.config.with_name("alert-copies.toml").write_text('agents = ["example", "third"]\n')
    capsys.readouterr()
    assert full.sync() == 0
    assert (
        "slimemold sync: warning: third is in alert-copies.toml but not on the recipient list, "
        "so it gets no copy\n"
    ) in capsys.readouterr().err


def test_a_pinned_sync_warns_of_a_defined_agent_until_plain_sync_writes_its_entry(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    path = full.config.with_name("launch.toml")
    revision = publish(full, {"tasks.toml": TASKS})
    assert full.pin(revision) == 0
    assert capsys.readouterr().err == (
        "slimemold sync: warning: example is defined and on the recipient list but has no entry "
        f"in {path}, so the clock cannot start it: bring agents_dir up to this commit and run "
        "plain slimemold sync\n"
    )
    assert full.sync() == 0
    assert full.pin(revision) == 0
    assert capsys.readouterr().err == ""


def test_a_pinned_sync_warns_of_an_agent_the_checkout_does_not_have_yet(
    full: Checkout, policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert full.sync() == 0
    before = full.commit()
    new = full.repo / "definitions/group/third"
    new.mkdir(parents=True)
    (new / "agent.toml").write_text('harness="codex"\nmodel="model"\neffort="high"\n')
    revision = publish(full, {LIST: list_bytes("example", "third")})
    full.git("checkout", "-q", before)
    assert not new.exists()
    capsys.readouterr()
    assert full.pin(revision) == 0
    assert "warning: third is defined and on the recipient list" in capsys.readouterr().err


@pytest.mark.parametrize("text", ["[agents", "agents = 3\n"])
def test_a_pinned_sync_installs_and_says_when_the_entries_could_not_be_read(
    full: Checkout, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    path = full.config.with_name("launch.toml")
    path.write_text(text)
    assert full.pin(publish(full, {"tasks.toml": TASKS})) == 0
    assert capsys.readouterr().err.startswith(
        "slimemold sync: warning: agents on the recipient list were not checked for an entry "
        f"in {path}: "
    )


@pytest.mark.parametrize("listed", [("example", "other"), ("example",), None])
def test_without_an_admin_list_routes_are_checked_against_the_installed_list(
    full: Checkout,
    policy: Path,
    capsys: pytest.CaptureFixture[str],
    listed: tuple[str, ...] | None,
) -> None:
    policy.write_text('pause_marker = "/var/example/paused"')
    files = {"tasks.toml": TASKS}
    if listed is not None:
        files[LIST] = list_bytes(*listed)
    accepted = listed == ("example", "other")
    assert full.pin(publish(full, files)) == (0 if accepted else 1)
    refusals: dict[tuple[str, ...] | None, str] = {
        ("example",): f"missing from clock_recipients in {LIST}",
        None: f"{LIST}: missing, and the administrator's policy has no list",
    }
    assert refusals.get(listed, "") in capsys.readouterr().err
    assert full.config.with_name("tasks.toml").exists() == accepted


def test_pinned_sync_installs_and_validates_standards_config(
    checkout: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.source("standards.toml", b'command = ["relative/check"]\n')
    bad = checkout.commit()
    assert checkout.pin(bad) == 1
    assert "standards.toml" in capsys.readouterr().err
    assert not checkout.config.with_name("standards.toml").exists()

    checkout.source("standards.toml", STANDARDS)
    good = checkout.commit()
    assert checkout.pin(good) == 0
    assert "standards.toml: installed, new" in capsys.readouterr().out
    installed = checkout.config.with_name("standards.toml")
    assert installed.is_symlink()
    assert installed.read_bytes() == STANDARDS


def test_pinned_sync_validates_attached_idle_exclusion_command(
    checkout: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    for bad in (
        b'idle_hours = 24\nexclusion_command = ["relative/check", "{session}"]\n',
        b'idle_hours = 24\nexclusion_command = ["/opt/example/check"]\n',
        b'idle_hours = 24\nexclusion_command = ["/opt/example/check", "{session}", "{session}"]\n',
        b'idle_hours = 24\nexclusion_command = "/opt/example/check {session}"\n',
    ):
        checkout.source(attached_idle.CONFIG, bad)
        assert checkout.pin(checkout.commit()) == 1
        assert attached_idle.CONFIG in capsys.readouterr().err
        assert not checkout.config.with_name(attached_idle.CONFIG).exists()

    valid = b'idle_hours = 24\nexclusion_command = ["/opt/example/check-excluded", "--check", "{session}", "--json"]\n'
    checkout.source(attached_idle.CONFIG, valid)
    assert checkout.pin(checkout.commit()) == 0
    assert "attached-idle.toml: installed, new" in capsys.readouterr().out
    installed = checkout.config.with_name(attached_idle.CONFIG)
    assert installed.is_symlink()
    assert attached_idle.load_settings(installed) == attached_idle.Settings(
        24, ("/opt/example/check-excluded", "--check", "{session}", "--json")
    )


FIVE_NEW_NAMES = (
    leftover_alerts.CONFIG,
    leftover_coverage.CONFIG,
    reviewed_merges.CONFIG,
    waiting.CONFIG,
    poll_idle.CONFIG,
)


def test_five_clock_rule_configs_adopt_read_update_and_roll_back(
    full: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    initial = {name: SET[name] for name in FIVE_NEW_NAMES}
    updated = {name: NEXT[name] for name in FIVE_NEW_NAMES}
    config = full.config.parent

    # Unmanaged differing file refuses the batch without modifying any file.
    for name, data in initial.items():
        (config / name).write_bytes(data)
    (config / waiting.CONFIG).write_bytes(b'maintainer_names = ["Local"]\n')
    first = publish(full, initial)
    assert full.pin(first) == 1
    assert f"{waiting.CONFIG}: unmanaged file differs" in capsys.readouterr().err
    assert not (config / rule_store.STORE).exists()
    assert (config / waiting.CONFIG).read_bytes() == b'maintainer_names = ["Local"]\n'

    # Byte-identical adoption converts all five into relative links with exact runtime reads.
    (config / waiting.CONFIG).write_bytes(initial[waiting.CONFIG])
    assert full.pin(first) == 0
    assert capsys.readouterr().out == lines(dict.fromkeys(FIVE_NEW_NAMES, "installed"))
    for name in FIVE_NEW_NAMES:
        link = config / name
        assert link.is_symlink()
        assert link.readlink() == rule_store.link_target(name)
        assert link.read_bytes() == initial[name]
    assert leftover_alerts.enabled(config / leftover_alerts.CONFIG) is True
    assert leftover_alerts.enabled(config / leftover_coverage.CONFIG) is False
    assert reviewed_merges.load_label(config / reviewed_merges.CONFIG) == "Pat"
    assert waiting.names(config / waiting.CONFIG) == ("Ada", "the maintainer")
    assert poll_idle.settings(config / poll_idle.CONFIG) == 20

    # Re-pinning the same commit is a no-op; updating flips both switches and empty worker-idle.toml.
    generation = full.current.readlink()
    assert full.pin(first) == 0
    assert capsys.readouterr().out == lines(dict.fromkeys(FIVE_NEW_NAMES, "unchanged"))
    assert full.current.readlink() == generation

    second = publish(full, updated)
    assert full.pin(second) == 0
    assert capsys.readouterr().out == lines(dict.fromkeys(FIVE_NEW_NAMES, "installed"))
    assert leftover_alerts.enabled(config / leftover_alerts.CONFIG) is False
    assert leftover_alerts.enabled(config / leftover_coverage.CONFIG) is True
    assert reviewed_merges.load_label(config / reviewed_merges.CONFIG) == "Sam"
    assert waiting.names(config / waiting.CONFIG) == ("Sam",)
    assert poll_idle.settings(config / poll_idle.CONFIG) == 15

    # Rollback to handwritten files: remove from rules/, copy to regular files, unlink, forget, restore.
    for name in FIVE_NEW_NAMES:
        (full.repo / "rules" / name).unlink()
    dropped = full.commit()
    backups = {name: (config / name).read_bytes() for name in FIVE_NEW_NAMES}
    for name in FIVE_NEW_NAMES:
        (config / name).unlink()
    assert full.pin(dropped) == 0
    assert capsys.readouterr().out == lines(
        dict.fromkeys(FIVE_NEW_NAMES, "forgotten (removed by hand, absent from commit)")
    )
    manifest = json.loads((full.current / rules.MANIFEST).read_bytes())
    assert manifest["files"] == {}
    for name, raw in backups.items():
        (config / name).write_bytes(raw)
        assert not (config / name).is_symlink()
    assert leftover_alerts.enabled(config / leftover_alerts.CONFIG) is False
    assert leftover_alerts.enabled(config / leftover_coverage.CONFIG) is True
    assert reviewed_merges.load_label(config / reviewed_merges.CONFIG) == "Sam"
    assert waiting.names(config / waiting.CONFIG) == ("Sam",)
    assert poll_idle.settings(config / poll_idle.CONFIG) == 15
