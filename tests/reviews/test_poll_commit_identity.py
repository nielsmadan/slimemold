import json
from pathlib import Path

import pytest

from slimemold.cli import main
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
from slimemold.reviews.poll_memory import Notice, Reader, advance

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


def _reply(
    *pulls: dict[str, object],
    include_recent: bool = True,
) -> bytes:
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


def _pull_node(
    number: int,
    head: str,
    commits: list[dict[str, object]],
    *,
    author: str = "fleet-dev",
    has_previous: bool = False,
) -> dict[str, object]:
    return {
        "number": number,
        "isDraft": True,
        "headRefOid": head,
        "mergeable": "MERGEABLE",
        "author": {"login": author},
        "reviewRequests": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "latestReviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "oid": head,
                        "statusCheckRollup": {"state": "SUCCESS"},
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
    memory_path = tmp_path / "poll.json"
    c1, c2, c3 = "1" * 40, "2" * 40, "3" * 40
    dev = _actor("fleet-dev", DEV_EMAIL, "fleet-dev")
    bad1 = _actor("Test", "test@example.com")
    bad2 = _actor("Throwaway", "throwaway@invalid")

    def run_round(
        memory: poll_memory.Memory | None,
        pulls: list[dict[str, object]],
    ) -> poll_memory.Round:
        raw = _reply(*pulls)
        empty = _reply()

        def read(repo: Repo, since: str | None) -> Snapshot:
            payload = raw if repo.slug == "o/project" else empty
            return github.fetch(
                repo.slug,
                "tok",
                lambda _b, _t: payload,
                since=since,
                commits=True,
            )

        reader = Reader(read, github.Unreachable, lambda: False)
        return advance(settings, memory, {}, reader, 1000)

    # First look baselines the repo without sending.
    base = run_round(None, [])
    poll_memory.save(memory_path, base.memory)
    reloaded = poll_memory.load(memory_path)

    # Foreign commit appears -> reported once with commit SHA, identity, and guidance.
    first = run_round(reloaded, [_pull_node(7, c1, [_commit_node(c1, bad1)])])
    assert len(first.ready) == 1
    notice = first.ready[0]
    assert notice.kind == "commit-identity"
    assert notice.to == "lead-a"
    assert notice.number == 7
    assert notice.mark == c1
    detail = identity_detail(settings, first.snapshots["o/project"], 7, notice.mark)
    assert detail == f"{c1[:12]} (author and committer: Test <test@example.com>)"

    letters = poll_delivery.letters(first.ready, details={notice.trigger_id: detail})
    assert len(letters) == 1
    body = letters[0].text
    assert c1[:12] in body
    assert "Test <test@example.com>" in body
    assert "rewrite the commit with the right identity" in body
    assert "Git configuration" in body
    assert "https://github.com/o/project/pull/7" in body

    # Worker routing also covers commit-identity with the same message text.
    assert poll_worker.applies(project, notice)
    assert "Test <test@example.com>" in poll_worker.text(notice, detail)

    # Mark delivered, save to disk, and reload to simulate a restart.
    saved_memory = poll_memory.Memory(
        repos=first.memory.repos,
        turns=first.memory.turns,
        pending=(),
    )
    poll_memory.save(memory_path, saved_memory)
    after_restart = poll_memory.load(memory_path)

    # Same head with same foreign commit -> silent.
    again = run_round(after_restart, [_pull_node(7, c1, [_commit_node(c1, bad1)])])
    assert again.ready == ()

    # New head with a valid commit on top of the already-reported foreign commit -> still silent.
    pushed_ok = run_round(
        again.memory,
        [_pull_node(7, c2, [_commit_node(c1, bad1), _commit_node(c2, dev)])],
    )
    assert pushed_ok.ready == ()

    # New head with a NEW foreign commit -> reported again with the new commit and identity.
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
    assert second_detail == (f"{c3[:12]} (committer: Throwaway <throwaway@invalid>) and 1 more")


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


def test_without_setting_nothing_is_reported(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    project = settings.repos[0]
    head = "f" * 40
    foreign = _actor("Test", "test@example.com")
    raw = _reply(_pull_node(10, head, [_commit_node(head, foreign)]))
    snap = github.fetch("o/project", "tok", lambda _b, _t: raw, commits=True)
    outcome = observe(settings, project, RepoMemory(), {}, snap)
    assert [e for e in outcome.events if e.kind == "commit-identity"] == []


def test_pending_notice_withdrawn_when_rewritten_clean(tmp_path: Path) -> None:
    settings = _settings(tmp_path, [DEV_EMAIL])
    c1, c2 = "1" * 40, "2" * 40
    dev = _actor("fleet-dev", DEV_EMAIL, "fleet-dev")
    bad = _actor("Test", "test@example.com")

    raw_bad = _reply(_pull_node(7, c1, [_commit_node(c1, bad)]))
    raw_clean = _reply(_pull_node(7, c2, [_commit_node(c2, dev)]))
    base = advance(
        settings,
        None,
        {},
        Reader(
            lambda r, s: github.fetch(
                r.slug, "tok", lambda _b, _t: _reply(), since=s, commits=True
            ),
            github.Unreachable,
            lambda: False,
        ),
        1000,
    )
    # Queue a pending notice (not delivered yet).
    queued = advance(
        settings,
        base.memory,
        {},
        Reader(
            lambda r, s: github.fetch(r.slug, "tok", lambda _b, _t: raw_bad, since=s, commits=True),
            github.Unreachable,
            lambda: False,
        ),
        1010,
    )
    assert len(queued.memory.pending) == 1
    assert queued.memory.pending[0].kind == "commit-identity"

    # Next round: PR rewritten cleanly -> pending notice is withdrawn.
    cleared = advance(
        settings,
        queued.memory,
        {},
        Reader(
            lambda r, s: github.fetch(
                r.slug, "tok", lambda _b, _t: raw_clean, since=s, commits=True
            ),
            github.Unreachable,
            lambda: False,
        ),
        1020,
    )
    assert cleared.ready == ()
    assert cleared.memory.pending == ()
    assert any(line.get("status") == "withdrawn" for line in cleared.lines)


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


def test_encode_omits_identity_fields_when_unused() -> None:
    memory = poll_memory.Memory(
        repos={"o/project": RepoMemory(pulls={7: Seen(agent="alder")})},
        pending=(Notice("alder", "red", "o/project", 7, "a" * 40),),
    )
    encoded = poll_memory.encode(memory)
    pull_data = encoded["repos"]["o/project"]["pulls"]["7"]  # type: ignore[index]
    assert "identity_commits" not in pull_data
    pending_data = encoded["pending"][0]  # type: ignore[index]
    assert "detail" not in pending_data


def test_pending_notice_survives_head_advance_and_forgetting_does_not_re_report_delivered(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, [DEV_EMAIL])
    c1, c2, c3 = "1" * 40, "2" * 40, "3" * 40
    dev = _actor("fleet-dev", DEV_EMAIL, "fleet-dev")
    bad1 = _actor("Test1", "test1@example.com")
    bad2 = _actor("Test2", "test2@example.com")
    empty = _reply()

    def run_round(
        memory: poll_memory.Memory | None,
        pulls: list[dict[str, object]],
    ) -> poll_memory.Round:
        raw = _reply(*pulls)

        def read(repo: Repo, since: str | None) -> Snapshot:
            payload = raw if repo.slug == "o/project" else empty
            return github.fetch(repo.slug, "tok", lambda _b, _t: payload, since=since, commits=True)

        return advance(settings, memory, {}, Reader(read, github.Unreachable, lambda: False), 1000)

    base = run_round(None, [])
    # Round 1: c1 queued, not delivered yet.
    r1 = run_round(base.memory, [_pull_node(7, c1, [_commit_node(c1, bad1)])])
    assert [n.mark for n in r1.ready] == [c1]

    # Round 2: c2 (also foreign) pushed while c1 is still pending -> both stay ready, c1 not dropped.
    r2 = run_round(
        r1.memory,
        [_pull_node(7, c2, [_commit_node(c1, bad1), _commit_node(c2, bad2)])],
    )
    assert [n.mark for n in r2.ready] == [c1, c2]

    # Round 3: mark c1 delivered, keep c2 pending, push clean c3 on top -> c2 stays ready, c1 silent.
    after_c1_sent = poll_memory.Memory(
        repos=r2.memory.repos,
        turns=r2.memory.turns,
        pending=tuple(n for n in r2.memory.pending if n.mark == c2),
    )
    r3 = run_round(
        after_c1_sent,
        [
            _pull_node(
                7, c3, [_commit_node(c1, bad1), _commit_node(c2, bad2), _commit_node(c3, dev)]
            )
        ],
    )
    assert [n.mark for n in r3.ready] == [c2]

    # Round 4: rewrite c2 cleanly while c2 is still pending -> c2 withdrawn, c1 still remembered.
    r4 = run_round(
        r3.memory,
        [_pull_node(7, c3, [_commit_node(c1, bad1), _commit_node(c3, dev)])],
    )
    assert r4.ready == ()
    assert r4.memory.pending == ()
    assert r4.memory.repos["o/project"].pulls[7].identity_commits == (c1,)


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


def test_removing_commit_emails_clears_identity_commits_on_next_round(tmp_path: Path) -> None:
    without_emails = _settings(tmp_path)
    memory_path = tmp_path / "poll.json"
    c1, c2 = "1" * 40, "2" * 40
    bad = _actor("Test", "test@example.com")
    raw_project = _reply(_pull_node(7, c1, [_commit_node(c1, bad)]))
    raw_shared = _reply(_pull_node(8, c2, [_commit_node(c2, bad)]))

    def read(repo: Repo, since: str | None) -> Snapshot:
        payload = raw_project if repo.slug == "o/project" else raw_shared
        return github.fetch(repo.slug, "tok", lambda _b, _t: payload, since=since, commits=True)

    # Seed poll.json with remembered identity_commits on both a lead repo and an unclaimed shared PR.
    seeded = poll_memory.Memory(
        repos={
            "o/project": RepoMemory(pulls={7: Seen(identity_commits=(c1,))}),
            "o/shared": RepoMemory(pulls={8: Seen(identity_commits=(c2,))}),
        }
    )
    poll_memory.save(memory_path, seeded)
    assert "identity_commits" in memory_path.read_text(encoding="utf-8")

    # One poll round without commit_emails clears identity_commits from every open PR.
    after = advance(
        without_emails,
        poll_memory.load(memory_path),
        {},
        Reader(read, github.Unreachable, lambda: False),
        1000,
    )
    poll_memory.save(memory_path, after.memory)
    assert "identity_commits" not in memory_path.read_text(encoding="utf-8")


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
