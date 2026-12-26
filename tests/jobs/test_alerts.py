import json
import stat
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from slimemold.cli import main
from slimemold.commands import clock as cmd_clock
from slimemold.commands import clock_jobs, common
from slimemold.config import service_policy
from slimemold.diagnostics import alert_copies
from slimemold.diagnostics.alerts import BATCH, Alert, load_position, save_position
from slimemold.diagnostics.queries import outcome_class
from slimemold.jobs import alerts, store
from slimemold.runtime import store as history_store
from slimemold.spores import dispatch

NOW = 1_798_000_000


def _write_sender(tmp_path: Path, log_path: Path, *, mode: str = "ok") -> Path:
    script = tmp_path / f"sender-{mode}"
    if mode == "ok":
        body = "print(json.dumps({'ok': True, 'id': 1}))\n"
    elif mode == "retained":
        body = (
            "print(json.dumps({'ok': False, 'error': "
            "{'code': 'send_failed', 'message': 'no room', 'permanent': True}}))\n"
            "sys.exit(3)\n"
        )
    else:
        body = "sys.stderr.write('offline\\n')\nsys.exit(1)\n"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "text = sys.stdin.read()\n"
        f"with pathlib.Path({str(log_path)!r}).open('a') as f:\n"
        "    f.write(json.dumps({'argv': sys.argv[1:], 'text': text}) + '\\n')\n" + body,
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _sent(log_path: Path) -> list[dict[str, object]]:
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]


def test_run_alert_formats_faults_and_ignores_succeeded_and_skipped(tmp_path: Path) -> None:
    with store.job_transaction(tmp_path, initialize=True) as db:
        ok = store.create_run(
            db,
            job="ok",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
            state="succeeded",
            ended_at=NOW + 1,
        )
        skipped = store.create_run(
            db,
            job="sk",
            source="schedule",
            slot_minute=NOW // 60,
            limit_minutes=5,
            created_at=NOW,
            state="skipped",
            reason="busy",
            ended_at=NOW,
        )
        failed = store.create_run(
            db,
            job="fa",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
            state="failed",
            reason="crashed",
            ended_at=NOW + 2,
        )
        forced = store.create_run(
            db,
            job="fo",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
            state="forced",
            reason="limit",
            ended_at=NOW + 3,
        )
        missed = store.create_run(
            db,
            job="mi",
            source="schedule",
            slot_minute=NOW // 60,
            limit_minutes=5,
            created_at=NOW,
            state="missed",
            reason="superseded",
            ended_at=NOW + 4,
        )
    assert alerts.run_alert(ok) is None
    assert alerts.run_alert(skipped) is None
    for run in (failed, forced, missed):
        alert = alerts.run_alert(run)
        assert alert is not None
        assert alert.key == f"slimemold-job-{run.run_id}"
        assert run.job in alert.text
    missed_alert = alerts.run_alert(missed)
    assert missed_alert is not None
    assert f"for slot {alerts._format_utc((NOW // 60) * 60)}" in missed_alert.text
    assert f"at {alerts._format_utc(NOW + 4)}" in missed_alert.text
    assert alerts.definition_error_key("a", "err") == alerts.definition_error_key("a", "err")
    assert alerts.definition_error_key("a", "err") != alerts.definition_error_key("a", "other")
    assert alerts.trigger_error_key("a", "err") == alerts.trigger_error_key("a", "err")
    assert alerts.trigger_error_key("a", "err") != alerts.definition_error_key("a", "err")

    with store.job_transaction(tmp_path, initialize=False) as db:
        still = store.create_run(
            db,
            job="st",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
            state="forced",
            end_kind="still_running",
            reason="exceeded 5-minute limit; still_running: 1 alive",
            ended_at=NOW + 5,
        )
        unobs = store.create_run(
            db,
            job="uo",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
            state="forced",
            end_kind="not_observed",
            reason="exceeded 5-minute limit; not_observed: ps failed",
            ended_at=NOW + 6,
        )
        ref = store.create_run(
            db,
            job="rf",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
            state="failed",
            end_kind="refused",
            reason="refused: overlap",
            ended_at=NOW + 7,
        )
        plain_with_text = store.create_run(
            db,
            job="pl",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
            state="forced",
            end_kind="forced",
            reason="note mentions still_running: ignored",
            ended_at=NOW + 8,
        )
    still_alert = alerts.run_alert(still)
    unobs_alert = alerts.run_alert(unobs)
    ref_alert = alerts.run_alert(ref)
    plain_alert = alerts.run_alert(plain_with_text)
    assert still_alert is not None
    assert still_alert.text.startswith(
        f"job st hit its limit and processes are still running (run {still.run_id})"
    )
    assert unobs_alert is not None
    assert unobs_alert.text.startswith(
        f"job uo hit its limit and process exit was not observed (run {unobs.run_id})"
    )
    assert ref_alert is not None
    assert ref_alert.text.startswith(f"job rf forced end was refused (run {ref.run_id})")
    assert plain_alert is not None
    assert plain_alert.text.startswith(f"job pl was ended by force (run {plain_with_text.run_id})")


def test_record_history_event_matches_at_and_swallows_store_errors(tmp_path: Path) -> None:
    for name in (
        "job-started",
        "job-finished",
        "job-start-retry",
        "job-limit-warned",
        "job-definition-error",
        "job-trigger-error",
    ):
        alerts.record_history_event(
            tmp_path,
            name,
            {"job": "nightly", "state": "succeeded"}
            if name == "job-finished"
            else {"job": "nightly"},
            at=NOW,
            trigger_id="job:nightly" if name == "job-started" else None,
        )
    page = history_store.read(tmp_path / history_store.NAME)
    assert page.problems == []
    assert [r.entry.body["event"] for r in page.records] == [
        "job-started",
        "job-finished",
        "job-start-retry",
        "job-limit-warned",
        "job-definition-error",
        "job-trigger-error",
    ]
    assert all(r.entry.body["at"] == r.entry.at == NOW for r in page.records)
    assert page.records[0].entry.trigger_id == "job:nightly"
    assert page.records[1].entry.body["status"] == "succeeded"

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / history_store.NAME).symlink_to(tmp_path / "target")
    alerts.record_history_event(bad_dir, "job-started", {"job": "x"}, at=NOW)
    assert not (tmp_path / "target").exists()


def test_deliver_alerts_preserves_cursor_and_feeds_alert_copies(tmp_path: Path) -> None:
    config_home = tmp_path / "config"
    config_dir = config_home / "slimemold"
    config_dir.mkdir(parents=True)
    (config_dir / "alerts.toml").write_text('room = "alerts"\n', encoding="utf-8")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    history_path = state_dir / history_store.NAME
    with closing(history_store.connect(history_path)) as db:
        history_store.append(
            db,
            history_store.Entry(
                NOW, "r1", None, "event", {"event": "tick", "errors": 0, "at": NOW}
            ),
        )
    save_position(state_dir / "alerts.json", 1)
    now_ts = int(time.time())
    with store.job_transaction(state_dir, initialize=True) as db:
        store.create_run(
            db,
            job="ok",
            source="manual",
            limit_minutes=5,
            created_at=now_ts,
            state="succeeded",
            ended_at=now_ts,
        )
        store.create_run(
            db,
            job="sk",
            source="manual",
            limit_minutes=5,
            created_at=now_ts,
            state="skipped",
            ended_at=now_ts,
        )
        sent_already = store.create_run(
            db,
            job="prev",
            source="manual",
            limit_minutes=5,
            created_at=now_ts - 60,
            state="forced",
            reason="limit",
            ended_at=now_ts - 50,
        )
        store.mark_alert_emitted(db, sent_already.run_id)
        unsent_run = store.create_run(
            db,
            job="curr",
            source="manual",
            limit_minutes=5,
            created_at=now_ts - 10,
            state="failed",
            reason="boom",
            ended_at=now_ts - 5,
        )
        def_key = alerts.definition_error_key("bad", "syntax")
        store.record_error_alert(
            db,
            key=def_key,
            kind="definition",
            job="bad",
            text=alerts.definition_error_text("bad", "syntax"),
            created_at=now_ts - 5,
        )

    log_path = tmp_path / "sent.jsonl"
    sender = _write_sender(tmp_path, log_path)
    paths = common.ClockPaths(tmp_path, config_home, state_dir, {}, str(sender))
    faults: list[Alert] = []
    clock_jobs.deliver_alerts(paths, history_path, faults)

    assert load_position(state_dir / "alerts.json") == 1
    sent_keys = []
    for row in _sent(log_path):
        argv = row["argv"]
        assert isinstance(argv, list)
        sent_keys.append(argv[argv.index("--key") + 1])
    assert sent_keys == [f"slimemold-job-{unsent_run.run_id}", def_key]
    fault_keys = {alert.key for alert in faults}
    assert fault_keys == {
        f"slimemold-job-{sent_already.run_id}",
        f"slimemold-job-{unsent_run.run_id}",
        def_key,
    }
    assert len(alert_copies.untold(faults, ("lead",), ())) == 3


def test_deliver_pending_handles_retained_transient_and_legacy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    faults: list[Alert] = []
    assert (
        alerts.deliver_pending(
            empty_dir,
            room="alerts",
            env={},
            alert_command=None,
            slots=3,
            deadline=time.monotonic() + 30,
            faults=faults,
            now=NOW,
        )
        == 3
    )
    assert not (empty_dir / dispatch.NAME).exists()

    legacy_dir = tmp_path / "legacy"
    dispatch.record_request(
        legacy_dir,
        dispatch.Request("widgets", "task-1", "lead", "oak", "Work.\n"),
        now=NOW,
    )
    assert (
        alerts.deliver_pending(
            legacy_dir,
            room="alerts",
            env={},
            alert_command=None,
            slots=3,
            deadline=time.monotonic() + 30,
            faults=faults,
            now=NOW,
        )
        == 3
    )

    state_dir = tmp_path / "state"
    with store.job_transaction(state_dir, initialize=True) as db:
        r1 = store.create_run(
            db,
            job="one",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
            state="failed",
            reason="e1",
            ended_at=NOW,
        )
        r2 = store.create_run(
            db,
            job="two",
            source="manual",
            limit_minutes=5,
            created_at=NOW + 1,
            state="missed",
            reason="e2",
            ended_at=NOW + 1,
        )
    log_path = tmp_path / "calls.jsonl"
    retained = _write_sender(tmp_path, log_path, mode="retained")
    assert (
        alerts.deliver_pending(
            state_dir,
            room="alerts",
            env={},
            alert_command=str(retained),
            slots=1,
            deadline=time.monotonic() + 30,
            faults=[],
            now=NOW + 2,
        )
        == 0
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        first = store.get_run(db, r1.run_id)
        second = store.get_run(db, r2.run_id)
        assert first is not None and first.alert_emitted is True
        assert second is not None and second.alert_emitted is False

    assert (
        alerts.deliver_pending(
            state_dir,
            room="alerts",
            env={},
            alert_command=str(retained),
            slots=2,
            deadline=time.monotonic() - 1,
            faults=[],
            now=NOW + 2,
        )
        == 2
    )

    transient = _write_sender(tmp_path, log_path, mode="transient")
    assert (
        alerts.deliver_pending(
            state_dir,
            room="alerts",
            env={},
            alert_command=str(transient),
            slots=2,
            deadline=time.monotonic() + 30,
            faults=[],
            now=NOW + 2,
        )
        == 2
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        second = store.get_run(db, r2.run_id)
        assert second is not None and second.alert_emitted is False

    err_lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert any(row["status"] == "undeliverable" for row in err_lines)
    assert any(row["status"] == "error" for row in err_lines)

    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    (config_dir / "alerts.toml").write_text('room = "alerts"\n', encoding="utf-8")
    assert (
        alerts.emit_immediate(
            config_dir,
            state_dir,
            Alert("k-ret", "bad", 0),
            env={},
            alert_command=str(retained),
        )
        is False
    )
    assert (
        alerts.emit_immediate(
            config_dir,
            state_dir,
            Alert("k-err", "bad", 0),
            env={},
            alert_command=str(transient),
        )
        is False
    )
    imm_lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [row["status"] for row in imm_lines] == ["undeliverable", "error"]

    missing_cfg = tmp_path / "missing-cfg"
    missing_cfg.mkdir()
    assert (
        alerts.emit_immediate(
            missing_cfg, state_dir, Alert("k-none", "none", 0), env={}, alert_command=str(retained)
        )
        is False
    )
    invalid_cfg = tmp_path / "invalid-cfg"
    invalid_cfg.mkdir()
    (invalid_cfg / "alerts.toml").write_text("room = [\n", encoding="utf-8")
    assert (
        alerts.emit_immediate(
            invalid_cfg, state_dir, Alert("k-bad", "bad", 0), env={}, alert_command=str(retained)
        )
        is False
    )
    assert json.loads(capsys.readouterr().err)["status"] == "error"


def _sent_keys(log_path: Path) -> list[str]:
    keys: list[str] = []
    for row in _sent(log_path):
        argv = row["argv"]
        assert isinstance(argv, list)
        keys.append(str(argv[argv.index("--key") + 1]))
    return keys


def test_deliver_alerts_initial_cursor_full_batch_error_containment_and_nudge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_home = tmp_path / "config"
    config_dir = config_home / "slimemold"
    config_dir.mkdir(parents=True)
    (config_dir / "alerts.toml").write_text('room = "alerts"\n', encoding="utf-8")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    history_path = state_dir / history_store.NAME
    now_ts = int(time.time())
    with closing(history_store.connect(history_path)) as db:
        history_store.append(
            db,
            history_store.Entry(
                now_ts, "r0", None, "event", {"event": "tick", "errors": 0, "at": now_ts}
            ),
        )
    with store.job_transaction(state_dir, initialize=True) as db:
        pending = store.create_run(
            db,
            job="initial",
            source="manual",
            limit_minutes=5,
            created_at=now_ts - 10,
            state="failed",
            reason="initial boom",
            ended_at=now_ts - 5,
        )
    log_path = tmp_path / "nudge-alerts.jsonl"
    sender = _write_sender(tmp_path, log_path)
    paths = common.ClockPaths(tmp_path, config_home, state_dir, {}, str(sender))
    faults: list[Alert] = []
    # No alerts.json cursor yet (after is None): still delivers pending job alerts.
    clock_jobs.deliver_alerts(paths, history_path, faults)
    assert _sent_keys(log_path) == [f"slimemold-job-{pending.run_id}"]
    assert f"slimemold-job-{pending.run_id}" in {alert.key for alert in faults}

    # Full batch of non-job alerts (slots == 0): appends recent job fault without sending.
    full_state = tmp_path / "full-state"
    full_state.mkdir()
    full_history = full_state / history_store.NAME
    with closing(history_store.connect(full_history)) as db:
        for i in range(BATCH):
            history_store.append(
                db,
                history_store.Entry(
                    now_ts + i,
                    f"rf-{i}",
                    None,
                    "run-finish",
                    {"event": "tick", "status": "error", "error": f"e{i}", "at": now_ts + i},
                ),
            )
    save_position(full_state / "alerts.json", 0)
    with store.job_transaction(full_state, initialize=True) as db:
        unsent = store.create_run(
            db,
            job="queued",
            source="manual",
            limit_minutes=5,
            created_at=now_ts - 5,
            state="failed",
            reason="queued boom",
            ended_at=now_ts - 1,
        )
    full_log = tmp_path / "full-alerts.jsonl"
    full_sender = _write_sender(tmp_path, full_log)
    full_paths = common.ClockPaths(tmp_path, config_home, full_state, {}, str(full_sender))
    full_faults: list[Alert] = []
    clock_jobs.deliver_alerts(full_paths, full_history, full_faults)
    sent_keys = _sent_keys(full_log)
    assert f"slimemold-job-{unsent.run_id}" not in sent_keys
    assert f"slimemold-job-{unsent.run_id}" in {alert.key for alert in full_faults}

    # Error containment in _deliver_job_alerts.
    def boom(*_a: object, **_k: object) -> int:
        raise RuntimeError("job alert failure")

    monkeypatch.setattr(alerts, "deliver_pending", boom)
    clock_jobs._deliver_job_alerts(full_paths, "alerts", 1, time.monotonic() + 10, [])
    err_out = json.loads(capsys.readouterr().err)
    assert err_out["event"] == "job-alert"
    assert "job alert failure" in err_out["error"]


def test_nudge_as_clock_apply_delivers_pending_job_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_ts = int(time.time())
    nudge_home = tmp_path / "nudge-home"
    nudge_cfg = nudge_home / ".config/slimemold"
    nudge_cfg.mkdir(parents=True)
    nudge_agents = nudge_home / "agents"
    nudge_agents.mkdir()
    nudge_bellhop = nudge_home / ".config/bellhop/config.toml"
    nudge_bellhop.parent.mkdir(parents=True)
    nudge_bellhop.write_text("[agents]\n", encoding="utf-8")
    nudge_schedule = nudge_cfg / "schedule.jsonl"
    nudge_schedule.write_text("", encoding="utf-8")
    (nudge_cfg / "config.toml").write_text(
        f'agents_dir = "{nudge_agents}"\n'
        f'prompt_dir = "{nudge_home / "prompts"}"\n'
        f'wrapper_dir = "{nudge_home / "wrappers"}"\n'
        f'bellhop_config = "{nudge_bellhop}"\n'
        f'default_cwd = "{nudge_home}"\n'
        f'schedule_file = "{nudge_schedule}"\n'
        "[homes]\n",
        encoding="utf-8",
    )
    (nudge_cfg / "alerts.toml").write_text('room = "alerts"\n', encoding="utf-8")
    nudge_state = nudge_home / ".local/state/slimemold/clock"
    nudge_state.mkdir(parents=True)
    with store.job_transaction(nudge_state, initialize=True) as db:
        nudge_run = store.create_run(
            db,
            job="nudged",
            source="manual",
            limit_minutes=5,
            created_at=now_ts - 10,
            state="failed",
            reason="nudge boom",
            ended_at=now_ts - 5,
        )
    nudge_log = tmp_path / "nudge-cli.jsonl"
    nudge_sender = _write_sender(tmp_path, nudge_log)
    nudge_paths = common.ClockPaths(
        nudge_home, nudge_home / ".config", nudge_state, {}, str(nudge_sender)
    )
    monkeypatch.setattr(common, "clock_paths", lambda _a: nudge_paths)
    monkeypatch.setattr(common, "service_paths", lambda p: p)
    monkeypatch.setattr(
        service_policy,
        "installed_policy",
        lambda: service_policy.ClockPolicy(frozenset(), nudge_home / "pause"),
    )
    monkeypatch.setattr(
        service_policy,
        "pause_decision",
        lambda _marker: service_policy.StartDecision("allowed", "ok"),
    )
    assert (
        cmd_clock.run_clock(
            type(
                "Args",
                (),
                {
                    "command": "nudge",
                    "as_clock": True,
                    "config": None,
                    "schedule": None,
                    "state_dir": None,
                    "apply": True,
                },
            )()
        )
        == 0
    )
    assert f"slimemold-job-{nudge_run.run_id}" in _sent_keys(nudge_log)


def test_queries_normalizes_job_outcomes_and_log_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert outcome_class("succeeded") == "ok"
    assert outcome_class("failed") == "error"
    assert outcome_class("forced") == "error"
    assert outcome_class("missed") == "error"
    assert outcome_class("skipped") == "skipped"

    alerts.record_history_event(
        tmp_path, "job-finished", {"job": "a", "state": "succeeded"}, at=NOW
    )
    alerts.record_history_event(
        tmp_path, "job-finished", {"job": "b", "state": "forced"}, at=NOW + 1
    )
    alerts.record_history_event(
        tmp_path, "job-finished", {"job": "c", "state": "missed"}, at=NOW + 2
    )
    alerts.record_history_event(
        tmp_path, "job-finished", {"job": "d", "state": "skipped"}, at=NOW + 3
    )

    assert main(["log", "--state-dir", str(tmp_path), "--json"]) == 0
    entries = json.loads(capsys.readouterr().out)["entries"]
    assert [(e["outcome"], e["outcome_class"]) for e in entries] == [
        ("skipped", "skipped"),
        ("missed", "error"),
        ("forced", "error"),
        ("succeeded", "ok"),
    ]


def test_run_alert_ignores_forced_close_success_and_reports_give_up(tmp_path: Path) -> None:
    with store.job_transaction(tmp_path, initialize=True) as db:
        forced_ok = store.create_run(
            db,
            job="ok-forced",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
            state="succeeded",
            end_kind="forced_close",
            reason="result stood; processes were ended by force after failing to exit",
            ended_at=NOW + 1,
        )
        given_up = store.create_run(
            db,
            job="trig",
            source="trigger",
            limit_minutes=5,
            created_at=NOW + 2,
            state="failed",
            reason=(
                "worker exited without filing a result; "
                "gave up trigger items after 2 runs without a result: item-1, item-2"
            ),
            ended_at=NOW + 3,
        )
    assert alerts.run_alert(forced_ok) is None
    alert = alerts.run_alert(given_up)
    assert alert is not None
    assert "gave up trigger items after 2 runs without a result: item-1, item-2" in alert.text


def test_run_alert_preserves_give_up_suffix_past_text_limit(tmp_path: Path) -> None:
    long_base = "start failed twice: " + ("detail-" * 60)
    many_items = [f"item-{i}" for i in range(25)]
    reason = store.append_give_up_reason(long_base, many_items)
    assert "(+15 more)" in reason
    with store.job_transaction(tmp_path, initialize=True) as db:
        run = store.create_run(
            db,
            job="trig-long",
            source="trigger",
            limit_minutes=5,
            created_at=NOW,
            state="failed",
            reason=reason,
            ended_at=NOW + 1,
        )
    alert = alerts.run_alert(run)
    assert alert is not None
    assert "gave up trigger items after 2 runs without a result: item-0" in alert.text
    assert "(+15 more)" in alert.text
    suffix = alert.text.split(" UTC: ", 1)[1]
    assert len(suffix) <= 300


def test_run_alert_matrix_and_store_fault_queries(tmp_path: Path) -> None:
    cases = [
        ("ok-clean", "succeeded", None, None),
        ("ok-fc", "succeeded", "forced_close", None),
        ("ok-ref", "succeeded", "refused", "succeeded (result stood) but forced close was refused"),
        (
            "ok-still",
            "succeeded",
            "still_running",
            "succeeded (result stood) but processes are still running",
        ),
        (
            "ok-unobs",
            "succeeded",
            "not_observed",
            "succeeded (result stood) but process exit was not observed",
        ),
        ("fo-still", "forced", "still_running", "hit its limit and processes are still running"),
        ("fo-unobs", "forced", "not_observed", "hit its limit and process exit was not observed"),
        ("fo-plain", "forced", "forced", "was ended by force"),
        ("fa-ref", "failed", "refused", "forced end was refused"),
        ("fa-still", "failed", "still_running", "failed and processes are still running"),
        ("fa-unobs", "failed", "not_observed", "failed and process exit was not observed"),
        ("fa-fc", "failed", "forced_close", "failed and processes were ended by force"),
        ("fa-plain", "failed", None, "failed"),
        ("mi-slot", "missed", None, "missed a scheduled slot"),
    ]
    created: dict[str, store.JobRun] = {}
    slot_minute = NOW // 60
    with store.job_transaction(tmp_path, initialize=True) as db:
        for idx, (job, state, end_kind, _expected) in enumerate(cases):
            created[job] = store.create_run(
                db,
                job=job,
                source="schedule" if state == "missed" else "manual",
                slot_minute=slot_minute if state == "missed" else None,
                limit_minutes=5,
                created_at=NOW + idx,
                state=state,
                end_kind=end_kind,
                ended_at=NOW + idx,
            )
        pending_jobs = {r.job for r in store.pending_run_alerts(db)}
        recent_jobs = {r.job for r in store.recent_fault_runs(db, NOW - 10)}
    expected_alert_jobs = {job for job, _s, _e, expected in cases if expected is not None}
    assert pending_jobs == expected_alert_jobs
    assert recent_jobs == expected_alert_jobs
    for idx, (job, state, _end_kind, expected) in enumerate(cases):
        alert = alerts.run_alert(created[job])
        if expected is None:
            assert alert is None
        else:
            assert alert is not None
            when = alerts._format_utc(NOW + idx)
            slot_text = (
                f" for slot {alerts._format_utc(slot_minute * 60)}" if state == "missed" else ""
            )
            assert (
                alert.text
                == f"job {job} {expected} (run {created[job].run_id}){slot_text} at {when}"
            )
