import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold.poll import Merge, Pull, Repo, RepoMemory, Review, Seen, Settings, Snapshot
from slimemold.poll import load_settings as load_poll
from slimemold.poll_memory import (
    OUTAGE,
    Memory,
    Notice,
    Reader,
    Round,
    advance,
    decode,
    encode,
    load,
    save,
)

CONFIG = """
dev = "dev"
review = "rev"
niels = "niels"
alerts_room = "alerts"

[reviewers]
enki = ["brigid"]
brigid = ["enki"]
lead-a = ["enki"]

[repo."o/stewards"]
owners = ["enki", "brigid"]

[repo."o/project"]
lead = "lead-a"
merged = ["rollout"]

[repo."o/guarded"]
lead = "lead-b"
review = "niels"
"""
CLAIMS = {"o/stewards": {7: "enki"}}
Views = Mapping[str, Snapshot | Exception]


class Down(Exception):
    pass


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG)
    loaded = load_poll(path)
    assert loaded is not None
    return loaded


def pull(**changes: object) -> Pull:
    base = Pull(7, "dev", False, "h1", "SUCCESS", "MERGEABLE", frozenset(), ())
    return replace(base, **changes)  # type: ignore[arg-type]


def snap(*pulls: Pull, merges: tuple[Merge, ...] = ()) -> Snapshot:
    return Snapshot("m1", "SUCCESS", None, pulls, merges)


def reader(views: Views, expired: Callable[[], bool] = lambda: False) -> Reader:
    def read(repo: Repo, since: str | None) -> Snapshot:
        view = views.get(repo.slug, snap())
        if isinstance(view, Exception):
            raise view
        return view

    return Reader(read, Down, expired)


def rounds(settings: Settings, *views: Views, now: int = 1000) -> Round:
    memory: Memory | None = None
    for view in views:
        latest = advance(settings, memory, CLAIMS, reader(view), now)
        memory = latest.memory
    return latest


def queue(found: Round) -> list[tuple[object, ...]]:
    return [(n.to, n.kind, n.repo, n.number, n.key) for n in found.memory.pending]


def test_the_first_look_remembers_what_is_true_and_tells_nobody(settings: Settings) -> None:
    red = {"o/stewards": snap(pull(checks="FAILURE")), "o/guarded": snap(pull(number=3))}
    first = rounds(settings, red)
    assert first.memory.pending == ()
    assert [(line["status"], line["repo"]) for line in first.lines] == [
        ("baseline", "o/stewards"),
        ("baseline", "o/project"),
        ("baseline", "o/guarded"),
    ]
    assert first.memory.repos["o/stewards"].pulls[7] == Seen(agent="enki", red_head="h1")
    assert rounds(settings, red, red).memory.pending == ()


def test_a_change_after_the_first_look_is_queued_for_whoever_acts(settings: Settings) -> None:
    later = {
        "o/stewards": snap(pull(head="h2")),
        "o/project": snap(merges=(Merge(4, "dev", "2026-01-02T00:00:00Z"),)),
        "o/guarded": snap(pull(number=3)),
    }
    found = rounds(settings, {"o/stewards": snap(pull(checks="FAILURE"))}, later)
    assert queue(found) == [
        ("brigid", "review", "o/stewards", 7, None),
        ("lead-a", "merged", "o/project", 4, None),
        ("rollout", "merged", "o/project", 4, None),
        (None, "niels", "o/guarded", 3, "guarded-pr-3-review"),
    ]
    assert found.memory.pending[0].trigger_id == "poll:o/stewards#7:review:h2"
    assert not found.failed


def test_what_waits_to_be_delivered_is_kept_and_not_queued_twice(settings: Settings) -> None:
    quiet = {"o/stewards": snap(pull(checks="FAILURE"))}
    red = {"o/stewards": snap(pull(head="h2", checks="FAILURE"))}
    once = rounds(settings, quiet, red)
    assert queue(once) == [("enki", "red", "o/stewards", 7, None)]
    held = replace(once.memory, repos={**once.memory.repos, "o/stewards": RepoMemory()})
    again = advance(settings, held, CLAIMS, reader(red), 1000)
    assert queue(again) == [("enki", "red", "o/stewards", 7, None)]


def test_a_finding_nobody_can_be_told_is_printed(settings: Settings) -> None:
    stray = {"o/stewards": snap(pull(number=9))}
    found = rounds(settings, {}, stray)
    assert found.memory.pending == ()
    assert [(line["status"], line["kind"], line["number"]) for line in found.lines] == [
        ("noted", "unclaimed", 9)
    ]


def test_a_repo_that_did_not_fit_is_read_first_next_time(settings: Settings) -> None:
    first = rounds(settings, {})
    asked: list[str] = []

    def out_of_time() -> bool:
        return len(asked) >= 1

    def read(repo: Repo, since: str | None) -> Snapshot:
        asked.append(repo.slug)
        return snap()

    cut = advance(settings, first.memory, CLAIMS, Reader(read, Down, out_of_time), 1000)
    assert asked == ["o/stewards"]
    assert cut.memory.resume == "o/project"
    assert [line["status"] for line in cut.lines] == ["skipped", "skipped"]
    advance(settings, cut.memory, CLAIMS, Reader(read, Down, lambda: False), 1000)
    assert asked == ["o/stewards", "o/project", "o/guarded", "o/stewards"]


def test_the_reader_is_asked_for_merges_since_the_last_one_remembered(settings: Settings) -> None:
    merged = {"o/project": snap(merges=(Merge(4, "dev", "2026-01-02T00:00:00Z"),))}
    first = rounds(settings, merged)
    since: dict[str, str | None] = {}

    def read(repo: Repo, after: str | None) -> Snapshot:
        since[repo.slug] = after
        return snap()

    advance(settings, first.memory, CLAIMS, Reader(read, Down, lambda: False), 1000)
    assert since == {"o/stewards": "", "o/project": "2026-01-02T00:00:00Z", "o/guarded": ""}
    first_look: list[str | None] = []

    def look(repo: Repo, after: str | None) -> Snapshot:
        first_look.append(after)
        return snap()

    advance(settings, None, CLAIMS, Reader(look, Down, lambda: False), 1000)
    assert first_look == [None, None, None]


def test_a_repo_with_an_unexpected_answer_fails_the_round_and_keeps_its_memory(
    settings: Settings,
) -> None:
    first = rounds(settings, {"o/stewards": snap(pull())})
    odd: Views = {
        "o/stewards": ValueError("unexpected answer"),
        "o/project": snap(pull(number=5)),
    }
    found = advance(settings, first.memory, CLAIMS, reader(odd), 1000)
    assert found.failed
    assert found.memory.repos["o/stewards"] == first.memory.repos["o/stewards"]
    assert queue(found) == [("enki", "review", "o/project", 5, None)]


def test_a_list_that_was_cut_short_is_reported(settings: Settings) -> None:
    cut = {"o/project": replace(snap(), merges_cut=True)}
    lines = rounds(settings, {}, cut).lines
    assert lines == (
        {
            "event": "poll",
            "status": "incomplete",
            "repo": "o/project",
            "more_open": False,
            "more_merged": True,
            "unread": [],
        },
    )


def test_a_repo_taken_out_of_the_config_is_forgotten(settings: Settings) -> None:
    first = rounds(settings, {})
    fewer = replace(settings, repos=settings.repos[:1])
    assert set(advance(fewer, first.memory, CLAIMS, reader({}), 1000).memory.repos) == {
        "o/stewards"
    }


def test_an_hour_without_github_is_reported_once(settings: Settings) -> None:
    down: Views = {repo.slug: Down("no route") for repo in settings.repos}
    memory = rounds(settings, {}).memory
    told = []
    for now in (1000, 1000 + OUTAGE - 1, 1000 + OUTAGE, 1000 + 2 * OUTAGE):
        memory = advance(settings, memory, CLAIMS, reader(down), now).memory
        told.append([(n.to, n.kind, n.key) for n in memory.pending])
    alert = (None, "unreachable", "slimemold-poll-unreachable-1000")
    assert told == [[], [], [alert], [alert]]
    delivered = replace(memory, pending=())
    assert advance(settings, delivered, CLAIMS, reader(down), 9000).memory.pending == ()
    back = advance(settings, memory, CLAIMS, reader({}), 9000).memory
    assert (back.unreachable_since, back.outage_told) == (None, False)


def test_one_repo_answering_is_not_an_outage(settings: Settings) -> None:
    partly: Views = {"o/stewards": Down("no route")}
    memory = rounds(settings, {}).memory
    later = advance(settings, memory, CLAIMS, reader(partly), 1000 + 2 * OUTAGE)
    assert later.memory.unreachable_since is None
    assert [line["status"] for line in later.lines] == ["unreachable"]


def test_memory_survives_the_file(tmp_path: Path, settings: Settings) -> None:
    asked = pull(
        requested=frozenset({"niels"}),
        mergeable="CONFLICTING",
        reviews=(Review("rev", "CHANGES_REQUESTED", "h2"),),
        head="h2",
    )
    found = rounds(settings, {"o/stewards": snap(pull())}, {"o/stewards": snap(asked)})
    assert [n.kind for n in found.memory.pending] == ["changes", "conflict"]
    assert found.memory.repos["o/stewards"].pulls[7].answered == ("rev:h2",)
    path = tmp_path / "state" / "poll.json"
    assert load(path) is None
    save(path, found.memory)
    assert load(path) == found.memory


def changed(change: Callable[[dict[str, object]], None]) -> str:
    pending = (Notice("enki", "red", "o/stewards", 7, "h1"),)
    data = encode(Memory({"o/stewards": RepoMemory(pulls={7: Seen()})}, {"enki": 1}, pending))
    change(data)
    return json.dumps(data)


def at(data: dict[str, object], *keys: object) -> dict[str, object]:
    found: object = data
    for key in keys:
        found = found[key]  # type: ignore[index]
    assert isinstance(found, dict)
    return found


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data.update(version=2),
        lambda data: data.update(later="x"),
        lambda data: data.update(turns={"enki": "1"}),
        lambda data: data.update(resume=3),
        lambda data: data.update(pending=[{"to": "enki"}]),
        lambda data: at(data, "pending", 0).update(tries="1"),
        lambda data: at(data, "repos", "o/stewards").update(merged_at=None),
        lambda data: at(data, "repos", "o/stewards", "pulls", "7").update(conflicted=1),
        lambda data: at(data, "repos", "o/stewards", "pulls", "7").update(answered=[1]),
        lambda data: at(data, "repos", "o/stewards", "pulls").update(x={}),
    ],
)
def test_memory_that_cannot_be_read_is_refused_and_left_alone(
    tmp_path: Path, change: Callable[[dict[str, object]], None]
) -> None:
    path = tmp_path / "poll.json"
    path.write_text(changed(change))
    before = path.read_text()
    with pytest.raises(ValueError, match="unreadable poll memory; nothing sent"):
        load(path)
    assert path.read_text() == before


def test_memory_written_before_a_field_existed_still_loads() -> None:
    def older(data: dict[str, object]) -> None:
        del at(data, "repos", "o/stewards", "pulls", "7")["unclaimed"]
        del data["outage_told"]

    assert decode(json.loads(changed(older))) == decode(json.loads(changed(lambda data: None)))


def test_memory_that_is_not_json_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "poll.json"
    path.write_text("{")
    with pytest.raises(ValueError, match="unreadable poll memory"):
        load(path)
