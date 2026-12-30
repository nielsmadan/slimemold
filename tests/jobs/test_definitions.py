import time
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from slimemold.jobs import definitions
from slimemold.jobs.definitions import (
    MAX_MANIFEST_BYTES,
    MAX_ROLE_BYTES,
    cron_matches_between,
    load_jobs,
    next_cron_minute,
)
from slimemold.scheduler.schedule import Cron
from slimemold.spores.dispatch import MAX_BRIEF_BYTES

PROFILES = """[agy]
harness = "antigravity"
model = "gemini"
effort = "medium"

[codex_mid]
harness = "codex"
model = "gpt-5"
effort = "medium"

[claude_mid]
harness = "claude"
model = "sonnet"
effort = "medium"
"""

LEVELS = """[mid]
google = "agy"
openai = "codex_mid"
anthropic = "claude_mid"

[agy_only]
google = "agy"
"""


def make_root(tmp_path: Path, *, with_jobs: bool = True) -> Path:
    spores = tmp_path / "spores"
    spores.mkdir(parents=True)
    (spores / "profiles.toml").write_text(PROFILES, encoding="utf-8")
    (spores / "levels.toml").write_text(LEVELS, encoding="utf-8")
    if with_jobs:
        jobs = tmp_path / "jobs"
        jobs.mkdir()
        (jobs / "AGENTS.md").write_text("# Jobs\n\nFollow the brief.\n", encoding="utf-8")
    return tmp_path


def write_job(
    root: Path,
    name: str,
    manifest: str,
    brief: str | None = "Run the check and file the result.\n",
) -> Path:
    folder = root / "jobs" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "job.toml").write_text(manifest, encoding="utf-8")
    if brief is not None:
        (folder / "brief.md").write_text(brief, encoding="utf-8")
    return folder


def epoch_minute(  # noqa: PLR0913
    year: int, month: int, day: int, hour: int, minute: int, *, zone: str
) -> int:
    tz = ZoneInfo(zone)
    return int(datetime(year, month, day, hour, minute, tzinfo=tz).timestamp() // 60)


def test_absent_jobs_dir_is_not_present(tmp_path: Path) -> None:
    root = make_root(tmp_path, with_jobs=False)
    loaded = load_jobs(root)
    assert loaded.present is False
    assert loaded.jobs == {}
    assert loaded.errors == ()


def test_valid_cron_trigger_and_both_jobs(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    write_job(
        root,
        "nightly",
        'level = "mid"\nproject = "widgets"\nlimit = 30\ncron = "15 3 * * *"\n',
    )
    write_job(
        root,
        "watcher",
        'level = "mid"\nproject = "widgets"\npriority = "high"\nlimit = 10\n'
        '[trigger]\ncommand = ["/bin/echo", "ok"]\nevery = 5\n',
    )
    write_job(
        root,
        "hybrid",
        'level = "mid"\nproject = "widgets"\nlimit = 20\ncron = "0 * * * *"\n'
        '[trigger]\ncommand = ["poll-items"]\nevery = 15\n',
    )

    loaded = load_jobs(root)
    assert loaded.present is True
    assert loaded.errors == ()
    assert set(loaded.jobs) == {"nightly", "watcher", "hybrid"}
    assert loaded.jobs["nightly"].cron_expr == "15 3 * * *"
    assert loaded.jobs["nightly"].cron is not None
    assert loaded.jobs["nightly"].trigger is None
    assert loaded.jobs["nightly"].priority == "normal"
    assert loaded.jobs["watcher"].cron is None
    assert loaded.jobs["watcher"].priority == "high"
    assert loaded.jobs["watcher"].trigger is not None
    assert loaded.jobs["watcher"].trigger.command == ("/bin/echo", "ok")
    assert loaded.jobs["watcher"].trigger.every_minutes == 5
    assert loaded.jobs["hybrid"].cron is not None
    assert loaded.jobs["hybrid"].trigger is not None


def test_bad_job_is_isolated_beside_good_job(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    write_job(
        root,
        "good",
        'level = "mid"\nproject = "widgets"\nlimit = 15\ncron = "0 9 * * *"\n',
    )
    write_job(root, "bad", "level = [unclosed\n")

    loaded = load_jobs(root)
    assert set(loaded.jobs) == {"good"}
    assert len(loaded.errors) == 1
    assert loaded.errors[0].name == "bad"
    assert loaded.errors[0].path == root / "jobs" / "bad" / "job.toml"
    assert "TOML" in loaded.errors[0].reason


def test_missing_and_oversized_brief_are_rejected(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    write_job(
        root,
        "no-brief",
        'level = "mid"\nproject = "widgets"\nlimit = 5\ncron = "0 * * * *"\n',
        brief=None,
    )
    write_job(
        root,
        "big-brief",
        'level = "mid"\nproject = "widgets"\nlimit = 5\ncron = "0 * * * *"\n',
        brief="a" * (MAX_BRIEF_BYTES + 1),
    )

    loaded = load_jobs(root)
    assert loaded.jobs == {}
    reasons = {err.name: err.reason for err in loaded.errors}
    assert "missing brief.md" in reasons["no-brief"]
    assert "size limit" in reasons["big-brief"]


def test_missing_jobs_agents_md_reports_error(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    (root / "jobs" / "AGENTS.md").unlink()
    write_job(root, "good", 'level = "mid"\nproject = "widgets"\nlimit = 5\ncron = "0 * * * *"\n')

    loaded = load_jobs(root)
    assert loaded.present is True
    assert loaded.jobs == {}
    assert len(loaded.errors) == 1
    assert loaded.errors[0].path == root / "jobs" / "AGENTS.md"


def test_symlinks_are_rejected(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text("outside content\n", encoding="utf-8")

    linked_job = tmp_path / "linked-job"
    linked_job.mkdir()
    (linked_job / "job.toml").write_text(
        'level = "mid"\nproject = "widgets"\nlimit = 5\ncron = "0 * * * *"\n', encoding="utf-8"
    )
    (linked_job / "brief.md").write_text("brief\n", encoding="utf-8")
    (root / "jobs" / "symdir").symlink_to(linked_job)

    write_job(
        root, "symmanifest", 'level = "mid"\nproject = "widgets"\nlimit = 5\ncron = "0 * * * *"\n'
    )
    (root / "jobs" / "symmanifest" / "job.toml").unlink()
    (root / "jobs" / "symmanifest" / "job.toml").symlink_to(linked_job / "job.toml")

    write_job(
        root, "symbrief", 'level = "mid"\nproject = "widgets"\nlimit = 5\ncron = "0 * * * *"\n'
    )
    (root / "jobs" / "symbrief" / "brief.md").unlink()
    (root / "jobs" / "symbrief" / "brief.md").symlink_to(outside)

    loaded = load_jobs(root)
    assert loaded.jobs == {}
    reasons = {err.name: err.reason for err in loaded.errors}
    assert "symlink" in reasons["symdir"]
    assert "symlink" in reasons["symmanifest"]
    assert "symlink" in reasons["symbrief"]

    (root / "jobs" / "AGENTS.md").unlink()
    (root / "jobs" / "AGENTS.md").symlink_to(outside)
    loaded_role = load_jobs(root)
    assert loaded_role.jobs == {}
    assert "symlink" in loaded_role.errors[0].reason


def test_symlinked_jobs_dir_is_rejected(tmp_path: Path) -> None:
    root = make_root(tmp_path, with_jobs=False)
    other = tmp_path / "other"
    other.mkdir()
    (other / "AGENTS.md").write_text("# Jobs\n", encoding="utf-8")
    (root / "jobs").symlink_to(other)

    loaded = load_jobs(root)
    assert loaded.present is True
    assert loaded.jobs == {}
    assert "real directory" in loaded.errors[0].reason


def test_bool_rejected_for_limit_and_every(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    write_job(root, "bool-limit", 'level = "mid"\nproject = "widgets"\nlimit = true\n')
    write_job(
        root,
        "bool-every",
        'level = "mid"\nproject = "widgets"\nlimit = 5\n[trigger]\ncommand = ["x"]\nevery = true\n',
    )

    loaded = load_jobs(root)
    assert loaded.jobs == {}
    reasons = {err.name: err.reason for err in loaded.errors}
    assert "positive integer" in reasons["bool-limit"]
    assert "positive integer" in reasons["bool-every"]


def test_name_length_and_agent_collision_are_rejected(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    agent_dir = root / "agents" / "job-taken"
    agent_dir.mkdir(parents=True)
    (agent_dir / "agent.toml").write_text(
        'harness = "codex"\nmodel = "gpt-5"\neffort = "medium"\n', encoding="utf-8"
    )
    long_name = "a" * 61
    max_name = "b" * 60
    write_job(
        root, long_name, 'level = "mid"\nproject = "widgets"\nlimit = 5\ncron = "0 * * * *"\n'
    )
    write_job(root, max_name, 'level = "mid"\nproject = "widgets"\nlimit = 5\ncron = "0 * * * *"\n')
    write_job(root, "taken", 'level = "mid"\nproject = "widgets"\nlimit = 5\ncron = "0 * * * *"\n')

    loaded = load_jobs(root)
    assert set(loaded.jobs) == {max_name}
    reasons = {err.name: err.reason for err in loaded.errors}
    assert "60" in reasons[long_name]
    assert "collides" in reasons["taken"]


def test_antigravity_only_level_and_invalid_project_are_rejected(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    write_job(root, "agy-job", 'level = "agy_only"\nproject = "widgets"\nlimit = 5\n')
    write_job(root, "bad-proj", 'level = "mid"\nproject = "Bad/Proj"\nlimit = 5\n')

    loaded = load_jobs(root)
    assert loaded.jobs == {}
    reasons = {err.name: err.reason for err in loaded.errors}
    assert "antigravity" in reasons["agy-job"]
    assert "lowercase fleet name" in reasons["bad-proj"]


@pytest.mark.parametrize("expr", ["0 0 31 2 *", "0 0 30 2 *", "0 0 31 4 *"])
def test_impossible_cron_dates_are_rejected(tmp_path: Path, expr: str) -> None:
    root = make_root(tmp_path)
    write_job(
        root,
        "impossible",
        f'level = "mid"\nproject = "widgets"\nlimit = 5\ncron = "{expr}"\n',
    )

    loaded = load_jobs(root)
    assert loaded.jobs == {}
    assert "never matches" in loaded.errors[0].reason


def test_cron_stepping_handles_leap_year_century_and_impossible_quickly() -> None:
    utc = lambda ts: datetime.fromtimestamp(ts, UTC)  # noqa: E731

    start_2096 = epoch_minute(2096, 2, 29, 0, 1, zone="UTC")
    leap_match = next_cron_minute(Cron.parse("0 0 29 2 *"), start_2096, utc)
    assert leap_match == epoch_minute(2104, 2, 29, 0, 0, zone="UTC")

    t0 = time.monotonic()
    impossible = next_cron_minute(
        Cron.parse("0 0 31 2 *"), epoch_minute(2026, 1, 1, 0, 0, zone="UTC"), utc
    )
    assert impossible is None
    assert time.monotonic() - t0 < 5.0

    wrong_month = next_cron_minute(
        Cron.parse("0 22 31 2 *"), epoch_minute(2026, 1, 31, 21, 30, zone="UTC"), utc
    )
    assert wrong_month is None


def test_cron_stepping_across_dst_spring_and_fall() -> None:
    tz = ZoneInfo("Europe/Berlin")
    berlin = lambda ts: datetime.fromtimestamp(ts, tz)  # noqa: E731

    spring_start = epoch_minute(2026, 3, 29, 1, 0, zone="Europe/Berlin")
    spring_end = epoch_minute(2026, 3, 30, 4, 0, zone="Europe/Berlin")
    spring_matches = cron_matches_between(
        Cron.parse("30 2 * * *"), spring_start, spring_end, berlin
    )
    assert spring_matches == [epoch_minute(2026, 3, 30, 2, 30, zone="Europe/Berlin")]

    fall_start = int(datetime(2026, 10, 25, 0, 0, tzinfo=tz, fold=0).timestamp() // 60)
    fall_end = int(datetime(2026, 10, 25, 4, 0, tzinfo=tz, fold=1).timestamp() // 60)
    fall_matches = cron_matches_between(Cron.parse("30 2 * * *"), fall_start, fall_end, berlin)
    first = int(datetime(2026, 10, 25, 2, 30, tzinfo=tz, fold=0).timestamp() // 60)
    second = int(datetime(2026, 10, 25, 2, 30, tzinfo=tz, fold=1).timestamp() // 60)
    assert fall_matches == [first, second]
    assert second - first == 60


def test_definition_validation_edges_and_role_size_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_root(tmp_path)
    (root / "jobs/README.txt").write_text("ignored\n", encoding="utf-8")
    write_job(root, "missing-keys", 'level = "mid"\ncron = "0 * * * *"\n')
    write_job(root, "big-manifest", "x" * (MAX_MANIFEST_BYTES + 1))
    loaded = load_jobs(root)
    assert loaded.jobs == {}
    reasons = {err.name: err.reason for err in loaded.errors}
    assert "missing required keys" in reasons["missing-keys"]
    assert "size limit" in reasons["big-manifest"]

    (root / "jobs/AGENTS.md").write_bytes(b"a" * (MAX_ROLE_BYTES + 1))
    oversized_role = load_jobs(root)
    assert oversized_role.errors[0].name == "jobs"
    assert "size limit" in oversized_role.errors[0].reason

    (root / "jobs/AGENTS.md").write_text("# Jobs\n", encoding="utf-8")

    def fail_agents(_root: Path) -> list[object]:
        raise ValueError("broken agents")

    monkeypatch.setattr(definitions, "load_agents", fail_agents)
    agent_err = load_jobs(root)
    assert agent_err.errors[0].name == "jobs"
    assert "cannot check permanent agent names" in agent_err.errors[0].reason


def test_cron_matches_between_is_half_open() -> None:
    utc = lambda ts: datetime.fromtimestamp(ts, UTC)  # noqa: E731
    cron = Cron.parse("0 * * * *")
    start = epoch_minute(2026, 6, 1, 10, 0, zone="UTC")
    end = epoch_minute(2026, 6, 1, 12, 0, zone="UTC")
    assert cron_matches_between(cron, start, end, utc) == [
        epoch_minute(2026, 6, 1, 11, 0, zone="UTC"),
        epoch_minute(2026, 6, 1, 12, 0, zone="UTC"),
    ]
    assert cron_matches_between(cron, end, start, utc) == []


def test_large_jobs_agents_md_is_allowed(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    (root / "jobs" / "AGENTS.md").write_text("x" * (MAX_MANIFEST_BYTES + 100), encoding="utf-8")
    write_job(root, "good", 'level = "mid"\nproject = "widgets"\nlimit = 5\ncron = "0 * * * *"\n')

    loaded = load_jobs(root)
    assert loaded.errors == ()
    assert set(loaded.jobs) == {"good"}


def test_invalid_manifest_and_brief_variants_are_rejected(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    base = 'level = "mid"\nproject = "widgets"\nlimit = 5\n'
    write_job(root, "no-schedule", base)
    write_job(root, "unknown-key", base + 'cron = "0 * * * *"\nextra = 1\n')
    write_job(root, "bad-priority", base + 'cron = "0 * * * *"\npriority = "urgent"\n')
    write_job(root, "bad-cron", base + 'cron = "not a cron"\n')
    write_job(root, "tab-cron", base + 'cron = "0 0 * * *\\t"\n')
    write_job(root, "trig-missing", base + '[trigger]\ncommand = ["poll"]\n')
    write_job(root, "trig-extra", base + '[trigger]\ncommand = ["poll"]\nevery = 5\nextra = 1\n')
    write_job(root, "trig-empty-cmd", base + "[trigger]\ncommand = []\nevery = 5\n")
    write_job(root, "trig-blank-cmd", base + '[trigger]\ncommand = ["   "]\nevery = 5\n')
    write_job(root, "trig-nul-cmd", base + '[trigger]\ncommand = ["poll\\u0000"]\nevery = 5\n')
    write_job(root, "empty-brief", base + 'cron = "0 * * * *"\n', brief="   \n")
    write_job(root, "nul-brief", base + 'cron = "0 * * * *"\n', brief="ok\x00bad\n")
    non_utf8 = write_job(root, "bad-utf8-brief", base + 'cron = "0 * * * *"\n')
    (non_utf8 / "brief.md").write_bytes(b"\xff\xfe")

    loaded = load_jobs(root)
    assert loaded.jobs == {}
    reasons = {err.name: err.reason for err in loaded.errors}
    assert set(reasons) == {
        "no-schedule",
        "unknown-key",
        "bad-priority",
        "bad-cron",
        "tab-cron",
        "trig-missing",
        "trig-extra",
        "trig-empty-cmd",
        "trig-blank-cmd",
        "trig-nul-cmd",
        "empty-brief",
        "nul-brief",
        "bad-utf8-brief",
    }
    assert "cron, trigger, or both" in reasons["no-schedule"]
    assert "unknown keys" in reasons["unknown-key"]
    assert "priority" in reasons["bad-priority"]
    assert "printable" in reasons["tab-cron"]
    assert "trigger" in reasons["trig-missing"]
    assert "trigger" in reasons["trig-extra"]
    assert "trigger.command" in reasons["trig-empty-cmd"]
    assert "trigger.command" in reasons["trig-blank-cmd"]
    assert "trigger.command" in reasons["trig-nul-cmd"]
    assert "text" in reasons["empty-brief"]
    assert "text" in reasons["nul-brief"]
    assert "utf-8" in reasons["bad-utf8-brief"]


def test_after_job_trigger_valid_defaults_and_options(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    base = 'level = "mid"\nproject = "widgets"\nlimit = 10\n'
    write_job(root, "upstream", base + '[trigger]\ncommand = ["poll"]\nevery = 5\n')
    write_job(root, "down-default", base + '[trigger]\nafter_job = "upstream"\nevery = 5\n')
    write_job(
        root,
        "down-batched",
        base
        + '[trigger]\nafter_job = "upstream"\nevery = 10\n'
        + "min_items = 3\nmax_wait_minutes = 60\nmax_items = 5\n",
    )

    loaded = load_jobs(root)
    assert loaded.errors == ()
    assert set(loaded.jobs) == {"upstream", "down-default", "down-batched"}

    default_trig = loaded.jobs["down-default"].trigger
    assert default_trig is not None
    assert default_trig.command is None
    assert default_trig.after_job == "upstream"
    assert default_trig.every_minutes == 5
    assert default_trig.at_once is None
    assert default_trig.min_items == 1
    assert default_trig.max_wait_minutes is None
    assert default_trig.max_items is None

    batched_trig = loaded.jobs["down-batched"].trigger
    assert batched_trig is not None
    assert batched_trig.command is None
    assert batched_trig.after_job == "upstream"
    assert batched_trig.every_minutes == 10
    assert batched_trig.min_items == 3
    assert batched_trig.max_wait_minutes == 60
    assert batched_trig.max_items == 5


def test_after_job_trigger_validation_errors(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    base = 'level = "mid"\nproject = "widgets"\nlimit = 10\n'
    write_job(root, "upstream", base + '[trigger]\ncommand = ["poll"]\nevery = 5\n')
    write_job(root, "cron-only", base + 'cron = "0 9 * * *"\n')
    write_job(
        root,
        "both-sources",
        base + '[trigger]\ncommand = ["poll"]\nafter_job = "upstream"\nevery = 5\n',
    )
    write_job(root, "no-source", base + "[trigger]\nevery = 5\n")
    write_job(root, "self-ref", base + '[trigger]\nafter_job = "self-ref"\nevery = 5\n')
    write_job(root, "unknown-ref", base + '[trigger]\nafter_job = "missing"\nevery = 5\n')
    write_job(root, "cron-target", base + '[trigger]\nafter_job = "cron-only"\nevery = 5\n')
    write_job(root, "bad-name", base + '[trigger]\nafter_job = "UPPER"\nevery = 5\n')
    write_job(root, "non-str-name", base + "[trigger]\nafter_job = 123\nevery = 5\n")
    write_job(
        root,
        "with-at-once",
        base + '[trigger]\nafter_job = "upstream"\nevery = 5\nat_once = 2\n',
    )
    write_job(
        root,
        "min-gt-max",
        base + '[trigger]\nafter_job = "upstream"\nevery = 5\nmin_items = 5\nmax_items = 3\n',
    )
    write_job(
        root,
        "cmd-min-items",
        base + '[trigger]\ncommand = ["poll"]\nevery = 5\nmin_items = 2\n',
    )
    write_job(
        root,
        "cmd-max-wait",
        base + '[trigger]\ncommand = ["poll"]\nevery = 5\nmax_wait_minutes = 10\n',
    )
    write_job(
        root,
        "cmd-max-items",
        base + '[trigger]\ncommand = ["poll"]\nevery = 5\nmax_items = 10\n',
    )
    write_job(
        root,
        "bad-min-items",
        base + '[trigger]\nafter_job = "upstream"\nevery = 5\nmin_items = 0\n',
    )
    write_job(
        root,
        "bool-max-wait",
        base + '[trigger]\nafter_job = "upstream"\nevery = 5\nmax_wait_minutes = true\n',
    )

    loaded = load_jobs(root)
    assert set(loaded.jobs) == {"upstream", "cron-only"}
    reasons = {err.name: err.reason for err in loaded.errors}
    assert set(reasons) == {
        "both-sources",
        "no-source",
        "self-ref",
        "unknown-ref",
        "cron-target",
        "bad-name",
        "non-str-name",
        "with-at-once",
        "min-gt-max",
        "cmd-min-items",
        "cmd-max-wait",
        "cmd-max-items",
        "bad-min-items",
        "bool-max-wait",
    }
    assert "cannot both be set" in reasons["both-sources"]
    assert "either command or after_job" in reasons["no-source"]
    assert "cannot reference itself" in reasons["self-ref"]
    assert "unknown job" in reasons["unknown-ref"]
    assert "has no [trigger]" in reasons["cron-target"]
    assert "trigger.after_job" in reasons["bad-name"]
    assert "trigger.after_job" in reasons["non-str-name"]
    assert "at_once" in reasons["with-at-once"]
    assert "min_items" in reasons["min-gt-max"]
    assert "cannot be used with command" in reasons["cmd-min-items"]
    assert "cannot be used with command" in reasons["cmd-max-wait"]
    assert "cannot be used with command" in reasons["cmd-max-items"]
    assert "positive integer" in reasons["bad-min-items"]
    assert "positive integer" in reasons["bool-max-wait"]


def test_after_job_stays_loaded_when_upstream_manifest_is_invalid(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    write_job(root, "broken-upstream", "level = [unclosed\n")
    write_job(
        root,
        "downstream",
        'level = "mid"\nproject = "widgets"\nlimit = 10\n'
        '[trigger]\nafter_job = "broken-upstream"\nevery = 5\n',
    )

    loaded = load_jobs(root)
    assert set(loaded.jobs) == {"downstream"}
    assert len(loaded.errors) == 1
    assert loaded.errors[0].name == "broken-upstream"
    assert "TOML" in loaded.errors[0].reason
