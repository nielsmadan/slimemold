import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold.cli import main
from slimemold.commands import common as _common
from slimemold.commands.poll_rounds import deliver_poll
from slimemold.reviews import github, poll_delivery, poll_memory, poll_worker
from slimemold.reviews.poll import (
    Actor,
    Commit,
    Repo,
    RepoMemory,
    Seen,
    Settings,
    Snapshot,
    identity_detail,
    load_settings,
    observe,
)
from slimemold.reviews.poll_memory import Memory, Notice, Reader, advance, remember_identity
from slimemold.runtime.events import Sink
from slimemold.scheduler.clock_io import ServiceError, Services

BASE_CONFIG = """
dev = "fleet-dev"
review = "fleet-review"
maintainer = "owner"
alerts_room = "alerts"

[reviewers]
alder = ["birch"]
birch = ["alder"]
lead-a = ["alder"]

[repo."o/project"]
lead = "lead-a"

[repo."o/shared"]
owners = ["alder", "birch"]
"""

DEV_EMAIL = "dev@example.com"
ALT_EMAIL = "12345+fleet-dev@users.noreply.github.com"

# Exact poll.json schema keys from the previous release before commit_emails.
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
PREVIOUS_NOTICE_KEYS = {"to", "kind", "repo", "number", "mark", "key", "tries", "message"}
PREVIOUS_NOTICE_KINDS = {
    "review",
    "changes",
    "red",
    "conflict",
    "merged",
    "unclaimed",
    "red-main",
    "maintainer",
    "unreachable",
}


def _actor(name: str, email: str, login: str | None = None) -> dict[str, object]:
    return {
        "name": name,
        "email": email,
        "user": None if login is None else {"login": login},
    }


def _commit_node(
    oid: str,
    author: dict[str, object],
    committer: dict[str, object] | None = None,
    *,
    via_web: bool = False,
) -> dict[str, object]:
    return {
        "commit": {
            "oid": oid,
            "committedViaWeb": via_web,
            "author": author,
            "committer": committer if committer is not None else author,
        }
    }


def _reply(*pulls: dict[str, object], include_recent: bool = True) -> bytes:
    nodes = []
    for item in pulls:
        node = dict(item)
        if not include_recent:
            node.pop("recentCommits", None)
        nodes.append(node)
    return json.dumps(
        {
            "data": {
                "repository": {
                    "defaultBranchRef": {
                        "name": "main",
                        "target": {
                            "oid": "0" * 40,
                            "statusCheckRollup": {"state": "SUCCESS"},
                            "checkSuites": {"nodes": []},
                            "associatedPullRequests": {"nodes": []},
                        },
                    },
                    "open": {"pageInfo": {"hasNextPage": False}, "nodes": nodes},
                    "merged": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
                }
            }
        }
    ).encode()


def _pull_node(  # noqa: PLR0913
    number: int,
    head: str,
    commits: list[dict[str, object]],
    *,
    author: str = "fleet-dev",
    has_previous: bool = False,
    checks: str = "SUCCESS",
    incomplete_requests: bool = False,
) -> dict[str, object]:
    return {
        "number": number,
        "isDraft": True,
        "headRefOid": head,
        "mergeable": "MERGEABLE",
        "author": {"login": author},
        "reviewRequests": {"pageInfo": {"hasNextPage": incomplete_requests}, "nodes": []},
        "latestReviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "oid": head,
                        "statusCheckRollup": {"state": checks},
                        "checkSuites": {"nodes": []},
                    }
                }
            ]
        },
        "recentCommits": {
            "pageInfo": {"hasPreviousPage": has_previous},
            "nodes": commits,
        },
    }


def _settings(tmp_path: Path, emails: list[str] | None = None) -> Settings:
    extra = "" if emails is None else f"commit_emails = {json.dumps(emails)}\n"
    path = tmp_path / "poll.toml"
    path.write_text(extra + BASE_CONFIG, encoding="utf-8")
    loaded = load_settings(path)
    assert loaded is not None
    return loaded


def _details(settings: Settings, found: poll_memory.Round) -> dict[str, str]:
    return {
        n.trigger_id: detail
        for n in found.ready
        if n.kind == "commit-identity"
        and n.number is not None
        and n.repo in found.snapshots
        and (detail := identity_detail(settings, found.snapshots[n.repo], n.number, n.mark))
        is not None
    }


class _Recorder(Sink):
    def __init__(self) -> None:
        self.events: list[Mapping[str, object]] = []

    def write(self, event: Mapping[str, object], trigger: str | None = None) -> None:
        del trigger
        self.events.append(event)


def _delivery(
    tmp_path: Path,
    settings: Settings,
    sent: list[tuple[str, str]],
    *,
    fail: bool = False,
) -> _common.PollDelivery:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)

    class _Services(Services):
        def check_recipient(self, agent: str) -> None:
            del agent

        def board(self, *args: str, timeout: float = 12) -> dict[str, object]:
            del timeout
            if args[0] == "dm":
                if fail:
                    raise ServiceError("temporary failure")
                sent.append((args[1], args[2]))
                return {
                    "message": {
                        "id": "cb_1234567890ab",
                        "receipts": [{"recipient": args[1], "ping_state": "sent"}],
                    }
                }
            raise AssertionError(f"unexpected board call: {args}")

    paths = _common.ClockPaths(
        state_dir=state,
        config_home=config,
        home=tmp_path,
        env={},
        alert_command=None,
    )
    return _common.PollDelivery(settings, _Services({}, None), (), paths, False, [])


def test_config_omits_commit_emails_by_default(tmp_path: Path) -> None:
    loaded = _settings(tmp_path)
    assert loaded.commit_emails == ()


def test_config_parses_and_normalizes_commit_emails(tmp_path: Path) -> None:
    loaded = _settings(tmp_path, ["Dev@Example.COM", ALT_EMAIL])
    assert loaded.commit_emails == (DEV_EMAIL, ALT_EMAIL)


@pytest.mark.parametrize(
    "raw",
    [
        "commit_emails = []",
        'commit_emails = "dev@example.com"',
        'commit_emails = ["not-an-email"]',
        'commit_emails = ["a@b@c.com"]',
        'commit_emails = ["dev @example.com"]',
        'commit_emails = ["dev@example.com", "DEV@example.com"]',
    ],
)
def test_config_rejects_invalid_commit_emails(tmp_path: Path, raw: str) -> None:
    path = tmp_path / "poll.toml"
    path.write_text(raw + "\n" + BASE_CONFIG, encoding="utf-8")
    with pytest.raises(ValueError, match="commit_emails"):
        load_settings(path)


def test_fetch_reads_recent_commits_only_when_requested() -> None:
    queries: list[str] = []
    head = "a" * 40
    dev = _actor("fleet-dev", DEV_EMAIL, "fleet-dev")
    raw = _reply(_pull_node(7, head, [_commit_node(head, dev)], has_previous=True))

    def send(body: bytes, token: str) -> bytes:
        del token
        queries.append(str(json.loads(body)["query"]))
        return raw

    without = github.fetch("o/project", "tok", send)
    assert "recentCommits" not in queries[-1]
    assert without.pulls[0].commits == ()
    assert not without.pulls[0].commits_cut

    with_commits = github.fetch("o/project", "tok", send, commits=True)
    assert "recentCommits: commits(last: 100)" in queries[-1]
    assert with_commits.pulls[0].commits_cut is True
    assert with_commits.pulls[0].commits == (
        Commit(
            oid=head,
            author=Actor("fleet-dev", DEV_EMAIL, "fleet-dev"),
            committer=Actor("fleet-dev", DEV_EMAIL, "fleet-dev"),
            via_web=False,
        ),
    )


def test_fetch_with_updates_reads_recent_commits_when_requested() -> None:
    queries: list[str] = []
    head = "b" * 40
    foreign = _actor("Test", "test@example.com")
    node = _pull_node(9, head, [_commit_node(head, foreign)])
    node["title"] = "Update"
    node["autoMergeRequest"] = None
    node["files"] = {"pageInfo": {"hasNextPage": False}, "nodes": []}
    raw = _reply(node)

    def send(body: bytes, token: str) -> bytes:
        del token
        queries.append(str(json.loads(body)["query"]))
        return raw

    snap = github.fetch_with_updates("o/project", "tok", send, commits=True)
    assert "recentCommits: commits(last: 100)" in queries[-1]
    assert snap.pulls[0].commits[0].author == Actor("Test", "test@example.com", None)


def test_foreign_identity_reported_once_survives_restart_and_re_reports_new_foreign(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, [DEV_EMAIL])
    project = settings.repos[0]
    memory_path = tmp_path / "state" / poll_memory.NAME
    memory_path.parent.mkdir(exist_ok=True)
    c1, c2, c3 = "1" * 40, "2" * 40, "3" * 40
    dev = _actor("fleet-dev", DEV_EMAIL, "fleet-dev")
    bad1 = _actor("Test", "test@example.com")
    bad2 = _actor("Throwaway", "throwaway@invalid")
    empty = _reply()

    def run_round(memory: Memory | None, pulls: list[dict[str, object]]) -> poll_memory.Round:
        raw = _reply(*pulls)

        def read(repo: Repo, since: str | None) -> Snapshot:
            payload = raw if repo.slug == "o/project" else empty
            return github.fetch(repo.slug, "tok", lambda _b, _t: payload, since=since, commits=True)

        return advance(settings, memory, {}, Reader(read, github.Unreachable, lambda: False), 1000)

    base = run_round(None, [])
    poll_memory.save(memory_path, base.memory)
    reloaded = poll_memory.load(memory_path)

    first = run_round(reloaded, [_pull_node(7, c1, [_commit_node(c1, bad1)])])
    assert len(first.ready) == 1
    notice = first.ready[0]
    assert (notice.kind, notice.to, notice.number, notice.mark) == (
        "commit-identity",
        "lead-a",
        7,
        c1,
    )
    detail = identity_detail(settings, first.snapshots["o/project"], 7, notice.mark)
    assert detail == f"{c1[:12]} (author and committer: Test <test@example.com>)"

    body = poll_delivery.letters(first.ready, details={notice.trigger_id: detail})[0].text
    for expected in (
        c1[:12],
        "Test <test@example.com>",
        "rewrite the commit with the right identity",
        "Git configuration",
        "https://github.com/o/project/pull/7",
    ):
        assert expected in body
    assert poll_worker.applies(project, notice)
    assert "Test <test@example.com>" in poll_worker.text(notice, detail)

    # Deliver and save to disk, then reload to simulate a restart.
    sent: list[tuple[str, str]] = []
    delivered_mem, failed = deliver_poll(
        _delivery(tmp_path, settings, sent),
        first.memory,
        first.ready,
        _Recorder(),
        details=_details(settings, first),
    )
    assert not failed
    assert len(sent) == 1
    poll_memory.save(memory_path, delivered_mem)
    assert (memory_path.with_name(poll_memory.IDENTITY_NAME)).exists()
    after_restart = poll_memory.load(memory_path)

    # Same head with same foreign commit -> silent.
    again = run_round(after_restart, [_pull_node(7, c1, [_commit_node(c1, bad1)])])
    assert again.ready == ()

    # New head with a valid commit on top -> still silent.
    pushed_ok = run_round(
        again.memory,
        [_pull_node(7, c2, [_commit_node(c1, bad1), _commit_node(c2, dev)])],
    )
    assert pushed_ok.ready == ()

    # New head with a NEW foreign commit -> reported again with only the new commit's SHA/identity.
    pushed_bad = run_round(
        pushed_ok.memory,
        [
            _pull_node(
                7,
                c3,
                [
                    _commit_node(c1, bad1),
                    _commit_node(c2, dev),
                    _commit_node(c3, dev, committer=bad2),
                ],
            )
        ],
    )
    assert len(pushed_bad.ready) == 1
    second_notice = pushed_bad.ready[0]
    assert second_notice.kind == "commit-identity"
    assert second_notice.mark == c3
    second_detail = identity_detail(
        settings, pushed_bad.snapshots["o/project"], 7, second_notice.mark
    )
    assert second_detail == f"{c3[:12]} (committer: Throwaway <throwaway@invalid>)"
    assert "more" not in second_detail


def test_two_commits_at_once_one_gone_before_delivery_other_told_once(tmp_path: Path) -> None:
    settings = _settings(tmp_path, [DEV_EMAIL])
    memory_path = tmp_path / "state" / poll_memory.NAME
    memory_path.parent.mkdir(exist_ok=True)
    c1, c2 = "1" * 40, "2" * 40
    bad1 = _actor("Test1", "test1@example.com")
    bad2 = _actor("Test2", "test2@example.com")
    empty = _reply()

    def run_round(memory: Memory | None, pulls: list[dict[str, object]]) -> poll_memory.Round:
        raw = _reply(*pulls)

        def read(repo: Repo, since: str | None) -> Snapshot:
            payload = raw if repo.slug == "o/project" else empty
            return github.fetch(repo.slug, "tok", lambda _b, _t: payload, since=since, commits=True)

        return advance(settings, memory, {}, Reader(read, github.Unreachable, lambda: False), 1000)

    base = run_round(None, [])
    # Round 1: two foreign commits appear at once -> two notices, one per commit, no "and 1 more".
    r1 = run_round(
        base.memory, [_pull_node(7, c2, [_commit_node(c1, bad1), _commit_node(c2, bad2)])]
    )
    assert [n.mark for n in r1.ready] == [c1, c2]
    details1 = _details(settings, r1)
    assert (
        details1[r1.ready[0].trigger_id]
        == f"{c1[:12]} (author and committer: Test1 <test1@example.com>)"
    )
    assert (
        details1[r1.ready[1].trigger_id]
        == f"{c2[:12]} (author and committer: Test2 <test2@example.com>)"
    )
    grouped = poll_delivery.letters(r1.ready, details=details1)
    assert len(grouped) == 1
    assert c1[:12] in grouped[0].text and c2[:12] in grouped[0].text
    assert "more" not in grouped[0].text

    # Delivery fails on Round 1 -> neither commit is recorded as told.
    sent: list[tuple[str, str]] = []
    mem1, _ = deliver_poll(
        _delivery(tmp_path, settings, sent, fail=True),
        r1.memory,
        r1.ready,
        _Recorder(),
        details=details1,
    )
    assert sent == []
    poll_memory.save(memory_path, mem1)
    assert not memory_path.with_name(poll_memory.IDENTITY_NAME).exists()

    # Round 2: c1 disappeared before delivery, only c2 remains -> c2 is told once.
    r2 = run_round(poll_memory.load(memory_path), [_pull_node(7, c2, [_commit_node(c2, bad2)])])
    assert [n.mark for n in r2.ready] == [c2]
    mem2, failed = deliver_poll(
        _delivery(tmp_path, settings, sent),
        r2.memory,
        r2.ready,
        _Recorder(),
        details=_details(settings, r2),
    )
    assert not failed
    assert len(sent) == 1
    assert c2[:12] in sent[0][1]
    assert "Test2 <test2@example.com>" in sent[0][1]
    poll_memory.save(memory_path, mem2)

    # Round 3: c2 is now silent.
    r3 = run_round(poll_memory.load(memory_path), [_pull_node(7, c2, [_commit_node(c2, bad2)])])
    assert r3.ready == ()


def test_restart_between_finding_and_delivery_and_failed_delivery_retried(tmp_path: Path) -> None:
    settings = _settings(tmp_path, [DEV_EMAIL])
    memory_path = tmp_path / "state" / poll_memory.NAME
    memory_path.parent.mkdir(exist_ok=True)
    c1 = "a" * 40
    bad = _actor("Test", "test@example.com")
    empty = _reply()

    def run_round(memory: Memory | None) -> poll_memory.Round:
        raw = _reply(_pull_node(7, c1, [_commit_node(c1, bad)]))

        def read(repo: Repo, since: str | None) -> Snapshot:
            payload = raw if repo.slug == "o/project" else empty
            return github.fetch(repo.slug, "tok", lambda _b, _t: payload, since=since, commits=True)

        return advance(settings, memory, {}, Reader(read, github.Unreachable, lambda: False), 1000)

    base = advance(
        settings,
        None,
        {},
        Reader(
            lambda r, s: github.fetch(r.slug, "tok", lambda _b, _t: empty, since=s, commits=True),
            github.Unreachable,
            lambda: False,
        ),
        1000,
    )
    poll_memory.save(memory_path, base.memory)

    # Finding occurs, then process restarts before delivery happens.
    found = run_round(poll_memory.load(memory_path))
    assert [n.mark for n in found.ready] == [c1]
    assert found.memory.pending == ()
    poll_memory.save(memory_path, found.memory)
    assert not memory_path.with_name(poll_memory.IDENTITY_NAME).exists()

    # After restart, commit is found again; delivery fails -> retried on next round.
    after_restart = run_round(poll_memory.load(memory_path))
    assert [n.mark for n in after_restart.ready] == [c1]
    sent: list[tuple[str, str]] = []
    after_fail, _ = deliver_poll(
        _delivery(tmp_path, settings, sent, fail=True),
        after_restart.memory,
        after_restart.ready,
        _Recorder(),
        details=_details(settings, after_restart),
    )
    assert sent == []
    poll_memory.save(memory_path, after_fail)
    assert not memory_path.with_name(poll_memory.IDENTITY_NAME).exists()

    # Next round succeeds -> delivered once and saved to poll-identity.json.
    retry = run_round(poll_memory.load(memory_path))
    assert [n.mark for n in retry.ready] == [c1]
    after_ok, failed = deliver_poll(
        _delivery(tmp_path, settings, sent),
        retry.memory,
        retry.ready,
        _Recorder(),
        details=_details(settings, retry),
    )
    assert not failed
    assert len(sent) == 1
    poll_memory.save(memory_path, after_ok)
    assert memory_path.with_name(poll_memory.IDENTITY_NAME).exists()

    # Next round is silent.
    final = run_round(poll_memory.load(memory_path))
    assert final.ready == ()


def test_non_fault_cases_are_silent(tmp_path: Path) -> None:
    settings = _settings(tmp_path, [DEV_EMAIL, ALT_EMAIL])
    project = settings.repos[0]
    h1, h2, h3, h4, h5 = ("a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40)
    dev = _actor("fleet-dev", DEV_EMAIL, "fleet-dev")
    alt = _actor("fleet-dev", ALT_EMAIL.upper(), "fleet-dev")
    maintainer = _actor("Owner", "owner@example.org", "owner")
    dependabot = _actor("dependabot[bot]", "49699333+dependabot[bot]@users.noreply.github.com")
    renovate = _actor("renovate[bot]", "bot@renovateapp.com")
    github_web = _actor("GitHub", "noreply@github.com")
    foreign = _actor("Test", "test@example.com")

    raw = _reply(
        _pull_node(
            10,
            h1,
            [
                _commit_node(h1, dev, alt),
                _commit_node(h2, dev, github_web, via_web=True),
                _commit_node(h3, maintainer, maintainer),
                _commit_node(h4, dependabot, dev),
                _commit_node(h5, renovate, dev),
            ],
        ),
        _pull_node(11, h2, [_commit_node(h2, foreign)], author="owner"),
        _pull_node(12, h3, [_commit_node(h3, foreign)], author="dependabot[bot]"),
    )
    snap = github.fetch("o/project", "tok", lambda _b, _t: raw, commits=True)
    outcome = observe(settings, project, RepoMemory(), {}, snap)
    assert [e for e in outcome.events if e.kind == "commit-identity"] == []


def test_foreign_address_linked_to_unrelated_account_is_reported(tmp_path: Path) -> None:
    settings = _settings(tmp_path, [DEV_EMAIL])
    project = settings.repos[0]
    head = "9" * 40
    stranger = _actor("Test", "test@example.com", "unrelated-user")
    raw = _reply(_pull_node(14, head, [_commit_node(head, stranger)]))
    snap = github.fetch("o/project", "tok", lambda _b, _t: raw, commits=True)
    outcome = observe(settings, project, RepoMemory(), {}, snap)
    found = [e for e in outcome.events if e.kind == "commit-identity"]
    assert len(found) == 1
    assert found[0].detail == f"{head[:12]} (author and committer: Test <test@example.com>)"


def test_without_setting_nothing_is_reported_and_sidecar_is_removed(tmp_path: Path) -> None:
    without_emails = _settings(tmp_path)
    memory_path = tmp_path / "state" / poll_memory.NAME
    memory_path.parent.mkdir(exist_ok=True)
    identity_path = memory_path.with_name(poll_memory.IDENTITY_NAME)
    c1 = "f" * 40
    bad = _actor("Test", "test@example.com")

    seeded = Memory(repos={"o/project": RepoMemory(identity_told={7: frozenset({c1})})})
    poll_memory.save(memory_path, seeded)
    assert identity_path.exists()

    raw = _reply(_pull_node(7, c1, [_commit_node(c1, bad)]))
    snap = github.fetch("o/project", "tok", lambda _b, _t: raw, commits=True)
    outcome = observe(without_emails, without_emails.repos[0], RepoMemory(), {}, snap)
    assert [e for e in outcome.events if e.kind == "commit-identity"] == []

    # Without commit_emails, stripping identity_told and saving removes poll-identity.json.
    loaded = poll_memory.load(memory_path)
    assert loaded is not None
    cleared = replace(
        loaded,
        repos={slug: replace(repo, identity_told={}) for slug, repo in loaded.repos.items()},
    )
    poll_memory.save(memory_path, cleared)
    assert not identity_path.exists()


def test_poll_json_matches_previous_schema_after_skipped_incomplete_and_waiting_rounds(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, [DEV_EMAIL])
    memory_path = tmp_path / "state" / poll_memory.NAME
    memory_path.parent.mkdir(exist_ok=True)
    c1, c2 = "1" * 40, "2" * 40
    bad = _actor("Test", "test@example.com")
    empty = _reply()

    base = advance(
        settings,
        None,
        {},
        Reader(
            lambda r, s: github.fetch(r.slug, "tok", lambda _b, _t: empty, since=s, commits=True),
            github.Unreachable,
            lambda: False,
        ),
        1000,
    )
    # Seed one already-told commit in poll-identity.json.
    seeded = remember_identity(base.memory, Notice("lead-a", "commit-identity", "o/project", 7, c1))
    poll_memory.save(memory_path, seeded)

    # Round with:
    # - o/project having an incomplete PR (#8) AND a red PR (#7) with a new foreign commit (c2)
    # - o/shared skipped due to deadline expiration
    raw_project = _reply(
        _pull_node(7, c2, [_commit_node(c1, bad), _commit_node(c2, bad)], checks="FAILURE"),
        _pull_node(8, c2, [_commit_node(c2, bad)], incomplete_requests=True),
    )
    calls = 0

    def expired() -> bool:
        return calls >= 1

    def read(repo: Repo, since: str | None) -> Snapshot:
        nonlocal calls
        calls += 1
        return github.fetch(repo.slug, "tok", lambda _b, _t: raw_project, since=since, commits=True)

    found = advance(
        settings,
        poll_memory.load(memory_path),
        {},
        Reader(read, github.Unreachable, expired),
        1010,
    )
    assert any(line.get("status") == "skipped" for line in found.lines)
    assert any(line.get("status") == "incomplete" for line in found.lines)
    assert any(n.kind == "commit-identity" and n.mark == c2 for n in found.ready)

    # Failed delivery leaves red pending in poll.json while commit-identity never enters poll.json.
    sent: list[tuple[str, str]] = []
    after, _ = deliver_poll(
        _delivery(tmp_path, settings, sent, fail=True),
        found.memory,
        found.ready,
        _Recorder(),
        details=_details(settings, found),
    )
    poll_memory.save(memory_path, after)

    # Validate poll.json against the exact schema keys accepted by the previous version.
    raw_json = json.loads(memory_path.read_text(encoding="utf-8"))
    assert set(raw_json) <= PREVIOUS_MEMORY_KEYS
    for repo_data in raw_json["repos"].values():
        assert set(repo_data) <= PREVIOUS_REPO_KEYS
        for seen_data in repo_data["pulls"].values():
            assert set(seen_data) <= PREVIOUS_SEEN_KEYS
    for pending_data in raw_json["pending"]:
        assert set(pending_data) <= PREVIOUS_NOTICE_KEYS
        assert pending_data["kind"] in PREVIOUS_NOTICE_KINDS
    assert poll_memory.load(memory_path) is not None


def test_preview_cli_shows_commit_identity_and_commits_cut_without_sending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = tmp_path / "poll.toml"
    config.write_text(f'commit_emails = ["{DEV_EMAIL}"]\n' + BASE_CONFIG, encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    c1 = "a" * 40
    bad = _actor("Test", "test@example.com")
    raw = _reply(_pull_node(7, c1, [_commit_node(c1, bad)], has_previous=True))
    empty = _reply()

    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(
        "slimemold.commands.poll.fetch",
        lambda slug, token, **kw: github.fetch(
            slug,
            token,
            lambda _b, _t: raw if slug == "o/project" else empty,
            **kw,
        ),
    )
    monkeypatch.setattr("slimemold.commands.poll.preview_workflows", lambda *_a, **_kw: ([], False))

    code = main(["poll", "--config", str(config), "--state-dir", str(state)])
    assert code == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    preview = [
        line
        for line in lines
        if line.get("status") == "preview" and line.get("kind") == "commit-identity"
    ]
    assert len(preview) == 1
    assert preview[0]["repo"] == "o/project"
    assert preview[0]["number"] == 7
    assert preview[0]["to"] == ["lead-a"]
    assert preview[0]["detail"] == f"{c1[:12]} (author and committer: Test <test@example.com>)"
    cut = [line for line in lines if line.get("status") == "commits-cut"]
    assert len(cut) == 1
    assert cut[0]["repo"] == "o/project"
    assert cut[0]["number"] == 7
    assert cut[0]["read"] == 1
    assert not (state / "poll.json").exists()
    assert not (state / poll_memory.IDENTITY_NAME).exists()


def test_unclaimed_shared_repo_holds_until_claimed(tmp_path: Path) -> None:
    settings = _settings(tmp_path, [DEV_EMAIL])
    shared = Repo("o/shared", None, ("alder", "birch"), "steward", ())
    c1 = "c" * 40
    bad = _actor("Test", "test@example.com")
    raw = _reply(_pull_node(5, c1, [_commit_node(c1, bad)]))
    snap = github.fetch("o/shared", "tok", lambda _b, _t: raw, commits=True)

    unclaimed = observe(settings, shared, RepoMemory(), {}, snap)
    assert [e for e in unclaimed.events if e.kind == "commit-identity"] == []

    claimed = observe(
        settings,
        shared,
        RepoMemory(pulls={5: Seen(agent="alder")}),
        {},
        snap,
    )
    found = [e for e in claimed.events if e.kind == "commit-identity"]
    assert len(found) == 1
    assert found[0].to == ("alder",)


def test_missing_detail_falls_back_to_short_commit_sha() -> None:
    sha = "abcdef1234567890" + "0" * 24
    notice = Notice("lead-a", "commit-identity", "o/project", 7, sha)
    built = poll_delivery.letters((notice,))
    assert len(built) == 1
    assert sha[:12] in built[0].text
    assert "unknown" not in built[0].text
    worker_text = poll_worker.text(notice)
    assert sha[:12] in worker_text
    assert "unknown" not in worker_text


def test_waiting_callboard_receipt_reconciles_without_duplicate_dm(tmp_path: Path) -> None:
    settings = _settings(tmp_path, [DEV_EMAIL])
    memory_path = tmp_path / "state" / poll_memory.NAME
    memory_path.parent.mkdir(exist_ok=True)
    c1 = "e" * 40
    bad = _actor("Test", "test@example.com")
    raw = _reply(_pull_node(7, c1, [_commit_node(c1, bad)]))
    empty = _reply()

    def run_round(memory: Memory | None) -> poll_memory.Round:
        def read(repo: Repo, since: str | None) -> Snapshot:
            payload = raw if repo.slug == "o/project" else empty
            return github.fetch(repo.slug, "tok", lambda _b, _t: payload, since=since, commits=True)

        return advance(settings, memory, {}, Reader(read, github.Unreachable, lambda: False), 1000)

    base = advance(
        settings,
        None,
        {},
        Reader(
            lambda r, s: github.fetch(r.slug, "tok", lambda _b, _t: empty, since=s, commits=True),
            github.Unreachable,
            lambda: False,
        ),
        1000,
    )
    poll_memory.save(memory_path, base.memory)

    calls: list[tuple[str, ...]] = []
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)

    class _WaitingServices(Services):
        def __init__(self, ping_state: str) -> None:
            super().__init__({}, None)
            self.ping_state = ping_state

        def check_recipient(self, agent: str) -> None:
            del agent

        def board(self, *args: str, timeout: float = 12) -> dict[str, object]:
            del timeout
            calls.append(args)
            if args[0] == "dm":
                return {
                    "message": {
                        "id": "cb_abcdef123456",
                        "receipts": [
                            {
                                "recipient": args[1],
                                "ping_state": "pending",
                                "bellhop_id": "bh_1",
                            }
                        ],
                    }
                }
            if args[0] == "receipts":
                return {"receipts": [{"recipient": "lead-a", "ping_state": self.ping_state}]}
            raise AssertionError(f"unexpected board call: {args}")

    paths = _common.ClockPaths(
        state_dir=memory_path.parent,
        config_home=config,
        home=tmp_path,
        env={},
        alert_command=None,
    )

    # Round 1: DM is stored in Callboard with ping_state=pending (WAITING).
    r1 = run_round(poll_memory.load(memory_path))
    d1 = _common.PollDelivery(settings, _WaitingServices("pending"), (), paths, False, [])
    m1, _ = deliver_poll(d1, r1.memory, r1.ready, _Recorder(), details=_details(settings, r1))
    poll_memory.save(memory_path, m1)
    assert [c[0] for c in calls] == ["dm"]
    assert json.loads(memory_path.read_text(encoding="utf-8"))["pending"] == []

    # Round 2: next poll reconciles the stored receipt instead of sending a duplicate DM.
    calls.clear()
    r2 = run_round(poll_memory.load(memory_path))
    assert r2.ready == ()
    d2 = _common.PollDelivery(settings, _WaitingServices("sent"), (), paths, False, [])
    m2, failed = deliver_poll(d2, r2.memory, r2.ready, _Recorder(), details=_details(settings, r2))
    assert not failed
    poll_memory.save(memory_path, m2)
    assert [c[0] for c in calls] == ["receipts"]

    # Round 3: commit is now recorded as delivered -> silent.
    r3 = run_round(poll_memory.load(memory_path))
    assert r3.ready == ()
    assert m2.identity_pending == ()
    assert m2.repos["o/project"].identity_told == {7: frozenset({c1})}


def test_load_identity_ignores_non_ascii_digit_keys(tmp_path: Path) -> None:
    path = tmp_path / poll_memory.IDENTITY_NAME
    path.write_text(
        json.dumps({"version": 1, "repos": {"o/project": {"²": ["a" * 40], "7": ["b" * 40]}}}),
        encoding="utf-8",
    )
    repos, pending = poll_memory.load_identity(path)
    assert repos == {"o/project": {7: frozenset({"b" * 40})}}
    assert pending == ()
