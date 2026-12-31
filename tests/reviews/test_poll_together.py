import json
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from slimemold.cli import main
from slimemold.commands import poll as _cmd_poll
from slimemold.reviews import github, poll_memory
from slimemold.reviews.github import Answered, Unreachable
from slimemold.reviews.poll import (
    READ_WORKERS,
    STEWARD,
    Pull,
    ReadDeadline,
    Repo,
    RepoMemory,
    Settings,
    Snapshot,
    survey,
)
from slimemold.reviews.poll_memory import Memory, Reader, Round, advance

SLUGS = ("o/r1", "o/r2", "o/r3", "o/r4")
PATIENCE = 20


def settings(*slugs: str) -> Settings:
    return Settings(
        dev="dev",
        review=None,
        maintainer="maintainer",
        alerts_room="room",
        reviewers={"lead": ("enki", "brigid")},
        repos=tuple(Repo(slug, "lead", (), STEWARD, ()) for slug in slugs),
    )


def asked(slug: str) -> Snapshot:
    pull = Pull(int(slug[-1]), "dev", False, "h1", "SUCCESS", "MERGEABLE", frozenset(), ())
    return Snapshot("m1", "SUCCESS", None, (pull,), ())


def reached(event: threading.Event) -> None:
    assert event.wait(PATIENCE), "the other reads never ran beside this one"


def round_of(
    read: Callable[[str], Snapshot],
    expired: Callable[[], bool] = lambda: False,
    *,
    workers: int = READ_WORKERS,
    resume: str | None = None,
) -> Round:
    memory = Memory(repos={slug: RepoMemory() for slug in SLUGS}, resume=resume)
    reader = Reader(lambda repo, _: read(repo.slug), Unreachable, expired, workers)
    return advance(settings(*SLUGS), memory, {}, reader, 1000)


def backwards() -> Callable[[str], Snapshot]:
    answered = {slug: threading.Event() for slug in SLUGS}

    def read(slug: str) -> Snapshot:
        if slug != SLUGS[-1]:
            reached(answered[SLUGS[SLUGS.index(slug) + 1]])
        answered[slug].set()
        return asked(slug)

    return read


def test_findings_keep_the_turn_order_when_answers_arrive_backwards() -> None:
    found = round_of(backwards())
    assert [(n.repo, n.to) for n in found.ready] == [
        ("o/r1", "enki"),
        ("o/r2", "brigid"),
        ("o/r3", "enki"),
        ("o/r4", "brigid"),
    ]
    assert found == round_of(asked, workers=1)


def test_preview_keeps_the_turn_order_when_answers_arrive_backwards() -> None:
    read = backwards()
    lines, _ = survey(
        settings(*SLUGS),
        lambda repo: read(repo.slug),
        Unreachable,
        lambda: False,
        workers=READ_WORKERS,
    )
    assert [(line["repo"], line["to"]) for line in lines] == [
        ("o/r1", ["enki"]),
        ("o/r2", ["brigid"]),
        ("o/r3", ["enki"]),
        ("o/r4", ["brigid"]),
    ]


def test_a_failing_and_a_slow_repository_leave_the_others_as_they_are() -> None:
    failed = threading.Event()

    def read(slug: str) -> Snapshot:
        if slug == "o/r2":
            failed.set()
            raise ValueError("unexpected answer")
        if slug == "o/r1":
            reached(failed)
        if slug == "o/r3":
            raise Unreachable("no route")
        return asked(slug)

    found = round_of(read)
    assert [(line["status"], line["repo"]) for line in found.lines] == [
        ("error", "o/r2"),
        ("unreachable", "o/r3"),
    ]
    assert [(n.repo, n.to) for n in found.ready] == [("o/r1", "enki"), ("o/r4", "brigid")]
    assert found.memory.resume is None


def test_time_that_runs_out_during_reads_resumes_at_the_first_one_missed() -> None:
    over = threading.Event()
    begun = threading.Barrier(2)
    started: list[str] = []

    def read(slug: str) -> Snapshot:
        started.append(slug)
        begun.wait(PATIENCE)
        if slug == "o/r3":
            over.set()
            raise ReadDeadline
        reached(over)
        return asked(slug)

    found = round_of(read, over.is_set, workers=2, resume="o/r2")
    assert sorted(started) == ["o/r2", "o/r3"]
    assert [n.repo for n in found.ready] == ["o/r2"]
    assert [(line["status"], line["repo"]) for line in found.lines] == [
        ("skipped", "o/r3"),
        ("skipped", "o/r4"),
        ("skipped", "o/r1"),
    ]
    assert found.memory.resume == "o/r3"


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("GH_TOKEN_O", "secret")
    path = tmp_path / "poll.toml"
    path.write_text(
        'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "alerts"\n'
        + "".join(
            f'[repo."o/r{n}"]\nlead = "lead"\nreview = "maintainer"\n'
            for n in range(1, 2 * READ_WORKERS + 1)
        )
    )
    return path


def poll(config: Path, *more: str) -> int:
    state = config.with_name("state")
    return main(["poll", *more, "--config", str(config), "--state-dir", str(state)])


@pytest.mark.parametrize("apply", [(), ("--apply",)], ids=["preview", "apply"])
def test_a_round_reads_four_repositories_at_once_and_no_more(
    config: Path, monkeypatch: pytest.MonkeyPatch, apply: tuple[str, ...]
) -> None:
    together = threading.Barrier(4)
    lock = threading.Lock()
    running, peaks = [0], [0]

    def fetch(slug: str, token: str, **_: object) -> Snapshot:
        with lock:
            running[0] += 1
            peaks.append(running[0])
        together.wait(PATIENCE)
        with lock:
            running[0] -= 1
        return Snapshot("m1", "SUCCESS", None, (), ())

    monkeypatch.setattr(_cmd_poll, "fetch", fetch)
    assert poll(config, *apply) == 0
    assert max(peaks) == 4


@pytest.mark.parametrize("apply", [(), ("--apply",)], ids=["preview", "apply"])
def test_queries_the_time_cuts_off_leave_their_repositories_for_the_next_round(
    config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    apply: tuple[str, ...],
) -> None:
    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def cut_off(body: bytes, token: str, *, timeout: float) -> bytes:
        clock[0] += 1000
        raise Unreachable("GitHub is unreachable: TimeoutError")

    monkeypatch.setattr(github, "post", cut_off)
    assert poll(config, *apply) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    skipped = [line["repo"] for line in lines if line["status"] == "skipped"]
    assert skipped == [f"o/r{n}" for n in range(1, 2 * READ_WORKERS + 1)]
    if apply:
        memory = poll_memory.load(config.with_name("state") / poll_memory.NAME)
        assert memory is not None
        assert (memory.resume, memory.unreachable_since) == ("o/r1", None)


@pytest.mark.parametrize(
    ("failure", "took", "expected"),
    [
        pytest.param(Unreachable("no route"), 5, Unreachable, id="unreachable-in-time"),
        pytest.param(Unreachable("timed out"), 10, ReadDeadline, id="cut-off"),
        pytest.param(Answered("HTTP 429"), 10, Answered, id="answered-at-the-end"),
    ],
)
def test_only_a_query_without_an_answer_is_put_down_to_the_time(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, took: int, expected: type[Exception]
) -> None:
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def post(body: bytes, token: str, *, timeout: float) -> bytes:
        clock[0] += took
        raise failure

    monkeypatch.setattr(github, "post", post)
    with pytest.raises(expected) as raised:
        _cmd_poll.send_in_time(110.0)(b"", "secret")
    assert raised.type is expected
