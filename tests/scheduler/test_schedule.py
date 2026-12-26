import json
import time
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from slimemold.cli import main
from slimemold.runtime.store import NAME, read
from slimemold.scheduler.schedule import Cron, Job, candidates, parse_schedule


@pytest.mark.parametrize(
    ("cron", "target", "other"),
    [
        ("*/5 2-8/3 * 1,3 0-5", "2026-03-01T05:10", "2026-03-01T05:14"),
        ("1,9-20/4 * * * 0", "2026-03-01T12:13", "2026-03-02T12:13"),
        ("0 4 2 * 0", "2026-03-01T04:00", "2026-03-03T04:00"),
        ("0 4 2 * 0", "2026-03-02T04:00", "2026-03-04T04:00"),
        ("0 4 2 * *", "2026-03-02T04:00", "2026-03-01T04:00"),
        ("0 4 */1 * 1", "2026-03-02T04:00", "2026-03-01T04:00"),
    ],
)
def test_cron_matches_local_minute(cron: str, target: str, other: str) -> None:
    schedule = Cron.parse(cron)
    assert schedule.matches(datetime.fromisoformat(target))
    assert not schedule.matches(datetime.fromisoformat(other))


@pytest.mark.parametrize(
    "expr",
    [
        "0 4 * *",
        "0 24 * * *",
        "0 2 * */0 *",
        "0 2 * 4-2 *",
        "0 1 * * 7",
        "0 * *,oops * *",
        "0 * 0 * *",
        "-1 2 * * *",
        "0 1 * * 3/2",
    ],
)
def test_malformed_fields_are_rejected_eagerly(expr: str) -> None:
    with pytest.raises(ValueError):
        Cron.parse(expr)


def test_closed_window_and_no_catchup() -> None:
    job = Job("clock-test", "launch", Cron.parse("0,10 4 * * *"))
    now = datetime(2026, 1, 1, 4, 5, 59, tzinfo=UTC)

    def utc(t: float) -> datetime:
        return datetime.fromtimestamp(t, UTC)

    assert [s.key for s in candidates(job, now.timestamp(), utc)] == [
        "clock-test__20260101-0400",
        "clock-test__20260101-0410",
    ]
    assert list(candidates(job, now.timestamp() + 11 * 60, utc)) == []


def test_repeated_local_minute_has_one_slot_key() -> None:
    zone = ZoneInfo("Europe/Berlin")

    def local(t: float) -> datetime:
        return datetime.fromtimestamp(t, zone)

    job = Job("clock", "restart", Cron.parse("30 2 * * *"))
    stamps = [datetime(2026, 10, 25, 2, 30, tzinfo=zone, fold=fold).timestamp() for fold in (0, 1)]
    slots = [next(candidates(job, t, local)) for t in stamps]
    assert slots[0].minute != slots[1].minute
    assert slots[0].key == slots[1].key


def test_invalid_and_duplicate_rows_do_not_shadow_good_job() -> None:
    dupe = '{"agent":"x","action":"launch","cron":"* * * * *"}'
    paired = dupe.replace('"launch"', '"restart"')
    valid = '{"agent":"good","action":"restart","cron":"0 4 * * *"}'
    jobs, errors = parse_schedule(
        f'# fixture\n{dupe}\nbad\n{valid}\n{dupe}\n{{"cron":"oops"}}\n{paired}'
    )
    assert [j.agent for j in jobs] == ["good"]
    assert [e.split(":")[0] for e in errors] == ["line 3", "line 5", "line 6"]


def test_cli_preview_has_no_external_calls_or_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_call(*args: object, **kwargs: object) -> None:
        pytest.fail("service called in preview")

    monkeypatch.setattr("slimemold.scheduler.clock_io.subprocess.run", no_call)
    schedule = tmp_path / "jobs"
    state = tmp_path / "state"
    schedule.write_text('{"agent":"test","cron":"* * * * *","action":"launch"}\n')
    assert main(["tick", "--schedule", str(schedule), "--state-dir", str(state)]) == 0
    slot, summary = map(json.loads, capsys.readouterr().out.splitlines())
    assert slot["status"] == "preview" and slot["key"].startswith("test__")
    assert summary.pop("at") == pytest.approx(time.time(), abs=60)
    assert summary == {"event": "tick", "apply": False, "due": 1, "errors": 0}
    assert not state.exists()
    assert main(["tick", "--schedule", str(tmp_path / "missing")]) == 1


def test_cli_applied_tick_is_recorded_as_one_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    schedule = tmp_path / "jobs"
    state = tmp_path / "state"
    schedule.write_text("# no jobs\n")
    args = ["tick", "--schedule", str(schedule), "--state-dir", str(state), "--apply"]
    assert main(args) == 0
    summary = json.loads(capsys.readouterr().out)
    page = read(state / NAME)
    records = page.records
    assert page.problems == []
    assert [(r.entry.kind, r.entry.trigger_id) for r in records] == [
        ("run-start", None),
        ("event", None),
        ("run-finish", None),
    ]
    assert len({r.entry.run_id for r in records}) == 1
    assert records[0].entry.body["job"] == "clock-tick"
    assert records[0].entry.body["service"] is False
    assert records[1].entry.body == summary
    assert records[2].entry.body["exit"] == 0
    assert type(records[2].entry.body["duration_ms"]) is int


def test_cli_applied_tick_that_cannot_load_its_config_is_a_failed_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    args = ["tick", "--config", str(tmp_path / "missing.toml"), "--state-dir", str(state)]
    assert main([*args, "--apply"]) == 1
    error = json.loads(capsys.readouterr().err)
    start, event, finish = (r.entry for r in read(state / NAME).records)
    assert (start.kind, event.kind, event.body) == ("run-start", "event", error)
    assert (error["event"], error["status"]) == ("tick", "error")
    assert (finish.kind, finish.body["exit"]) == ("run-finish", 1)
    assert main(args) == 1
    assert len(read(state / NAME).records) == 3


def test_parse_schedule_handles_only_idle_flag_and_rejects_misuse() -> None:
    rows = (
        '{"agent":"idle","action":"restart","cron":"10 5 * * *","only_idle":true}\n'
        '{"agent":"plain","action":"restart","cron":"10 5 * * *","only_idle":false}\n'
        '{"agent":"bad-launch","action":"launch","cron":"10 5 * * *","only_idle":true}\n'
        '{"agent":"bad-type","action":"restart","cron":"10 5 * * *","only_idle":"yes"}\n'
        '{"agent":"bad-key","action":"restart","cron":"10 5 * * *","extra":true}\n'
    )
    jobs, errors = parse_schedule(rows)
    assert [(j.agent, j.action, j.only_idle) for j in jobs] == [
        ("idle", "restart", True),
        ("plain", "restart", False),
    ]
    assert [e.split(":")[0] for e in errors] == ["line 3", "line 4", "line 5"]


def test_cli_preview_describes_only_idle_restart_without_service_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_call(*args: object, **kwargs: object) -> None:
        pytest.fail("service called in preview")

    monkeypatch.setattr("slimemold.scheduler.clock_io.subprocess.run", no_call)
    schedule = tmp_path / "jobs"
    state = tmp_path / "state"
    schedule.write_text('{"agent":"lead","action":"restart","cron":"* * * * *","only_idle":true}\n')
    assert main(["tick", "--schedule", str(schedule), "--state-dir", str(state)]) == 0
    slot, summary = map(json.loads, capsys.readouterr().out.splitlines())
    assert slot["status"] == "preview"
    assert slot["action"] == "restart"
    assert "only if idle" in slot["reason"]
    assert summary["errors"] == 0
    assert not state.exists()
