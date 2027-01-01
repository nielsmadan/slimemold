import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold.commands import common as _common
from slimemold.commands.poll_rounds import deliver_poll
from slimemold.reviews import poll_memory, poll_worker, poll_worker_send
from slimemold.reviews.poll import (
    Pull,
    Repo,
    RepoMemory,
    Seen,
    Settings,
    Snapshot,
    load_settings,
)
from slimemold.reviews.poll_memory import Memory, Notice, Reader, advance, told
from slimemold.runtime.events import Sink
from slimemold.scheduler.clock_io import Services

CONFIG = """
dev = "dev"
review = "rev"
maintainer = "maintainer"
alerts_room = "alerts"

[reviewers]
alder = ["birch"]
birch = ["alder"]
lead-a = ["alder"]
lead-b = ["alder"]
lead-c = ["alder"]

[repo."o/project"]
lead = "lead-a"

[repo."o/shared"]
owners = ["alder", "birch"]
"""

HEAD_1 = "1" * 40
HEAD_2 = "2" * 40
HEAD_0 = "0" * 40

PREVIOUS_MEMORY_KEYS = {
    "version",
    "repos",
    "turns",
    "pending",
    "resume",
    "unreachable_since",
    "outage_told",
    "faults",
}
PREVIOUS_REPO_KEYS = {"red_main", "merged_at", "pulls", "red_main_told"}
PREVIOUS_SEEN_KEYS = {
    "agent",
    "reviewer",
    "review_head",
    "red_head",
    "conflicted",
    "answered",
    "maintainer_head",
    "maintainer_rounds",
    "maintainer_involved",
    "maintainer_asked",
    "maintainer_renewed",
    "unclaimed",
}


class Down(Exception):
    pass


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG)
    loaded = load_settings(path)
    assert loaded is not None
    return loaded


def handed_to(settings: Settings, lead: str) -> Settings:
    return replace(
        settings,
        repos=tuple(replace(r, lead=lead) if r.slug == "o/project" else r for r in settings.repos),
    )


def snap(*pulls: Pull, truncated: bool = False) -> Snapshot:
    return Snapshot(HEAD_0, "SUCCESS", None, pulls, (), truncated=truncated)


def pr(
    number: int = 7,
    head: str = HEAD_1,
    checks: str | None = "FAILURE",
    mergeable: str = "MERGEABLE",
    *,
    complete: bool = True,
) -> Pull:
    return Pull(
        number=number,
        author="dev",
        draft=False,
        head=head,
        checks=checks,
        mergeable=mergeable,
        requested=frozenset(),
        reviews=(),
        complete=complete,
    )


def step(
    settings: Settings,
    memory: Memory | None,
    views: dict[str, Snapshot],
    claims: dict[str, dict[int, str | None]] | None = None,
    now: int = 1000,
) -> poll_memory.Round:
    def read(repo: Repo, _since: str | None) -> Snapshot:
        return views.get(repo.slug, snap())

    return advance(settings, memory, claims or {}, Reader(read, Down, lambda: False), now)


def mark_delivered(memory: Memory, notices: Sequence[Notice]) -> Memory:
    kept = memory
    for notice in notices:
        kept = told(kept, notice)
    return replace(kept, pending=tuple(n for n in kept.pending if n not in notices))


def run_and_deliver(
    settings: Settings,
    memory: Memory | None,
    views: dict[str, Snapshot],
    claims: dict[str, dict[int, str | None]] | None = None,
) -> tuple[poll_memory.Round, Memory]:
    found = step(settings, memory, views, claims)
    return found, mark_delivered(found.memory, found.ready)


def test_delivered_red_reaches_new_lead_once_without_repeating_old_lead(
    settings: Settings,
) -> None:
    green = {"o/project": snap(pr(checks="SUCCESS"))}
    red = {"o/project": snap(pr(checks="FAILURE"))}
    _, base = run_and_deliver(settings, None, green)

    first, after_a = run_and_deliver(settings, base, red)
    assert [(n.to, n.kind, n.mark) for n in first.ready] == [("lead-a", "red", HEAD_1)]

    same, after_same = run_and_deliver(settings, after_a, red)
    assert [n for n in same.ready if n.kind == "red"] == []

    # Flaky green -> red on the same head does not re-notify the same lead.
    _, after_green = run_and_deliver(settings, after_same, green)
    flaky, after_flaky = run_and_deliver(settings, after_green, red)
    assert [n for n in flaky.ready if n.kind == "red"] == []

    moved_b = handed_to(settings, "lead-b")
    to_b, after_b = run_and_deliver(moved_b, after_flaky, red)
    assert [(n.to, n.kind, n.mark) for n in to_b.ready if n.kind == "red"] == [
        ("lead-b", "red", HEAD_1)
    ]

    repeat_b, after_b2 = run_and_deliver(moved_b, after_b, red)
    assert [n for n in repeat_b.ready if n.kind == "red"] == []

    # Switching back to lead-a does not re-notify lead-a on the same failing head.
    back_a, _ = run_and_deliver(settings, after_b2, red)
    assert [n for n in back_a.ready if n.kind == "red"] == []


def test_red_on_new_head_notifies_current_lead_and_replaces_old_head(
    settings: Settings,
) -> None:
    green = {"o/project": snap(pr(head=HEAD_1, checks="SUCCESS"))}
    red_1 = {"o/project": snap(pr(head=HEAD_1, checks="FAILURE"))}
    red_2 = {"o/project": snap(pr(head=HEAD_2, checks="FAILURE"))}

    _, base = run_and_deliver(settings, None, green)
    _, after_a = run_and_deliver(settings, base, red_1)
    moved_b = handed_to(settings, "lead-b")
    _, after_b = run_and_deliver(moved_b, after_a, red_1)

    next_head, after_h2 = run_and_deliver(moved_b, after_b, red_2)
    assert [(n.to, n.kind, n.mark) for n in next_head.ready if n.kind == "red"] == [
        ("lead-b", "red", HEAD_2)
    ]
    assert after_h2.repos["o/project"].red_told == {7: (HEAD_2, frozenset({"lead-b"}))}


def test_delivered_conflict_reaches_new_lead_once_and_clears_when_mergeable(
    settings: Settings,
) -> None:
    clean = {"o/project": snap(pr(checks="PENDING", mergeable="MERGEABLE"))}
    conflicting = {"o/project": snap(pr(checks="PENDING", mergeable="CONFLICTING"))}
    conflicting_h2 = {"o/project": snap(pr(head=HEAD_2, checks="PENDING", mergeable="CONFLICTING"))}
    unknown = {"o/project": snap(pr(head=HEAD_2, checks="PENDING", mergeable="UNKNOWN"))}

    _, base = run_and_deliver(settings, None, clean)
    first, after_a = run_and_deliver(settings, base, conflicting)
    assert [(n.to, n.kind) for n in first.ready if n.kind == "conflict"] == [("lead-a", "conflict")]

    # Moving head while still conflicting does not re-notify lead-a.
    same_h2, after_h2 = run_and_deliver(settings, after_a, conflicting_h2)
    assert [n for n in same_h2.ready if n.kind == "conflict"] == []

    # UNKNOWN preserves both conflicted and conflict_told.
    unclear, after_unknown = run_and_deliver(settings, after_h2, unknown)
    assert [n for n in unclear.ready if n.kind == "conflict"] == []
    assert after_unknown.repos["o/project"].pulls[7].conflicted is True
    assert after_unknown.repos["o/project"].conflict_told == {7: frozenset({"lead-a"})}

    moved_b = handed_to(settings, "lead-b")
    to_b, after_b = run_and_deliver(moved_b, after_unknown, conflicting_h2)
    assert [(n.to, n.kind, n.mark) for n in to_b.ready if n.kind == "conflict"] == [
        ("lead-b", "conflict", HEAD_2)
    ]

    repeat_b, after_b2 = run_and_deliver(moved_b, after_b, conflicting_h2)
    assert [n for n in repeat_b.ready if n.kind == "conflict"] == []

    back_a, after_back = run_and_deliver(settings, after_b2, conflicting_h2)
    assert [n for n in back_a.ready if n.kind == "conflict"] == []

    # MERGEABLE clears both conflicted and conflict_told; a new conflict notifies again.
    _, after_clean = run_and_deliver(settings, after_back, clean)
    assert after_clean.repos["o/project"].pulls[7].conflicted is False
    assert after_clean.repos["o/project"].conflict_told == {}
    reopened, _ = run_and_deliver(settings, after_clean, conflicting)
    assert [(n.to, n.kind) for n in reopened.ready if n.kind == "conflict"] == [
        ("lead-a", "conflict")
    ]


def test_baseline_records_initial_lead_and_notifies_next_lead(
    settings: Settings, tmp_path: Path
) -> None:
    both = {"o/project": snap(pr(checks="FAILURE", mergeable="CONFLICTING"))}
    first, base = run_and_deliver(settings, None, both)
    assert first.ready == ()

    memory_path = tmp_path / poll_memory.NAME
    poll_memory.save(memory_path, base)
    loaded = poll_memory.load(memory_path)
    assert loaded is not None
    assert loaded.repos["o/project"].red_told == {7: (HEAD_1, frozenset({"lead-a"}))}
    assert loaded.repos["o/project"].conflict_told == {7: frozenset({"lead-a"})}

    same, after_same = run_and_deliver(settings, loaded, both)
    assert same.ready == ()

    moved_b = handed_to(settings, "lead-b")
    to_b, _ = run_and_deliver(moved_b, after_same, both)
    assert sorted((n.to, n.kind) for n in to_b.ready) == [
        ("lead-b", "conflict"),
        ("lead-b", "red"),
    ]


def test_upgrade_from_legacy_poll_json_does_not_alert_storm_existing_lead(
    settings: Settings, tmp_path: Path
) -> None:
    memory_path = tmp_path / poll_memory.NAME
    legacy = {
        "version": 1,
        "repos": {
            "o/project": {
                "red_main": None,
                "merged_at": "",
                "pulls": {
                    "7": {
                        "agent": None,
                        "reviewer": None,
                        "review_head": None,
                        "red_head": HEAD_1,
                        "conflicted": True,
                        "answered": [],
                        "maintainer_head": None,
                        "maintainer_rounds": 0,
                        "maintainer_involved": False,
                        "maintainer_asked": False,
                        "maintainer_renewed": False,
                        "unclaimed": 0,
                    }
                },
                "red_main_told": [],
            }
        },
        "turns": {},
        "pending": [],
        "resume": None,
        "unreachable_since": None,
        "outage_told": False,
        "faults": {},
    }
    memory_path.write_text(json.dumps(legacy), encoding="utf-8")
    assert not memory_path.with_name(poll_memory.TOLD_NAME).exists()

    both = {"o/project": snap(pr(checks="FAILURE", mergeable="CONFLICTING"))}
    loaded = poll_memory.load(memory_path)
    upgraded, after_upgrade = run_and_deliver(settings, loaded, both)
    assert upgraded.ready == ()
    poll_memory.save(memory_path, after_upgrade)
    assert memory_path.with_name(poll_memory.TOLD_NAME).exists()

    moved_b = handed_to(settings, "lead-b")
    to_b, after_b = run_and_deliver(moved_b, poll_memory.load(memory_path), both)
    assert sorted((n.to, n.kind) for n in to_b.ready) == [
        ("lead-b", "conflict"),
        ("lead-b", "red"),
    ]

    back_a, _ = run_and_deliver(settings, after_b, both)
    assert back_a.ready == ()


def test_pending_legacy_notice_is_not_backfilled_and_reaches_new_lead(
    settings: Settings,
) -> None:
    pending_red = Notice("lead-a", "red", "o/project", 7, HEAD_1, tries=1)
    pending_conflict = Notice("lead-a", "conflict", "o/project", 7, HEAD_1, tries=1)
    legacy = Memory(
        repos={
            "o/project": RepoMemory(pulls={7: Seen(red_head=HEAD_1, conflicted=True)}),
        },
        pending=(pending_red, pending_conflict),
    )
    both = {"o/project": snap(pr(checks="FAILURE", mergeable="CONFLICTING"))}

    # Even with an older head pending after HEAD_1, HEAD_1 is still recognized as pending.
    multi_head = replace(
        legacy,
        pending=(
            pending_red,
            Notice("lead-a", "red", "o/project", 7, HEAD_0, tries=1),
            pending_conflict,
        ),
    )
    retried_multi = step(settings, multi_head, both)
    assert retried_multi.memory.repos["o/project"].red_told == {}
    assert retried_multi.memory.repos["o/project"].conflict_told == {}

    # Unchanged lead retries the pending notices without backfilling.
    retried = step(settings, legacy, both)
    assert sorted((n.to, n.kind) for n in retried.ready) == [
        ("lead-a", "conflict"),
        ("lead-a", "red"),
    ]
    assert retried.memory.repos["o/project"].red_told == {}
    assert retried.memory.repos["o/project"].conflict_told == {}

    # Lead change withdraws lead-a's undelivered notices, then notifies lead-b on the next run.
    moved_b = handed_to(settings, "lead-b")
    withdrawn = step(moved_b, retried.memory, both)
    assert withdrawn.memory.pending == ()
    assert withdrawn.memory.repos["o/project"].pulls[7].red_head is None
    assert withdrawn.memory.repos["o/project"].pulls[7].conflicted is False

    to_b = step(moved_b, withdrawn.memory, both)
    assert sorted((n.to, n.kind) for n in to_b.ready) == [
        ("lead-b", "conflict"),
        ("lead-b", "red"),
    ]


def test_withdrawing_second_lead_pending_notice_preserves_first_lead_delivery(
    settings: Settings,
) -> None:
    both = {"o/project": snap(pr(checks="FAILURE", mergeable="CONFLICTING"))}
    _, base = run_and_deliver(settings, None, {"o/project": snap(pr(checks="SUCCESS"))})
    _, after_a = run_and_deliver(settings, base, both)

    moved_b = handed_to(settings, "lead-b")
    queued_b = step(moved_b, after_a, both)
    assert sorted((n.to, n.kind) for n in queued_b.ready) == [
        ("lead-b", "conflict"),
        ("lead-b", "red"),
    ]

    moved_c = handed_to(settings, "lead-c")
    switched_c = step(moved_c, queued_b.memory, both)
    assert sorted((n.to, n.kind) for n in switched_c.ready) == [
        ("lead-c", "conflict"),
        ("lead-c", "red"),
    ]
    assert switched_c.memory.repos["o/project"].pulls[7].red_head == HEAD_1
    assert switched_c.memory.repos["o/project"].pulls[7].conflicted is True
    assert switched_c.memory.repos["o/project"].red_told == {7: (HEAD_1, frozenset({"lead-a"}))}
    assert switched_c.memory.repos["o/project"].conflict_told == {7: frozenset({"lead-a"})}

    delivered_c = mark_delivered(switched_c.memory, switched_c.ready)
    back_a, _ = run_and_deliver(settings, delivered_c, both)
    assert back_a.ready == ()


def test_written_pending_notice_for_old_lead_waits_for_receipt_before_new_lead(
    settings: Settings,
) -> None:
    red = {"o/project": snap(pr(checks="FAILURE"))}
    _, base = run_and_deliver(settings, None, {"o/project": snap(pr(checks="SUCCESS"))})
    queued_a = step(settings, base, red)
    written_a = replace(queued_a.ready[0], message="cb_1")
    awaiting = replace(queued_a.memory, pending=(written_a,))

    moved_b = handed_to(settings, "lead-b")
    held = step(moved_b, awaiting, red)
    assert held.memory.pending == (written_a,)
    assert held.ready == ()

    settled = mark_delivered(held.memory, (written_a,))
    to_b, after_b = run_and_deliver(moved_b, settled, red)
    assert [(n.to, n.kind) for n in to_b.ready] == [("lead-b", "red")]
    assert after_b.repos["o/project"].red_told == {7: (HEAD_1, frozenset({"lead-a", "lead-b"}))}


def test_cancelled_red_reaches_new_lead_once(settings: Settings) -> None:
    cancelled = {"o/project": snap(pr(checks="CANCELLED"))}
    _, base = run_and_deliver(settings, None, {"o/project": snap(pr(checks="SUCCESS"))})
    pending_cancel, after_first = run_and_deliver(settings, base, cancelled)
    assert pending_cancel.ready == ()

    red_a, after_a = run_and_deliver(settings, after_first, cancelled)
    assert [(n.to, n.kind) for n in red_a.ready] == [("lead-a", "red")]

    moved_b = handed_to(settings, "lead-b")
    red_b, after_b = run_and_deliver(moved_b, after_a, cancelled)
    assert [(n.to, n.kind) for n in red_b.ready] == [("lead-b", "red")]

    repeat_b, _ = run_and_deliver(moved_b, after_b, cancelled)
    assert repeat_b.ready == ()


def test_worker_delivered_red_and_conflict_record_old_lead_in_sidecar(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    both = {"o/project": snap(pr(checks="FAILURE", mergeable="CONFLICTING"))}
    _, base = run_and_deliver(settings, None, {"o/project": snap(pr(checks="SUCCESS"))})
    queued_a = step(settings, base, both)

    def fake_worker_advance(
        _reach: object,
        _snapshot: object,
        ledger: poll_worker.Ledger,
        _notice: Notice,
        *,
        detail: str | None = None,
    ) -> tuple[poll_worker_send.Step, poll_worker.Ledger]:
        return poll_worker_send.Step(poll_worker.WORKER, "", "spore-1", "slimemold-poll-k"), ledger

    monkeypatch.setattr(poll_worker_send, "advance", fake_worker_advance)
    monkeypatch.setattr("slimemold.commands.poll_rounds._common.read_snapshot", lambda _state: None)
    monkeypatch.setattr(
        "slimemold.commands.poll_rounds._common.held", lambda _delivery, _agent: None
    )
    monkeypatch.setattr(
        "slimemold.commands.poll_rounds.worker_reach",
        lambda _delivery, _until: type("Reach", (), {"stopped": lambda self: None})(),
    )

    services = Services({}, frozenset({"lead-a", "lead-b"}), tmp_path)
    paths = _common.ClockPaths(tmp_path, tmp_path, state, {}, Path("/nonexistent-alert"))
    delivery = _common.PollDelivery(settings, services, (), paths, False, [])
    after, failed = deliver_poll(delivery, queued_a.memory, queued_a.ready, Sink(lambda _: None))
    assert not failed
    assert after.pending == ()

    loaded = poll_memory.load(state / poll_memory.NAME)
    assert loaded is not None
    assert loaded.repos["o/project"].red_told == {7: (HEAD_1, frozenset({"lead-a"}))}
    assert loaded.repos["o/project"].conflict_told == {7: frozenset({"lead-a"})}

    moved_b = handed_to(settings, "lead-b")
    to_b, after_b = run_and_deliver(moved_b, loaded, both)
    assert sorted((n.to, n.kind) for n in to_b.ready) == [
        ("lead-b", "conflict"),
        ("lead-b", "red"),
    ]
    back_a, _ = run_and_deliver(settings, after_b, both)
    assert back_a.ready == ()


def test_shared_repo_claim_transfer_notifies_new_claimant_once(settings: Settings) -> None:
    red = {"o/shared": snap(pr(checks="FAILURE"))}
    _, base = run_and_deliver(
        settings, None, {"o/shared": snap(pr(checks="SUCCESS"))}, {"o/shared": {7: "alder"}}
    )
    first, after_alder = run_and_deliver(settings, base, red, {"o/shared": {7: "alder"}})
    assert [(n.to, n.kind) for n in first.ready] == [("alder", "red")]

    transferred, after_birch = run_and_deliver(
        settings, after_alder, red, {"o/shared": {7: "birch"}}
    )
    assert [(n.to, n.kind) for n in transferred.ready] == [("birch", "red")]

    back_alder, _ = run_and_deliver(settings, after_birch, red, {"o/shared": {7: "alder"}})
    assert back_alder.ready == ()


def test_poll_told_sidecar_rollback_schema_corruption_and_cleanup(tmp_path: Path) -> None:
    memory_path = tmp_path / poll_memory.NAME
    told_path = memory_path.with_name(poll_memory.TOLD_NAME)
    saved = Memory(
        repos={
            "o/project": RepoMemory(
                merged_at="2026-12-31T00:00:00Z",
                pulls={7: Seen(red_head=HEAD_1, conflicted=True)},
                red_told={7: (HEAD_1, frozenset({"lead-a"}))},
                conflict_told={7: frozenset({"lead-a"})},
            )
        }
    )
    poll_memory.save(memory_path, saved)
    raw = json.loads(memory_path.read_text(encoding="utf-8"))
    assert raw.keys() == PREVIOUS_MEMORY_KEYS
    assert raw["repos"]["o/project"].keys() == PREVIOUS_REPO_KEYS
    assert raw["repos"]["o/project"]["pulls"]["7"].keys() == PREVIOUS_SEEN_KEYS

    loaded = poll_memory.load(memory_path)
    assert loaded is not None
    assert loaded.repos["o/project"].red_told == {7: (HEAD_1, frozenset({"lead-a"}))}
    assert loaded.repos["o/project"].conflict_told == {7: frozenset({"lead-a"})}

    told_path.write_text("{corrupt", encoding="utf-8")
    recovered = poll_memory.load(memory_path)
    assert recovered is not None
    assert recovered.repos["o/project"].red_told == {}
    assert recovered.repos["o/project"].conflict_told == {}

    told_path.write_text(
        json.dumps(
            {
                "version": 1,
                "repos": {
                    "o/project": {
                        "red": {
                            "bad": {"head": HEAD_1, "told": ["lead-a"]},
                            "7": {"head": "", "told": ["lead-a"]},
                            "8": {"head": HEAD_1, "told": ["", 123]},
                            "9": {"head": HEAD_1, "told": ["lead-a"]},
                        },
                        "conflict": {
                            "bad": ["lead-a"],
                            "7": [],
                            "8": ["lead-a"],
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    filtered = poll_memory.load(memory_path)
    assert filtered is not None
    assert filtered.repos["o/project"].red_told == {9: (HEAD_1, frozenset({"lead-a"}))}
    assert filtered.repos["o/project"].conflict_told == {8: frozenset({"lead-a"})}

    poll_memory.save(memory_path, Memory(repos={"o/project": RepoMemory()}))
    assert not told_path.exists()


def test_truncated_and_incomplete_reads_preserve_told_and_closed_pr_drops_it(
    settings: Settings,
) -> None:
    both = {"o/project": snap(pr(checks="FAILURE", mergeable="CONFLICTING"))}
    _, base = run_and_deliver(settings, None, {"o/project": snap(pr(checks="SUCCESS"))})
    _, after_a = run_and_deliver(settings, base, both)

    truncated = step(settings, after_a, {"o/project": snap(truncated=True)})
    assert truncated.memory.repos["o/project"].red_told == {7: (HEAD_1, frozenset({"lead-a"}))}
    assert truncated.memory.repos["o/project"].conflict_told == {7: frozenset({"lead-a"})}

    incomplete = step(settings, truncated.memory, {"o/project": snap(pr(complete=False))})
    assert incomplete.memory.repos["o/project"].red_told == {7: (HEAD_1, frozenset({"lead-a"}))}
    assert incomplete.memory.repos["o/project"].conflict_told == {7: frozenset({"lead-a"})}

    closed = step(settings, incomplete.memory, {"o/project": snap()})
    assert closed.memory.repos["o/project"].red_told == {}
    assert closed.memory.repos["o/project"].conflict_told == {}
