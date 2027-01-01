import os
import subprocess
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold.runtime import launch_records, leftover_sessions
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.self_exit import Process
from slimemold.sessions import launch_retention

START = 1_800_000_000
BEFORE = START + 10_000
OLD = BEFORE - 1
SERVER = Kind.CODEX_SERVER
TERMINAL = Kind.CODEX_TERMINAL
CODEX_ID = "a0000001"


def process(start: int = START, parent: int = 1) -> Process:
    return Process(parent, datetime.fromtimestamp(start, UTC), "fixture")


def fixture_pid(number: int) -> int:
    return 2_000_000_000 + number * 4


def record(  # noqa: PLR0913
    directory: Path,
    number: int,
    kind: Kind = Kind.PI,
    *,
    ended: int | None = OLD,
    launch_id: str | None = None,
    agent: str = "fixture",
) -> Path:
    owner = fixture_pid(number)
    child = owner if kind in (Kind.PI, Kind.ANTIGRAVITY) else owner + 1
    ids = {owner: process()}
    if child != owner:
        ids[child] = process(parent=owner)
    token = launch_id or (CODEX_ID if kind.harness == "codex" else f"{number:032x}")
    launch = launch_records.Launch(agent, token, directory)
    item = launch_records.Member(kind, f"{number:032x}", owner, child)
    launch_records.started(launch, item, ids)
    if ended is not None:
        launch_records.ended(launch, item, ended)
    return launch.file(item)


def evidence(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.iterdir()}


def original(paths: Iterable[Path]) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in paths}


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> dict[int, Process]:
    observed = {os.getpid(): process()}
    monkeypatch.setattr(launch_retention, "processes", lambda: observed)
    return observed


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    return tmp_path / "clock" / "launches"


def test_pruning_is_driven_by_expired_end_markers_and_exact_pid_generations(
    directory: Path, table: dict[int, Process]
) -> None:
    record(directory, 1)
    record(directory, 2, Kind.CLAUDE)
    table[fixture_pid(2)] = process(START + 1)
    protected = [
        record(directory, 3, ended=BEFORE),
        record(directory, 4, ended=BEFORE + 1),
        record(directory, 5, ended=None),
        record(directory, 6, Kind.CLAUDE),
        record(directory, 7, Kind.CLAUDE),
    ]
    table[fixture_pid(6)] = process()
    table[fixture_pid(7) + 1] = process(parent=fixture_pid(7))
    remaining = original(protected)
    launch_retention.prune(directory, BEFORE)
    assert evidence(directory) == remaining


def test_a_complete_expired_codex_pair_is_pruned_as_one_launch(
    directory: Path, table: dict[int, Process], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launch_retention, "PRUNE_LAUNCHES", 1)
    record(directory, 1, SERVER)
    record(directory, 2, TERMINAL)
    protected = original([record(directory, 3, ended=None)])
    launch_retention.prune(directory, BEFORE)
    assert evidence(directory) == protected


@pytest.mark.parametrize(
    ("launch", "modified", "kept"),
    [
        ("ended", OLD, False),
        ("open", OLD, True),
        ("missing", OLD, False),
        ("missing", BEFORE, True),
    ],
    ids=["expired-launch", "open-launch", "old-orphan", "recent-orphan"],
)
def test_start_note_pruning_shares_launch_retention(
    directory: Path, table: dict[int, Process], launch: str, modified: int, kept: bool
) -> None:
    attempt = "a" * 32
    agent = f"spore-{attempt}"
    directory.parent.mkdir()
    if launch != "missing":
        record(directory, 1, ended=OLD if launch == "ended" else None, agent=agent)
    launch_records.note_process_list_error(
        directory.parent, agent, subprocess.TimeoutExpired("/bin/ps", 3)
    )
    note = directory.parent / "spore-start-notes" / f"{attempt}.txt"
    os.utime(note, (modified, modified))
    foreign = note.with_name("unrelated.txt")
    foreign.write_text("fixture")
    os.utime(foreign, (OLD, OLD))

    launch_retention.prune(directory, BEFORE)
    assert note.is_file() == kept
    assert foreign.read_text() == "fixture"


def test_broken_note_directory_does_not_prevent_launch_pruning(
    directory: Path, table: dict[int, Process]
) -> None:
    launch = record(directory, 1)
    (directory.parent / "spore-start-notes").write_text("fixture")
    with pytest.raises(NotADirectoryError):
        launch_retention.prune(directory, BEFORE)
    assert not launch.exists()


def child_log(directory: Path, name: str, modified: int = OLD) -> Path:
    path = directory.parent / "child-runs" / name
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text("{}\n")
    os.utime(path, (modified, modified))
    return path


def test_child_run_logs_are_pruned_by_age_unless_their_launch_may_be_live(
    directory: Path, table: dict[int, Process]
) -> None:
    for number in (1, 2, 3):
        record(directory, number, ended=None)
    table[fixture_pid(1)] = process()
    damaged = directory / f"fixture.{3:032x}.pi.{3:032x}.json"
    damaged.write_text("{")
    kept = [
        child_log(directory, f"fixture.{1:032x}.jsonl"),
        child_log(directory, f"fixture.{3:032x}.jsonl"),
        child_log(directory, f"fixture.{4:032x}.jsonl", BEFORE),
        child_log(directory, "notes.txt"),
    ]
    child_log(directory, f"fixture.{2:032x}.jsonl")
    child_log(directory, f"fixture.{5:032x}.jsonl")
    remaining = original(kept)
    logs = directory.parent / "child-runs"
    launch_retention.prune_child_runs(logs, directory, BEFORE)
    assert evidence(logs) == remaining


def test_child_run_pruning_is_bounded_and_refuses_links(
    directory: Path, table: dict[int, Process], monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = directory.parent / "child-runs"
    launch_retention.prune_child_runs(logs, directory, BEFORE)
    monkeypatch.setattr(launch_retention, "PRUNE_LOGS", 1)
    target = child_log(directory, "target")
    link = logs / f"fixture.{1:032x}.jsonl"
    link.symlink_to(target)
    os.utime(link, (OLD, OLD), follow_symlinks=False)
    for number in (2, 3):
        child_log(directory, f"fixture.{number:032x}.jsonl")
    left = []
    for _ in range(3):
        launch_retention.prune_child_runs(logs, directory, BEFORE)
        left.append(len(list(logs.iterdir())))
    assert left == [3, 2, 2]
    assert link.is_symlink() and target.exists()

    moved = logs.rename(logs.with_name("moved"))
    logs.symlink_to(moved)
    with pytest.raises(ValueError, match="not private"):
        launch_retention.prune_child_runs(logs, directory, BEFORE)


def test_an_interrupted_pair_unlink_leaves_the_other_record_intact(
    directory: Path, table: dict[int, Process], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = original([record(directory, 1, SERVER), record(directory, 2, TERMINAL)])
    unlink: Callable[[Path], None] = Path.unlink
    remaining: dict[str, bytes] = {}

    def interrupted(path: Path) -> None:
        if remaining:
            raise PermissionError("fixture unlink refused")
        remaining.update({name: data for name, data in before.items() if name != path.name})
        unlink(path)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "unlink", interrupted)
        with pytest.raises(PermissionError, match="fixture unlink refused"):
            launch_retention.prune(directory, BEFORE)
    assert len(remaining) == 1
    assert evidence(directory) == remaining
    launch_retention.prune(directory, BEFORE)
    assert evidence(directory) == remaining


@pytest.mark.parametrize("reason", ["live", "open", "recent", "unreadable", "ambiguous", "missing"])
def test_a_codex_launch_with_uncertain_or_live_members_is_kept(
    directory: Path, table: dict[int, Process], reason: str
) -> None:
    record(directory, 1, SERVER)
    if reason != "missing":
        ended = None if reason == "open" else BEFORE if reason == "recent" else OLD
        terminal = record(directory, 2, TERMINAL, ended=ended)
        if reason == "live":
            table[fixture_pid(2) + 1] = process(parent=fixture_pid(2))
        elif reason == "unreadable":
            terminal.write_text("{")
        elif reason == "ambiguous":
            record(directory, 3, SERVER)
    before = evidence(directory)
    launch_retention.prune(directory, BEFORE)
    assert evidence(directory) == before


def test_unsafe_record_files_and_unknown_entries_are_retained(
    directory: Path, table: dict[int, Process], tmp_path: Path
) -> None:
    record(directory, 1)
    linked = record(directory, 2)
    symlink = record(directory, 3)
    broad = record(directory, 4)
    broad.chmod(0o644)
    held = tmp_path / "outside.json"
    os.link(linked, held)
    target = tmp_path / "symlink-target.json"
    symlink.rename(target)
    symlink.symlink_to(target)
    unknown = directory / "other.json"
    unknown.write_text("{}")
    remaining = original([linked, symlink, broad, unknown])
    launch_retention.prune(directory, BEFORE)
    assert evidence(directory) == remaining
    assert (symlink.readlink(), held.read_bytes(), target.read_bytes()) == (
        target,
        remaining[linked.name],
        remaining[symlink.name],
    )


@pytest.mark.parametrize("replace", [False, True])
def test_changed_record_during_process_observation_is_kept(
    directory: Path, table: dict[int, Process], monkeypatch: pytest.MonkeyPatch, replace: bool
) -> None:
    path = record(directory, 1)
    saved = path.read_bytes()

    def changed() -> dict[int, Process]:
        if replace:
            other = path.with_suffix(".tmp")
            other.write_bytes(saved)
            other.chmod(0o600)
            other.replace(path)
        else:
            path.write_bytes(saved + b"\n")
        return table

    monkeypatch.setattr(launch_retention, "processes", changed)
    launch_retention.prune(directory, BEFORE)
    assert evidence(directory) == {path.name: saved if replace else saved + b"\n"}


def test_new_codex_member_during_observation_keeps_the_whole_launch(
    directory: Path, table: dict[int, Process], monkeypatch: pytest.MonkeyPatch
) -> None:
    protected = original([record(directory, 1, SERVER), record(directory, 2, TERMINAL)])

    def changed() -> dict[int, Process]:
        extra = record(directory, 3, TERMINAL, ended=None)
        protected.update(original([extra]))
        return table

    monkeypatch.setattr(launch_retention, "processes", changed)
    launch_retention.prune(directory, BEFORE)
    assert evidence(directory) == protected


def test_prune_rechecks_each_candidate_even_after_an_earlier_unlink(
    directory: Path, table: dict[int, Process], monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = {record(directory, 1), record(directory, 2)}
    unlink: Callable[[Path], None] = Path.unlink
    kept: dict[str, bytes] = {}

    def change_other(path: Path) -> None:
        if not kept:
            (other,) = paths - {path}
            data = other.read_bytes() + b"\n"
            other.write_bytes(data)
            kept[other.name] = data
        unlink(path)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "unlink", change_other)
        launch_retention.prune(directory, BEFORE)
    assert len(kept) == 1
    assert evidence(directory) == kept


def test_no_process_snapshot_means_no_prune(directory: Path, table: dict[int, Process]) -> None:
    before = original([record(directory, 1)])
    table.clear()
    with pytest.raises(ValueError, match="incomplete process snapshot"):
        launch_retention.prune(directory, BEFORE)
    assert evidence(directory) == before


def test_no_deletion_from_an_incomplete_inventory(
    directory: Path, table: dict[int, Process], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launch_retention, "SCAN_LIMIT", 1)
    old = record(directory, 1)
    other = directory / "unrelated"
    other.write_text("fixture")
    before = original([old, other])
    with pytest.raises(ValueError) as failure:
        launch_retention.prune(directory, BEFORE)
    assert str(failure.value) == f"launch record limit reached: {directory} (entry limit: 1)"
    assert evidence(directory) == before


def test_bounded_passes_restore_an_over_limit_inventory(
    directory: Path, table: dict[int, Process], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launch_retention, "PRUNE_LAUNCHES", 1)
    monkeypatch.setattr(leftover_sessions, "MEMBER_LIMIT", 1)
    old = original([record(directory, 1), record(directory, 2)])
    active = record(directory, 3, ended=None)
    kept = original([active])

    with pytest.raises(ValueError, match="launch record limit reached"):
        leftover_sessions.member_files(directory)
    launch_retention.prune(directory, BEFORE)
    found = evidence(directory)
    expired_names = found.keys() & old.keys()
    assert len(expired_names) == 1
    assert found == kept | {name: old[name] for name in expired_names}

    launch_retention.prune(directory, BEFORE)
    assert set(leftover_sessions.member_files(directory)) == {active}
    assert evidence(directory) == kept


def test_expired_permanent_antigravity_launch_is_pruned_and_live_or_open_is_kept(
    directory: Path, table: dict[int, Process]
) -> None:
    record(directory, 1, Kind.ANTIGRAVITY, ended=OLD)
    protected = [
        record(directory, 2, Kind.ANTIGRAVITY, ended=None),
        record(directory, 3, Kind.ANTIGRAVITY, ended=BEFORE),
        record(directory, 4, Kind.ANTIGRAVITY, ended=OLD),
    ]
    table[fixture_pid(4)] = process()
    remaining = original(protected)
    launch_retention.prune(directory, BEFORE)
    assert evidence(directory) == remaining
