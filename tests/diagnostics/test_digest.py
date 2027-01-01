import json
import os
import time as monotonic_time
from datetime import UTC, datetime, time
from pathlib import Path

import pytest

from slimemold import cli
from slimemold.commands import clock_jobs as _cmd_clock_jobs
from slimemold.commands import common as _cmd_common
from slimemold.config import clock_install, service_policy
from slimemold.diagnostics.alerts import Alert, Retained, send
from slimemold.diagnostics.digest import (
    DAY_SECONDS,
    JOB_TEXT_LIMIT,
    MESSAGE_LIMIT,
    DigestSettings,
    GroupUsage,
    JobText,
    MergedRepos,
    Pending,
    Progress,
    Sources,
    TaskCounts,
    TaskSettings,
    UsageSummary,
    compose,
    draft,
    due,
    escape_field,
    format_cost,
    format_tokens,
    job_text_section,
    load_progress,
    load_settings,
    merged_repos,
    sanitize_job_text,
    save_progress,
    summarize_usage,
    truncate_lines,
)
from slimemold.jobs import store as job_store
from slimemold.reviews import pull_list
from slimemold.spores import dispatch

NOW = datetime(2027, 1, 15, 8, 5, tzinfo=UTC)
NOW_TS = int(NOW.timestamp())
SINCE_TS = NOW_TS - DAY_SECONDS
SETTINGS = DigestSettings("digest", time(8, 0))
BATCH_HEX = "a" * 64


def make_pull(
    number: int, state: str, merged_at: int | None, *, repo: str = "o/r"
) -> pull_list.Item:
    return pull_list.Item(
        number=number,
        url=f"https://github.com/{repo}/pull/{number}",
        title="t",
        state=state,
        agent=None,
        head=None,
        checks="none",
        conflict=None,
        created_at=0,
        updated_at=0,
        closed_at=None,
        closed_by=None,
        closing_comment=None,
        merged_at=merged_at,
        merged_by=None,
        answers=pull_list.Answers(None, None),
        maintainer_text=None,
        look_closer_text=None,
        waiting_for=pull_list.Waiting("nothing", None),
    )


def make_job_db(
    state_dir: Path,
    runs: list[tuple[str, str, str | None, str | None, int | None, int, str]],
) -> None:
    with job_store.job_transaction(state_dir, initialize=True) as db:
        for job, state, outcome, text, ended_at, created_at, item_key in runs:
            created = job_store.create_run(
                db,
                job=job,
                source="schedule",
                limit_minutes=30,
                created_at=created_at,
                state=state,
                ended_at=ended_at,
                item_key=item_key,
            )
            db.execute(
                "UPDATE job_runs SET finish_outcome = ?, result_text = ?, started_at = ? "
                "WHERE run_id = ?",
                (outcome, text, created_at, created.run_id),
            )


def usage_doc(  # noqa: PLR0913
    *,
    status: str = "ok",
    day: str = "2027-01-14",
    rows: list[dict[str, object]] | None = None,
    coverage: list[dict[str, object]] | None = None,
    zone: str | None = "UTC",
    days: list[str] | None = None,
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "status": status,
        "generated_at": NOW_TS - 3600,
        "zone": zone,
        "days": [day] if days is None else days,
        "warnings": [],
        "rows": [] if rows is None else rows,
        "coverage": [{"day": day, "harness": "claude", "complete": True, "reason": None}]
        if coverage is None
        else coverage,
    }


def usage_row(
    group: str | None,
    tokens: int,
    cost: float | None,
    *,
    day: str = "2027-01-14",
    cost_partial: bool = False,
) -> dict[str, object]:
    return {
        "day": day,
        "agent": None,
        "group": group,
        "project": None,
        "harness": "claude",
        "model": "m",
        "input": tokens,
        "output": 0,
        "cache_read": 0,
        "cache_write": 0,
        "cost": cost,
        "cost_partial": cost_partial,
    }


def test_due_once_a_day_from_configured_time() -> None:
    fresh = Progress(None, {})
    assert not due(SETTINGS, fresh, datetime(2027, 1, 15, 7, 59))
    assert due(SETTINGS, fresh, datetime(2027, 1, 15, 8, 0))
    assert not due(SETTINGS, Progress("2027-01-15", {}), datetime(2027, 1, 15, 23, 0))
    assert due(SETTINGS, Progress("2027-01-14", {}), datetime(2027, 1, 15, 8, 5))


def test_load_settings_minimal_full_and_ignored_old_keys(tmp_path: Path) -> None:
    path = tmp_path / "digest.toml"
    assert load_settings(path) is None

    path.write_text('room = "daily"\nat = "08:00"\n')
    assert load_settings(path) == DigestSettings("daily", time(8, 0))

    path.write_text(
        'room = "daily"\n'
        'at = "08:30"\n'
        "markdown = true\n"
        'text_job = "digest"\n'
        'backlog = "anything"\n'
        "watch = 123\n"
        'rate_limit_sessions = ["invalid name!"]\n'
        "[next]\n"
        'alpha = "relative/path"\n'
        "[tasks]\n"
        'finished_command = ["/bin/true"]\n'
        'asked_field = "requested_by"\n'
        'asked_value = "operator"\n'
        'plan_command = ["old"]\n'
        'surplus_command = "bad"\n'
        "owner_field = 123\n"
        "order_field = 9\n"
    )
    loaded = load_settings(path)
    assert loaded == DigestSettings(
        room="daily",
        at=time(8, 30),
        markdown=True,
        text_job="digest",
        tasks=TaskSettings(
            finished=("/bin/true",),
            asked_field="requested_by",
            asked_value="operator",
            ignored_keys=("plan_command", "surplus_command", "owner_field", "order_field"),
        ),
        ignored_keys=(
            "backlog",
            "watch",
            "next",
            "rate_limit_sessions",
            "plan_command",
            "surplus_command",
            "owner_field",
            "order_field",
        ),
    )


@pytest.mark.parametrize(
    ("body", "match"),
    [
        pytest.param('room = "Bad"\nat = "08:00"\n', "expected room", id="bad-room"),
        pytest.param('room = "daily"\n', "expected room", id="missing-at"),
        pytest.param('at = "08:00"\n', "expected room", id="missing-room"),
        pytest.param('room = "daily"\nat = "25:00"\n', "expected room", id="bad-time"),
        pytest.param(
            'room = "daily"\nat = "08:00"\nmarkdown = "yes"\n', "expected room", id="md-str"
        ),
        pytest.param('room = "daily"\nat = "08:00"\nmarkdown = 1\n', "expected room", id="md-int"),
        pytest.param(
            'room = "daily"\nat = "08:00"\ntext_job = "Bad Name"\n', "text_job", id="bad-job"
        ),
        pytest.param('room = "daily"\nat = "08:00"\ntext_job = 1\n', "text_job", id="job-int"),
        pytest.param(
            'room = "daily"\nat = "08:00"\nextra = true\n', "expected room", id="extra-key"
        ),
        pytest.param('room = "daily"\nat = "08:00"\ntasks = 1\n', "tasks:", id="tasks-int"),
        pytest.param(
            'room = "daily"\nat = "08:00"\n[tasks]\n',
            "missing",
            id="tasks-missing-finished",
        ),
        pytest.param(
            'room = "daily"\nat = "08:00"\n[tasks]\nfinished_command = []\n',
            "tasks:",
            id="empty-finished",
        ),
        pytest.param(
            'room = "daily"\nat = "08:00"\n[tasks]\nfinished_command = ["/bin/true"]\nasked_field = "by"\n',
            "together",
            id="asked-field-only",
        ),
        pytest.param(
            'room = "daily"\nat = "08:00"\n[tasks]\nfinished_command = ["/bin/true"]\nasked_value = "op"\n',
            "together",
            id="asked-value-only",
        ),
        pytest.param(
            'room = "daily"\nat = "08:00"\n[tasks]\nfinished_command = ["/bin/true"]\n'
            'asked_field = "  "\nasked_value = "op"\n',
            "asked_field",
            id="blank-asked-field",
        ),
        pytest.param(
            'room = "daily"\nat = "08:00"\n[tasks]\nfinished_command = ["/bin/true"]\nunknown = "x"\n',
            "unexpected",
            id="tasks-unknown",
        ),
    ],
)
def test_load_settings_rejects_invalid_configs(tmp_path: Path, body: str, match: str) -> None:
    path = tmp_path / "digest.toml"
    path.write_text(body)
    with pytest.raises(ValueError, match=match):
        load_settings(path)


def test_merged_repos_counts_window_ties_short_list_collisions_and_read_cutoff() -> None:
    poll_ts = NOW_TS - 300
    stored = {
        "org/alpha": pull_list.Entry(
            poll_ts,
            True,
            (
                make_pull(1, "merged", SINCE_TS),
                make_pull(2, "merged", SINCE_TS + 1),
                make_pull(3, "merged", poll_ts),
                make_pull(4, "merged", poll_ts + 1),
                make_pull(5, "open", poll_ts - 10),
            ),
        ),
        "org/beta": pull_list.Entry(NOW_TS, True, (make_pull(1, "merged", NOW_TS - 10),)),
        "org/gamma": pull_list.Entry(NOW_TS, True, (make_pull(1, "merged", NOW_TS - 10),)),
        "org/delta": pull_list.Entry(NOW_TS, True, (make_pull(1, "merged", NOW_TS - 10),)),
        "org/epsilon": pull_list.Entry(NOW_TS, True, (make_pull(1, "merged", NOW_TS - 10),)),
        "org/zeta": pull_list.Entry(NOW_TS, True, (make_pull(1, "merged", NOW_TS - 10),)),
        "other/alpha": pull_list.Entry(NOW_TS, True, (make_pull(1, "merged", NOW_TS - 10),)),
    }
    found = merged_repos(stored, SINCE_TS, NOW_TS)
    assert found.total == 2
    assert found.repos == (("org/alpha", 2),)
    assert found.through == poll_ts
    assert found.incomplete is False

    synced = {
        "org/alpha": pull_list.Entry(
            NOW_TS,
            True,
            (
                make_pull(1, "merged", SINCE_TS),
                make_pull(2, "merged", SINCE_TS + 1),
                make_pull(3, "merged", NOW_TS),
                make_pull(4, "merged", NOW_TS + 1),
            ),
        ),
        "org/beta": pull_list.Entry(NOW_TS, True, (make_pull(1, "merged", NOW_TS - 10),)),
        "org/gamma": pull_list.Entry(NOW_TS, True, (make_pull(1, "merged", NOW_TS - 10),)),
        "org/delta": pull_list.Entry(NOW_TS, True, (make_pull(1, "merged", NOW_TS - 10),)),
        "org/epsilon": pull_list.Entry(NOW_TS, True, (make_pull(1, "merged", NOW_TS - 10),)),
        "org/zeta": pull_list.Entry(NOW_TS, True, (make_pull(1, "merged", NOW_TS - 10),)),
        "other/alpha": pull_list.Entry(NOW_TS, True, (make_pull(1, "merged", NOW_TS - 10),)),
    }
    ranked = merged_repos(synced, SINCE_TS, NOW_TS)
    assert ranked.total == 8
    assert ranked.repos == (
        ("org/alpha", 2),
        ("beta", 1),
        ("delta", 1),
        ("epsilon", 1),
        ("gamma", 1),
    )

    configured = merged_repos(
        {
            "org/one": pull_list.Entry(NOW_TS, True, (make_pull(1, "merged", NOW_TS),)),
            "org/extra": pull_list.Entry(NOW_TS, True, (make_pull(2, "merged", NOW_TS),)),
        },
        SINCE_TS,
        NOW_TS,
        configured=["org/one", "other/one", "org/missing"],
    )
    assert configured == MergedRepos(
        total=1, repos=(("org/one", 1),), readable=True, incomplete=True, through=NOW_TS
    )

    stale = merged_repos(
        {"org/one": pull_list.Entry(SINCE_TS - 10, True, (make_pull(1, "merged", SINCE_TS - 20),))},
        SINCE_TS,
        NOW_TS,
    )
    assert stale == MergedRepos(total=0, repos=(), incomplete=True, through=SINCE_TS)

    empty = merged_repos({}, SINCE_TS, NOW_TS, configured=["org/one"])
    assert empty == MergedRepos(total=0, repos=(), incomplete=True, through=SINCE_TS)


def test_listed_merges_reads_poll_toml_and_handles_missing_or_bad_files(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    state = tmp_path / "state"
    cfg.mkdir()
    state.mkdir()
    assert _cmd_clock_jobs.listed_merges(cfg, state, SINCE_TS, NOW_TS) is None

    (cfg / "poll.toml").write_text(
        'dev = "dev"\nmaintainer = "pat"\nalerts_room = "alerts"\n'
        '[repo."org/one"]\nowners = ["a"]\nreview = "author"\n'
        '[repo."org/two"]\nowners = ["a"]\nreview = "author"\n'
    )
    assert _cmd_clock_jobs.listed_merges(cfg, state, SINCE_TS, NOW_TS) == MergedRepos(
        0, (), readable=False
    )

    pull_list.save(
        state / pull_list.NAME,
        {
            "org/one": pull_list.Entry(
                NOW_TS - 60, True, (make_pull(1, "merged", NOW_TS - 120, repo="org/one"),)
            )
        },
        "dev",
        None,
    )
    found = _cmd_clock_jobs.listed_merges(cfg, state, SINCE_TS, NOW_TS)
    assert found == MergedRepos(
        total=1, repos=(("one", 1),), readable=True, incomplete=True, through=NOW_TS - 60
    )

    assert _cmd_clock_jobs.listed_merges(cfg, tmp_path / "wrong-dev", SINCE_TS, NOW_TS) == (
        MergedRepos(0, (), readable=False)
    )
    (state / pull_list.NAME).write_text("{corrupt")
    assert _cmd_clock_jobs.listed_merges(cfg, state, SINCE_TS, NOW_TS) == MergedRepos(
        0, (), readable=False
    )
    pull_list.save(state / pull_list.NAME, {}, "other-dev", None)
    assert _cmd_clock_jobs.listed_merges(cfg, state, SINCE_TS, NOW_TS) == MergedRepos(
        0, (), readable=False
    )
    (cfg / "poll.toml").write_text("[broken")
    assert _cmd_clock_jobs.listed_merges(cfg, state, SINCE_TS, NOW_TS) == MergedRepos(
        0, (), readable=False
    )


def test_latest_job_text_handles_all_run_outcomes_and_legacy_schema(tmp_path: Path) -> None:
    missing_dir = tmp_path / "no-db"
    missing_dir.mkdir()
    assert _cmd_clock_jobs.latest_job_text(missing_dir, "digest", SINCE_TS, NOW_TS).problem == (
        "no successful run since the last digest"
    )

    no_table = tmp_path / "no-table"
    with dispatch.transaction(no_table, initialize=True):
        pass
    assert _cmd_clock_jobs.latest_job_text(no_table, "digest", SINCE_TS, NOW_TS).problem == (
        "no successful run since the last digest"
    )

    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / "dispatch.sqlite3").write_text("not sqlite")
    assert _cmd_clock_jobs.latest_job_text(corrupt_dir, "digest", SINCE_TS, NOW_TS).problem == (
        "the job result could not be read"
    )

    ok_dir = tmp_path / "ok"
    make_job_db(
        ok_dir,
        [
            ("digest", "succeeded", "succeeded", "old text", SINCE_TS, SINCE_TS - 10, ""),
            ("digest", "succeeded", "succeeded", "item run", NOW_TS - 10, NOW_TS - 20, "k"),
            ("digest", "succeeded", "succeeded", "fresh summary", NOW_TS - 50, NOW_TS - 60, ""),
            ("other", "succeeded", "succeeded", "wrong job", NOW_TS - 5, NOW_TS - 10, ""),
        ],
    )
    assert _cmd_clock_jobs.latest_job_text(ok_dir, "digest", SINCE_TS, NOW_TS) == JobText(
        text="fresh summary"
    )

    legacy_dir = tmp_path / "legacy"
    with dispatch.transaction(legacy_dir, initialize=True) as db:
        db.execute(
            "CREATE TABLE job_runs ("
            "run_id TEXT PRIMARY KEY, job TEXT, state TEXT, finish_outcome TEXT, "
            "result_text TEXT, ended_at INTEGER, created_at INTEGER)"
        )
        db.execute(
            "INSERT INTO job_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("r1", "digest", "succeeded", "succeeded", "legacy ok", NOW_TS - 5, NOW_TS - 10),
        )
    assert _cmd_clock_jobs.latest_job_text(legacy_dir, "digest", SINCE_TS, NOW_TS) == JobText(
        text="legacy ok"
    )

    failed_dir = tmp_path / "failed"
    make_job_db(
        failed_dir,
        [
            ("digest", "succeeded", "succeeded", "earlier good", NOW_TS - 100, NOW_TS - 110, ""),
            ("digest", "failed", "failed", "boom", NOW_TS - 10, NOW_TS - 20, ""),
        ],
    )
    assert (
        _cmd_clock_jobs.latest_job_text(failed_dir, "digest", SINCE_TS, NOW_TS).problem
        == "the latest run failed"
    )

    forced_dir = tmp_path / "forced"
    make_job_db(
        forced_dir,
        [("digest", "forced", None, None, NOW_TS - 10, NOW_TS - 20, "")],
    )
    assert (
        _cmd_clock_jobs.latest_job_text(forced_dir, "digest", SINCE_TS, NOW_TS).problem
        == "the latest run failed"
    )

    null_dir = tmp_path / "null"
    make_job_db(
        null_dir,
        [("digest", "succeeded", "succeeded", None, NOW_TS - 10, NOW_TS - 20, "")],
    )
    assert (
        _cmd_clock_jobs.latest_job_text(null_dir, "digest", SINCE_TS, NOW_TS).problem
        == "the job result could not be read"
    )

    long_text = "x" * (JOB_TEXT_LIMIT + 1)
    long_dir = tmp_path / "long"
    make_job_db(
        long_dir,
        [("digest", "succeeded", "succeeded", long_text, NOW_TS - 10, NOW_TS - 20, "")],
    )
    assert _cmd_clock_jobs.latest_job_text(long_dir, "digest", SINCE_TS, NOW_TS) == JobText(
        text=long_text
    )

    empty_dir = tmp_path / "empty"
    make_job_db(
        empty_dir,
        [("digest", "succeeded", "succeeded", "   \n  ", NOW_TS - 10, NOW_TS - 20, "")],
    )
    assert (
        _cmd_clock_jobs.latest_job_text(empty_dir, "digest", SINCE_TS, NOW_TS).problem
        == "the job result is empty"
    )
    assert job_text_section(JobText(text="[r]: https://example.com\n"), markdown=True) == [
        "Summary text missing (the job result is empty)."
    ]


def test_summarize_usage_covers_complete_incomplete_partial_stale_and_missing() -> None:
    doc = usage_doc(
        rows=[
            usage_row("spore", 5_000_000, 12.5, cost_partial=True),
            usage_row("leads", 2_000_000, 4.25),
            usage_row(None, 500, None),
            usage_row("stewards", 9_000_000, 99.0, day="2027-01-13"),
        ],
        coverage=[
            {"day": "2027-01-13", "harness": "claude", "complete": False, "reason": "source_gap"},
            {"day": "2027-01-14", "harness": "claude", "complete": True, "reason": None},
        ],
    )
    summary = summarize_usage(doc, now=NOW, incomplete_days=frozenset({"2027-01-13"}))
    assert summary.status == "ok"
    assert summary.day == "2027-01-14"
    assert summary.incomplete is True
    assert summary.cost_partial is True
    assert summary.total_tokens == 7_000_500
    assert summary.total_cost == pytest.approx(16.75)
    assert summary.groups == (
        GroupUsage("spore", 5_000_000, 12.5, True),
        GroupUsage("leads", 2_000_000, 4.25, False),
        GroupUsage("unattributed", 500, None, True),
    )

    clean = summarize_usage(
        usage_doc(rows=[usage_row("spore", 1000, 0.5)]),
        now=NOW,
        incomplete_days=frozenset({"2027-01-13"}),
    )
    assert clean.incomplete is False

    attr_bad = summarize_usage(
        usage_doc(rows=[usage_row("spore", 1000, 0.5)]),
        now=NOW,
        incomplete_days=frozenset({"2027-01-14"}),
    )
    assert attr_bad.incomplete is True

    cov_bad = summarize_usage(
        usage_doc(
            rows=[usage_row("spore", 1000, 0.5)],
            coverage=[
                {
                    "day": "2027-01-14",
                    "harness": "claude",
                    "complete": False,
                    "reason": "missing_usage",
                }
            ],
        ),
        now=NOW,
    )
    assert cov_bad.incomplete is True

    assert summarize_usage(usage_doc(status="stale", days=["2027-01-13"]), now=NOW) == UsageSummary(
        "stale", day="2027-01-14"
    )
    assert summarize_usage(usage_doc(status="missing", days=[]), now=NOW) == UsageSummary(
        "missing", day="2027-01-14"
    )
    assert summarize_usage(
        usage_doc(status="unconfigured", zone=None, days=[]), now=NOW
    ) == UsageSummary("unconfigured", day=None)
    assert summarize_usage(usage_doc(status="paused", days=[]), now=NOW) == UsageSummary(
        "paused", day="2027-01-14"
    )
    assert summarize_usage(usage_doc(status="unreadable", days=[]), now=NOW) == UsageSummary(
        "unreadable", day="2027-01-14"
    )


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (0, "0"),
        (999, "999"),
        (1_000, "1.0k"),
        (999_949, "999.9k"),
        (999_950, "1.0M"),
        (999_949_999, "999.9M"),
        (999_950_000, "1.0B"),
    ],
)
def test_format_tokens_boundaries(count: int, expected: str) -> None:
    assert format_tokens(count) == expected


@pytest.mark.parametrize(
    ("cost", "tokens", "expected"),
    [
        (None, 0, "$0.00"),
        (None, 100, "unpriced"),
        (0.0, 100, "$0.00"),
        (0.004, 100, "<$0.01"),
        (12.345, 100, "$12.35"),
    ],
)
def test_format_cost(cost: float | None, tokens: int, expected: str) -> None:
    assert format_cost(cost, tokens) == expected


def test_escaping_neutralizes_html_links_images_fences_and_backslashes() -> None:
    raw_field = "my_repo\\a|b [x](https://evil.test) <script>*!#`~"
    assert escape_field(raw_field, markdown=True) == (
        "my\\_repo\\\\a\\|b x &lt;script&gt;\\*\\!\\#\\`\\~"
    )
    assert escape_field(raw_field, markdown=False) == "my_repo\\a|b x <script>*!#`~"

    job_raw = (
        "## Major features delivered\n"
        "- Shipped [parser](https://example.com/pr/1) and ![pic](https://example.com/a.png).\n"
        '- Avoid <a href="https://evil.test">click</a> & raw https://example.org/x.\n'
        "- Ref [item][r].\n\n"
        "[r]: https://example.net/ref\n"
    )
    assert sanitize_job_text(job_raw, markdown=True) == (
        "## Major features delivered\n"
        "- Shipped parser and pic.\n"
        '- Avoid &lt;a href="(link removed)"&gt;click&lt;/a&gt; &amp; raw (link removed).\n'
        "- Ref item."
    )

    tricky = (
        '[Titled](https://example.com/r "v1.2") and '
        '![alt [1]](//evil.example/a.png "t") and '
        "[Esc](https\\://evil.example/phish ) and "
        "[[[[[[Deep]]]]]](x)(x)(x)(x)(x)(https\\://evil.example) and "
        "_www.evil.example/phish_ and _mailto:a@evil.example_\n"
        "![](x)[s]:\nhttps\\://evil.example/ref\n"
        "[s] and ![s]"
    )
    cleaned_tricky = sanitize_job_text(tricky, markdown=True)
    assert cleaned_tricky == (
        "Titled and alt [1] and Esc and Deep and _(link removed)_ and _(link removed)_\ns and s"
    )
    assert sanitize_job_text("a](b ![c d][e", markdown=True) == "a] (b ! [c d] [e"

    assert sanitize_job_text("Check x < 5 and [docs](https://example.com).", markdown=False) == (
        "Check x < 5 and docs."
    )
    assert sanitize_job_text("```python\nx = 1", markdown=True) == "```python\nx = 1\n```"
    assert sanitize_job_text("- item\n  ```python\n  x = 1", markdown=True) == (
        "- item\n  ```python\n  x = 1\n  ```"
    )
    oversized_fence = sanitize_job_text("```" + "a" * 2000, markdown=True)
    assert len(oversized_fence) == JOB_TEXT_LIMIT
    assert oversized_fence.endswith("\n```\n…")
    assert sanitize_job_text("`" * 1001 + "\nx", markdown=True) == "…"
    assert truncate_lines("```python\n" + "a" * 1988, 2000, close_fences=True) == (
        "```python\n```\n…"
    )

    ref_and_escape_cases = [
        "- [Click here]: \\/\\/evil.example/phish\n\n[Click here]",
        "[\nr]: //evil.example/\n\n[Click here][\nr]",
        "[Click \\] here]: www\\.evil.example/phish\n\n[Click \\] here]",
        "- [Open]: tg:resolve?domain=evil\n\n[Open]",
        "[a](" * 25 + "x" * 350 + "\n[Click](//evil.example/)",
        '[Click](//evil.example/ (say "hi))',
        "[a \\] b](https://example.com)",
    ]
    for case in ref_and_escape_cases:
        cleaned_md = sanitize_job_text(case, markdown=True)
        cleaned_plain = sanitize_job_text(case, markdown=False)
        assert "evil.example" not in cleaned_md
        assert "evil.example" not in cleaned_plain
        assert "example.com" not in cleaned_plain
        assert "](//" not in cleaned_plain
        assert "][" not in cleaned_md
    assert sanitize_job_text('[r]: https://example.com "title"\n(Next item)', markdown=True) == (
        "(Next item)"
    )

    nested_payload = "[" * 40_000 + "]" * 40_000
    started = monotonic_time.monotonic()
    assert sanitize_job_text(nested_payload, markdown=True) == "[" * (JOB_TEXT_LIMIT - 1) + "…"
    assert sanitize_job_text("[" * 20_000 + "a" * 100_000 + "][x]" * 20_000, markdown=True) == (
        "a" * (JOB_TEXT_LIMIT - 1) + "…"
    )
    assert monotonic_time.monotonic() - started < 5.0

    first_line = "a" * 1200
    second_line = "b" * 790
    third_line = "c" * 100
    cut = sanitize_job_text(f"{first_line}\n{second_line}\n\n{third_line}", markdown=False)
    assert cut == f"{first_line}\n{second_line}\n…"
    assert len(cut) <= JOB_TEXT_LIMIT

    assert truncate_lines("a\n\nb\nc", 4) == "a\n…"
    assert (
        truncate_lines("```py\nline1\nline2\n```", 17, close_fences=True) == "```py\nline1\n```\n…"
    )
    assert truncate_lines("x" * 20 + "<" + "y" * 20, 23) == "x" * 20 + "<y…"
    assert truncate_lines("a" * 10 + "&lt;" + "b" * 10, 13) == "a" * 10 + "…"


def test_compose_plain_markdown_incomplete_overflow_and_message_limit() -> None:
    sources = Sources(
        tasks=TaskCounts(done=4, asked=2),
        merges=MergedRepos(total=6, repos=(("alpha", 4), ("beta", 2))),
        job_text=JobText(
            text="## Major features delivered\n- Short digest.\n\n## Decisions\n- None."
        ),
        usage=UsageSummary(
            status="ok",
            day="2027-01-14",
            incomplete=False,
            total_tokens=1_500_000,
            total_cost=12.34,
            groups=(GroupUsage("spore", 1_000_000, 8.0), GroupUsage("leads", 500_000, 4.34)),
        ),
    )
    assert compose(sources, NOW, markdown=False) == (
        "Slime Mold, Friday 2027-01-15\n\n"
        "Numbers\n"
        "Tasks done: 4 (2 asked for by operator)\n"
        "Merged pull requests by the agents: 6\n"
        "- alpha: 4\n"
        "- beta: 2\n\n"
        "## Major features delivered\n"
        "- Short digest.\n\n"
        "## Decisions\n"
        "- None.\n\n"
        "Usage (2027-01-14)\n"
        "Total: 1.5M tokens, $12.34\n"
        "- spore: 1.0M tokens, $8.00\n"
        "- leads: 500.0k tokens, $4.34"
    )
    md = compose(sources, NOW, markdown=True)
    assert md.startswith("# Slime Mold, Friday 2027-01-15\n\n## Numbers\n- **Tasks done:** 4")
    assert "## Usage (2027-01-14)\n**Total:** 1.5M tokens, $12.34" in md

    unreadable = compose(
        Sources(
            merges=MergedRepos(0, (), readable=False),
            usage=UsageSummary(status="unconfigured"),
        ),
        NOW,
    )
    assert "Merged pull requests by the agents: unavailable" in unreadable
    assert "Usage: not configured" in unreadable
    assert "Usage (2027-01-14): unavailable (paused)" in compose(
        Sources(usage=UsageSummary(status="paused", day="2027-01-14")), NOW
    )
    assert "Usage (2027-01-14): unavailable (unreadable)" in compose(
        Sources(usage=UsageSummary(status="unreadable", day="2027-01-14")), NOW
    )

    partial = compose(
        Sources(
            merges=MergedRepos(1, (("alpha", 1),), incomplete=True),
            usage=UsageSummary(
                status="ok",
                day="2027-01-14",
                incomplete=True,
                total_tokens=1_100,
                total_cost=2.0,
                cost_partial=True,
                groups=tuple(
                    GroupUsage(f"g{i}", 100, 0.2 if i == 0 else None, cost_partial=(i == 0))
                    for i in range(11)
                ),
            ),
        ),
        NOW,
    )
    assert "Merged pull requests by the agents: 1 (incomplete)" in partial
    assert "Usage (2027-01-14, incomplete)" in partial
    assert "Total: 1.1k tokens, $2.00 (partial)" in partial
    assert "- g0: 100 tokens, $0.20 (partial)" in partial
    assert "and 1 more group" in partial

    expanding = Sources(
        tasks=TaskCounts(done=0),
        merges=MergedRepos(total=0, repos=()),
        job_text=JobText(text="<" * 1200),
        usage=UsageSummary(status="ok", day="2027-01-14", total_tokens=0),
    )
    guarded = compose(expanding, NOW, markdown=True)
    assert len(guarded) <= MESSAGE_LIMIT
    assert "&amp;lt;" not in guarded
    assert guarded.endswith("…\n\n## Usage (2027-01-14)\n**Total:** 0 tokens, $0.00")

    crowded = Sources(
        tasks=TaskCounts(done=0),
        merges=MergedRepos(total=0, repos=()),
        job_text=JobText(text="line one\n" + ("y" * 900) + "\n" + ("z" * 900)),
        usage=UsageSummary(
            status="ok",
            day="2027-01-14",
            total_tokens=100,
            total_cost=1.0,
            groups=tuple(GroupUsage(f"g{i}_" + "a" * 300, 10, 0.1) for i in range(10)),
        ),
    )
    trimmed = compose(crowded, NOW, markdown=True)
    assert len(trimmed) <= MESSAGE_LIMIT
    assert "…" in trimmed
    assert "&amp;" not in trimmed

    assert (
        len(
            compose(
                Sources(
                    usage=UsageSummary(
                        status="ok",
                        day="2027-01-14",
                        total_tokens=100,
                        total_cost=1.0,
                        groups=tuple(GroupUsage("g_" + "a" * 400, 10, 0.1) for _ in range(10)),
                    )
                ),
                NOW,
                markdown=True,
            )
        )
        <= MESSAGE_LIMIT
    )


def test_day_without_tasks_or_merges_and_missing_job_text() -> None:
    text = compose(
        Sources(
            tasks=TaskCounts(done=0, asked=0),
            merges=MergedRepos(total=0, repos=()),
            job_text=JobText(problem="no successful run since the last digest"),
            usage=UsageSummary(status="stale", day="2027-01-14"),
        ),
        NOW,
    )
    assert "Tasks done: 0 (0 asked for by operator)" in text
    assert "Merged pull requests by the agents: 0" in text
    assert "Summary text missing (no successful run since the last digest)." in text
    assert "Usage (2027-01-14): missing (not refreshed yet)" in text


def test_progress_round_trip_and_older_build_compatibility(tmp_path: Path) -> None:
    path = tmp_path / "digest.json"
    plain_pending = Pending("2027-01-15", "digest", "hello", {"reviewed-merges": ["o/r#1"]})
    save_progress(path, Progress("2027-01-14", {}, plain_pending))
    raw = json.loads(path.read_text())
    assert "last_at" not in raw
    assert "merges_at" not in raw
    assert "markdown" not in raw["pending"]
    assert "drafted_at" not in raw["pending"]
    assert "merges_at" not in raw["pending"]
    assert load_progress(path) == Progress("2027-01-14", {}, plain_pending)

    full_pending = Pending(
        "2027-01-15",
        "digest",
        "# Hello",
        {"k": ["v"]},
        task_batch=BATCH_HEX,
        markdown=True,
        drafted_at=NOW_TS,
        merges_at=SINCE_TS + 10,
    )
    save_progress(
        path,
        Progress("2027-01-14", {"k": ["v"]}, full_pending, last_at=SINCE_TS, merges_at=SINCE_TS),
    )
    raw_full = json.loads(path.read_text())
    assert raw_full["last_at"] == SINCE_TS
    assert raw_full["merges_at"] == SINCE_TS
    assert raw_full["pending"]["markdown"] is True
    assert raw_full["pending"]["drafted_at"] == NOW_TS
    assert raw_full["pending"]["merges_at"] == SINCE_TS + 10
    assert raw_full["pending"]["task_batch"] == BATCH_HEX
    assert load_progress(path) == Progress(
        "2027-01-14", {"k": ["v"]}, full_pending, last_at=SINCE_TS, merges_at=SINCE_TS
    )


@pytest.mark.parametrize(
    "payload",
    [
        "{not-json",
        json.dumps({"sent": 1, "seen": {}}),
        json.dumps({"sent": None, "seen": "bad"}),
        json.dumps({"sent": None, "seen": {}, "last_at": True}),
        json.dumps({"sent": None, "seen": {}, "last_at": -1}),
        json.dumps({"sent": None, "seen": {}, "merges_at": "1"}),
        json.dumps({"sent": None, "seen": {}, "pending": {"date": "2027-01-15"}}),
        json.dumps(
            {
                "sent": None,
                "seen": {},
                "pending": {
                    "date": "2027-01-15",
                    "room": "d",
                    "text": "x",
                    "seen": {},
                    "task_batch": "not-hex",
                },
            }
        ),
        json.dumps(
            {
                "sent": None,
                "seen": {},
                "pending": {
                    "date": "2027-01-15",
                    "room": "d",
                    "text": "x",
                    "seen": {},
                    "markdown": "yes",
                },
            }
        ),
        json.dumps(
            {
                "sent": None,
                "seen": {},
                "pending": {
                    "date": "2027-01-15",
                    "room": "d",
                    "text": "x",
                    "seen": {},
                    "drafted_at": False,
                },
            }
        ),
    ],
)
def test_load_progress_rejects_corrupt_state_and_leaves_file_alone(
    tmp_path: Path, payload: str
) -> None:
    path = tmp_path / "digest.json"
    path.write_text(payload)
    with pytest.raises(ValueError, match="unreadable digest state"):
        load_progress(path)
    assert path.read_text() == payload


def test_draft_clears_old_seen_keys_and_records_merges_at() -> None:
    existing = Progress("2027-01-14", {"reviewed-merges": ["o/r#1"]}, last_at=SINCE_TS)
    settings = DigestSettings("daily", time(8, 0), markdown=True)
    drafted = draft(
        settings,
        existing,
        Sources(
            tasks=TaskCounts(done=1),
            merges=MergedRepos(2, (("alpha", 2),), through=NOW_TS - 300),
        ),
        NOW,
    )
    assert drafted.pending is not None
    assert drafted.pending.seen == {}
    assert drafted.pending.markdown is True
    assert drafted.pending.drafted_at == NOW_TS
    assert drafted.pending.merges_at == NOW_TS - 300
    assert drafted.last_at == SINCE_TS

    anchored = draft(
        settings,
        Progress(None, {}),
        Sources(merges=MergedRepos(0, (), readable=False)),
        NOW,
    )
    assert anchored.pending is not None
    assert anchored.pending.merges_at == SINCE_TS


def test_send_passes_markdown_flag_only_when_enabled(tmp_path: Path) -> None:
    log = tmp_path / "argv.jsonl"
    sender = tmp_path / "sender"
    sender.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "print(json.dumps({'ok': True}))\n"
    )
    sender.chmod(0o700)
    send("daily", Alert("k1", "plain", 0), {}, command=str(sender), markdown=False)
    send("daily", Alert("k2", "# md", 0), {}, command=str(sender), markdown=True)
    first, second = [json.loads(line) for line in log.read_text().splitlines()]
    assert first == ["send", "daily", "--from", "slimemold", "--key", "k1", "--json"]
    assert second == ["send", "daily", "--from", "slimemold", "--key", "k2", "--markdown", "--json"]


def test_undelivered_old_digest_goes_first_and_only_one_digest_per_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "cfg/slimemold"
    state = tmp_path / "state"
    config.mkdir(parents=True)
    state.mkdir()
    (config / "digest.toml").write_text('room = "daily"\nat = "08:00"\nmarkdown = true\n')
    legacy = Pending(
        "2027-01-14",
        "daily",
        "old part 1",
        {"reviewed-merges": ["o/r#1"]},
        follow_up="old part 2",
    )
    save_progress(state / "digest.json", Progress("2027-01-13", {}, legacy))
    sent: list[tuple[str, str, str, bool]] = []

    def record(
        room: str, alert: Alert, *args: object, markdown: bool = False, **kwargs: object
    ) -> None:
        sent.append((room, alert.key, alert.text, markdown))

    monkeypatch.setattr(_cmd_common, "send", record)
    paths = _cmd_common.ClockPaths(tmp_path, config.parent, state, {"PATH": os.defpath})
    _cmd_clock_jobs.deliver_digest(paths, datetime(2027, 1, 15, 8, 5))
    _cmd_clock_jobs.deliver_digest(paths, datetime(2027, 1, 15, 9, 5))
    assert sent == [
        ("daily", "slimemold-digest-2027-01-14", "old part 1", False),
        ("daily", "slimemold-digest-2027-01-14-report", "old part 2", False),
    ]
    saved = load_progress(state / "digest.json")
    assert saved is not None
    assert saved.sent == "2027-01-15"
    assert saved.pending is None
    assert saved.seen == {"reviewed-merges": ["o/r#1"]}
    assert saved.last_at is not None


def test_undeliverable_digest_keeps_prior_cursors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "cfg/slimemold"
    state = tmp_path / "state"
    config.mkdir(parents=True)
    state.mkdir()
    (config / "digest.toml").write_text('room = "daily"\nat = "08:00"\n')
    save_progress(
        state / "digest.json",
        Progress(
            "2027-01-14",
            {"reviewed-merges": ["o/r#1"]},
            last_at=SINCE_TS,
            merges_at=SINCE_TS - 60,
        ),
    )

    def refuse(*args: object, **kwargs: object) -> None:
        raise Retained("undeliverable", "nope")

    monkeypatch.setattr(_cmd_common, "send", refuse)
    paths = _cmd_common.ClockPaths(tmp_path, config.parent, state, {"PATH": os.defpath})
    _cmd_clock_jobs.deliver_digest(paths, datetime(2027, 1, 15, 8, 5))
    saved = load_progress(state / "digest.json")
    assert saved is not None
    assert saved.last_at == SINCE_TS
    assert saved.merges_at == SINCE_TS - 60
    assert saved.seen == {}


def test_digest_sources_reads_real_usage_report_and_legacy_attribution_warning(
    tmp_path: Path,
) -> None:
    config = tmp_path / "cfg/slimemold"
    state = tmp_path / "state"
    config.mkdir(parents=True, mode=0o700)
    state.mkdir(mode=0o700)
    (config / "digest.toml").write_text('room = "daily"\nat = "08:00"\n')
    (config / "usage.toml").write_text(
        f'zone = "UTC"\nat = "07:00"\n[roots]\nclaude = {json.dumps(str(tmp_path / "claude"))}\n'
    )
    report = {
        "schema_version": 1,
        "status": "ok",
        "generated_at": NOW_TS - 3600,
        "zone": "UTC",
        "days": ["2027-01-14"],
        "warnings": ["attribution_incomplete"],
        "rows": [
            {
                "day": "2027-01-14",
                "agent": "lead-a",
                "project": "p",
                "harness": "claude",
                "model": "m",
                "input": 2000,
                "output": 500,
                "cache_read": 0,
                "cache_write": 0,
                "cost": 1.25,
                "cost_partial": False,
            }
        ],
        "coverage": [
            {
                "day": "2027-01-14",
                "harness": "claude",
                "complete": True,
                "reason": None,
                "excluded_sessions": 0,
            }
        ],
    }
    report_path = state / "usage-report.json"
    report_path.write_text(json.dumps(report))
    report_path.chmod(0o600)
    paths = _cmd_common.ClockPaths(tmp_path, config.parent, state, {"PATH": os.defpath})
    settings = load_settings(config / "digest.toml")
    assert settings is not None
    sources = _cmd_clock_jobs.digest_sources(
        paths, config / "digest.toml", settings, None, NOW, reserved=None, write_tasks=False
    )
    assert sources.usage is not None
    assert sources.usage.status == "ok"
    assert sources.usage.incomplete is True
    assert sources.usage.groups == (GroupUsage("spore", 2500, 1.25, False),)

    (config / "digest-tasks.toml").write_text("[broken")
    bad_tasks = _cmd_clock_jobs.digest_sources(
        paths, config / "digest.toml", settings, None, NOW, reserved=None, write_tasks=False
    )
    assert bad_tasks.tasks == TaskCounts(0, readable=False)


def test_deliver_digest_hands_off_merges_at_and_keeps_it_when_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "cfg/slimemold"
    state = tmp_path / "state"
    config.mkdir(parents=True)
    state.mkdir()
    (config / "digest.toml").write_text('room = "daily"\nat = "08:00"\n')
    (config / "poll.toml").write_text(
        'dev = "dev"\nmaintainer = "pat"\nalerts_room = "alerts"\n'
        '[repo."org/one"]\nowners = ["a"]\nreview = "author"\n'
    )
    day1 = datetime(2027, 1, 14, 8, 5, tzinfo=UTC)
    day1_ts = int(day1.timestamp())
    t1 = day1_ts - 600
    pull_list.save(state / pull_list.NAME, {"org/one": pull_list.Entry(t1, True, ())}, "dev", None)
    sent: list[str] = []
    monkeypatch.setattr(
        _cmd_common,
        "send",
        lambda room, alert, *a, **k: sent.append(alert.text),
    )
    paths = _cmd_common.ClockPaths(tmp_path, config.parent, state, {"PATH": os.defpath})
    _cmd_clock_jobs.deliver_digest(paths, day1)
    saved1 = load_progress(state / "digest.json")
    assert saved1 is not None
    assert saved1.merges_at == t1
    assert saved1.last_at == day1_ts

    day2 = datetime(2027, 1, 15, 8, 5, tzinfo=UTC)
    day2_ts = int(day2.timestamp())
    (state / pull_list.NAME).write_text("{corrupt")
    drafted_unreadable = draft(
        DigestSettings("daily", time(8, 0)),
        saved1,
        Sources(merges=MergedRepos(0, (), readable=False)),
        day2,
    )
    assert drafted_unreadable.pending is not None
    assert drafted_unreadable.pending.merges_at == t1

    pull_list.save(
        state / pull_list.NAME,
        {
            "org/one": pull_list.Entry(
                day2_ts - 60, True, (make_pull(1, "merged", t1 + 10, repo="org/one"),)
            )
        },
        "dev",
        None,
    )
    _cmd_clock_jobs.deliver_digest(paths, day2)
    assert "Merged pull requests by the agents: 1" in sent[-1]
    assert "- one: 1" in sent[-1]
    saved2 = load_progress(state / "digest.json")
    assert saved2 is not None
    assert saved2.merges_at == day2_ts - 60


def test_cli_digest_prints_without_sending_or_storing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Fixed(datetime):
        @classmethod
        def now(cls, tz: object = None) -> "Fixed":
            return cls.fromtimestamp(NOW_TS, UTC)

    monkeypatch.setattr(_cmd_common, "datetime", Fixed)
    config = tmp_path / "cfg/slimemold"
    state = tmp_path / "state"
    config.mkdir(parents=True)
    state.mkdir()
    (config / "digest.toml").write_text(
        'room = "daily"\nat = "23:59"\ntext_job = "digest"\nrate_limit_sessions = ["sample"]\n'
    )
    make_job_db(
        state,
        [
            (
                "digest",
                "succeeded",
                "succeeded",
                "Major features delivered\n- Added.",
                NOW_TS - 60,
                NOW_TS - 120,
                "",
            )
        ],
    )
    monkeypatch.setattr(_cmd_common, "send", lambda *a, **k: pytest.fail("must not send"))
    code = cli.main(["digest", "--config", str(config / "digest.toml"), "--state-dir", str(state)])
    assert code == 0
    captured = capsys.readouterr()
    assert "Major features delivered" in captured.out
    assert "old-key-ignored" in captured.err
    assert "rate_limit_sessions" in captured.err
    assert not (state / "digest.json").exists()
    assert not (state / "digest-tasks.json").exists()
    assert not (state / "digest-tasks-day").exists()

    pending = Pending("2027-01-15", "daily", "part 1", {}, follow_up="part 2")
    save_progress(state / "digest.json", Progress(None, {}, pending))
    assert (
        cli.main(["digest", "--config", str(config / "digest.toml"), "--state-dir", str(state)])
        == 0
    )
    assert capsys.readouterr().out.strip() == "part 1\n\npart 2"


def test_cli_digest_errors_on_missing_config_bad_flags_and_corrupt_fence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.toml"
    state = tmp_path / "state"
    state.mkdir()
    assert cli.main(["digest", "--config", str(missing), "--state-dir", str(state)]) == 1
    assert "slimemold digest:" in capsys.readouterr().err

    assert cli.main(["digest", "--as-clock", "--state-dir", str(state)]) == 1
    assert "--as-clock" in capsys.readouterr().err

    cfg = tmp_path / "digest.toml"
    cfg.write_text('room = "daily"\nat = "08:00"\n')
    (state / "digest-tasks-day").write_text("bad-date\n")
    assert cli.main(["digest", "--config", str(cfg), "--state-dir", str(state)]) == 1
    assert "unreadable digest task day" in capsys.readouterr().err


def test_cli_digest_as_clock_reads_service_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    service_home = tmp_path / "svc"
    config = service_home / ".config/slimemold"
    state = service_home / ".local/state/slimemold/clock"
    config.mkdir(parents=True, mode=0o700)
    state.mkdir(parents=True, mode=0o700)
    (config / "digest.toml").write_text('room = "daily"\nat = "08:00"\n')
    (config / "usage.toml").write_text(
        f'zone = "UTC"\nat = "07:00"\n[roots]\nclaude = {json.dumps(str(tmp_path / "claude"))}\n'
    )
    monkeypatch.setattr(service_policy, "service_home", lambda: service_home)
    monkeypatch.setattr(clock_install, "SYSTEM_AGENTS", tmp_path / "system-agents")
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("paused", "test pause"),
    )
    monkeypatch.setenv("HOME", str(tmp_path / "alt-home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "alt-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "alt-state"))
    assert cli.main(["digest", "--as-clock"]) == 0
    out = capsys.readouterr().out
    assert "Slime Mold," in out
    assert ": unavailable (paused)" in out
