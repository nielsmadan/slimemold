import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest

from dispatch_fixture import Worker
from slimemold import (
    attempt_accept,
    attempt_drop,
    attempt_exit,
    attempt_finish,
    attempt_start,
    cli,
    failure_preview,
    health,
    service_policy,
    store,
)
from slimemold.dispatch import Request, begin_attempt, record_request, transaction
from slimemold.journal import Intent
from slimemold.layout import Engine
from slimemold.restart_health import due_time
from slimemold.schedule import recovery_deadline
from slimemold.service_policy import StartDecision

NOW = 1_800_000_000
ALLOWED = StartDecision("allowed", "fixture")


def history(path: Path, *, code: int = 1) -> None:
    with closing(store.connect(path)) as db:
        store.append(
            db,
            store.Entry(
                NOW - 10,
                "run-example",
                None,
                "run-start",
                {
                    "job": "clock-tick",
                    "version": "1.0.0",
                    "service": True,
                    "pid": 1,
                },
            ),
        )
        store.append(db, store.Entry(NOW - 5, "run-example", None, "run-finish", {"exit": code}))


def preview(root: Path, pause: StartDecision = ALLOWED) -> dict[str, object]:
    return failure_preview.preview(
        "run",
        "run-example",
        root / "history.sqlite3",
        root / "history.sqlite3",
        root,
        NOW,
        "1.0.0",
        pause,
    )


def fixture_diagnosis(root: Path) -> list[list[str]]:
    evidence = failure_preview.observe(
        "run", "run-example", root / "history.sqlite3", root / "history.sqlite3", NOW, "1.0.0"
    )
    incident = root / "incident.md"
    incident.write_text(
        f"Observation: {evidence.detail}\nEvidence: {evidence.source}\n", encoding="utf-8"
    )
    known = evidence.detail if evidence.state == "failure" else "Failure not established"
    unknown = "Cause is unknown" if evidence.state == "failure" else evidence.detail
    next_action = "A steward should investigate"
    (root / "report.json").write_text(
        json.dumps(
            {"known": known, "unknown": unknown, "next": next_action, "incident": str(incident)}
        ),
        encoding="utf-8",
    )
    return [
        ["known", known, str(incident)],
        ["unknown", unknown, evidence.source],
        ["next", next_action, str(incident)],
    ]


def test_preview_is_explicit_and_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    history(tmp_path / "history.sqlite3")
    before = (tmp_path / "history.sqlite3").read_bytes()
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: ALLOWED)
    monkeypatch.setattr(time, "time", lambda: NOW)
    assert (
        cli.main(
            [
                "failure-preview",
                "run",
                "run-example",
                "--evidence",
                str(tmp_path / "history.sqlite3"),
                "--history",
                str(tmp_path / "history.sqlite3"),
                "--state-dir",
                str(tmp_path),
                "--version",
                "1.0.0",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["state"] == "eligible"
    assert (tmp_path / "history.sqlite3").read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["history.sqlite3"]
    for decision in ("paused", "unavailable"):
        monkeypatch.setattr(
            service_policy, "installed_start_decision", partial(StartDecision, decision, "fixture")
        )
        assert (
            cli.main(
                [
                    "failure-preview",
                    "run",
                    "run-example",
                    "--evidence",
                    str(tmp_path / "history.sqlite3"),
                    "--history",
                    str(tmp_path / "history.sqlite3"),
                    "--state-dir",
                    str(tmp_path),
                    "--version",
                    "1.0.0",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["state"] == "held"
    assert (
        failure_preview.preview(
            "run",
            "missing",
            tmp_path / "history.sqlite3",
            tmp_path / "history.sqlite3",
            tmp_path,
            NOW,
            "1.0.0",
            ALLOWED,
        )["state"]
        == "unknown"
    )


def test_unreadable_receipt_is_unknown_and_existing_receipt_is_pending(tmp_path: Path) -> None:
    history(tmp_path / "history.sqlite3")
    path = tmp_path / "dispatch.sqlite3"
    path.write_text("invalid")
    assert preview(tmp_path)["state"] == "unknown"
    path.unlink()
    task = failure_preview.task_key("run", "run-example")
    request = Request(failure_preview.PROJECT, task, "lead", "profile", "fixture")
    receipt = record_request(tmp_path, request)
    assert record_request(tmp_path, request) == receipt
    assert preview(tmp_path)["state"] == "pending"
    first = begin_attempt(tmp_path, receipt)
    assert not begin_attempt(tmp_path, receipt).created
    result = preview(tmp_path)
    assert result["state"] == "pending"
    assert result["receipt"] == {"state": "pending", "receipt": receipt, "attempt": first.id}


def test_fixture_diagnosis_rechecks_and_finishes_once(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history(tmp_path / "history.sqlite3")
    monkeypatch.setattr(failure_preview, "PROJECT", "project")
    task = failure_preview.task_key("run", "run-example")
    assert preview(tmp_path)["state"] == "eligible"
    request = Request("project", task, "lead", "profile", "Fixture")
    receipt = record_request(tmp_path, request)
    role = tmp_path / "worker.md"
    role.write_text("Fixture role")
    launches: list[str] = []

    def no_spawn(args: tuple[str, ...]) -> Any:
        pytest.fail(f"real launcher was called: {args}")

    launcher = attempt_start.FleetLauncher(
        {"profile": Engine("pi", "vendor/model", "medium")},
        role,
        tmp_path,
        no_spawn,
    )

    def inert_launch(*args: object) -> dict[Any, Any]:
        launches.append("attempt")
        return {}

    monkeypatch.setattr(attempt_start, "launch_roots", inert_launch)
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: ALLOWED)
    pending = attempt_start.start_for_readiness(
        tmp_path, receipt, lambda *_: launcher, deadline=int(time.time()) + 60
    )
    assert pending.launch is None
    assert preview(tmp_path)["state"] == "pending"
    assert preview(tmp_path)["state"] == "pending"
    assert launches == ["attempt"]
    worker = Worker(tmp_path, "pi", monkeypatch, task=task)
    assert worker.receipt == receipt
    assert worker.attempt == pending.attempt_id
    assert preview(tmp_path)["state"] == "pending"
    assert launches == ["attempt"]
    monkeypatch.setattr(attempt_finish, "processes", lambda: worker.table)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    findings = fixture_diagnosis(tmp_path)
    assert findings[0][1] == "clock-tick exited 1"
    attempt_accept.accept_diagnosis(tmp_path, worker.attempt, findings, lambda: "lead")
    report = attempt_finish.FinishReport(
        "diagnosed", "Evidence rechecked", {k: v for k, v, _ in findings}
    )
    result = attempt_finish.finish_attempt(
        tmp_path,
        report,
        worker.call,
        attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
    )
    assert (
        attempt_finish.finish_attempt(
            tmp_path,
            report,
            worker.call,
            attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
        )
        == result
    )
    state = preview(tmp_path)
    assert state["state"] == "handled"
    assert state["receipt"] == {
        "state": "handled",
        "receipt": worker.receipt,
        "attempt": worker.attempt,
        "finish_receipt": result,
        "exit_verified": False,
    }
    assert preview(tmp_path) == state
    assert "Evidence:" in (tmp_path / "incident.md").read_text(encoding="utf-8")
    monkeypatch.setattr(attempt_exit, "processes", lambda: {os.getpid(): worker.table[os.getpid()]})
    assert attempt_exit.verify_exit(tmp_path, result).exited
    assert cast(dict[str, object], preview(tmp_path)["receipt"])["exit_verified"] is True
    with transaction(tmp_path, initialize=False) as db:
        db.execute(
            "UPDATE attempt_finishes SET report=?",
            (
                json.dumps(
                    {"outcome": "diagnosed", "summary": "Changed", "evidence": {"known": "wrong"}}
                ),
            ),
        )
    assert preview(tmp_path)["state"] == "unknown"
    encoded = json.dumps({"summary": report.summary, "evidence": report.evidence})
    with transaction(tmp_path, initialize=False) as db:
        db.execute(
            "UPDATE attempt_finishes SET report=?",
            ('{"outcome":"dropped","outcome":"diagnosed",' + encoded[1:],),
        )
    assert preview(tmp_path)["state"] == "unknown"
    with transaction(tmp_path, initialize=False) as db:
        db.execute(
            "UPDATE attempt_finishes SET report=?",
            (
                json.dumps(
                    {"outcome": "diagnosed", "summary": report.summary, "evidence": report.evidence}
                ),
            ),
        )
        db.execute(attempt_drop.SCHEMA)
        db.execute(
            "INSERT INTO attempt_drops(attempt_id, decision, reason) VALUES (?,?,?)",
            (worker.attempt, "a" * 32, "conflict"),
        )
    assert preview(tmp_path)["state"] == "unknown"


def test_document_observations_require_unique_fresh_failed_checks(tmp_path: Path) -> None:
    path = tmp_path / "check.json"
    doc: dict[str, Any] = {
        "schema_version": 1,
        "version": "1.0.0",
        "generated_at": NOW,
        "checks": [{"name": "disk", "pass": False, "message": "unavailable"}],
    }
    path.write_text(json.dumps(doc))
    assert (
        failure_preview.observe("selfcheck", f"disk@{NOW}", path, path, NOW, "1.0.0").state
        == "failure"
    )
    doc["checks"].append({"name": "disk", "pass": True, "message": "ok"})
    path.write_text(json.dumps(doc))
    assert (
        failure_preview.observe("selfcheck", f"disk@{NOW}", path, path, NOW, "1.0.0").state
        == "unknown"
    )
    assert (
        failure_preview.observe("selfcheck", f"disk@{NOW}", path, path, NOW + 301, "1.0.0").state
        == "unknown"
    )
    doc = {
        "schema_version": 1,
        "version": "1.0.0",
        "generated_at": NOW,
        "status": "ok",
        "jobs": [
            {
                "name": "clock-tick",
                "healthy": False,
                "failed_runs": [{"started_at": NOW - 10, "exit": 1}],
            }
        ],
    }
    path.write_text(json.dumps(doc))
    assert (
        failure_preview.observe("health", f"clock-tick@{NOW}", path, path, NOW, "1.0.0").state
        == "failure"
    )
    doc["jobs"][0]["failed_runs"] = []
    path.write_text(json.dumps(doc))
    assert (
        failure_preview.observe("health", f"clock-tick@{NOW}", path, path, NOW, "1.0.0").state
        == "unknown"
    )


def test_restart_recovery_and_deadline(tmp_path: Path) -> None:
    name = "agent__" + datetime.fromtimestamp(NOW).strftime("%Y%m%d-%H%M") + ".json"
    pending = tmp_path / "pending"
    pending.mkdir()
    (pending / name).write_text(
        Intent("restart", "old-session", message="cb_123456789abc").encode()
    )
    history(tmp_path / "history.sqlite3")
    due = due_time(name.split("__")[1].removesuffix(".json"))
    deadline = recovery_deadline(due // 60)
    assert (
        failure_preview.observe(
            "restart", name, tmp_path, tmp_path / "history.sqlite3", deadline - 1, "1.0.0"
        ).state
        == "held"
    )
    assert (
        failure_preview.observe(
            "restart", name, tmp_path, tmp_path / "history.sqlite3", deadline, "1.0.0"
        ).state
        == "failure"
    )
    (pending / name).unlink()
    assert (
        failure_preview.observe(
            "restart", name, tmp_path, tmp_path / "history.sqlite3", deadline, "1.0.0"
        ).state
        == "unknown"
    )


def test_fixture_recheck_records_unknown_after_evidence_disappears(tmp_path: Path) -> None:
    history(tmp_path / "history.sqlite3")
    assert preview(tmp_path)["state"] == "eligible"
    (tmp_path / "history.sqlite3").unlink()
    findings = fixture_diagnosis(tmp_path)
    assert findings[0][1] == "Failure not established"
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["unknown"].startswith("evidence unavailable:")
    assert report["next"] == "A steward should investigate"


def test_restart_hold_and_contradictory_fired_record(tmp_path: Path) -> None:
    name = "agent__" + datetime.fromtimestamp(NOW).strftime("%Y%m%d-%H%M") + ".json"
    pending = tmp_path / "pending"
    pending.mkdir()
    (pending / name).write_text(
        Intent("restart", "old-session", message="cb_123456789abc").encode()
    )
    path = tmp_path / "history.sqlite3"
    history(path)
    due = due_time(name.split("__")[1].removesuffix(".json"))
    deadline = recovery_deadline(due // 60)
    with closing(store.connect(path)) as db:
        store.append(
            db,
            store.Entry(
                due,
                "held",
                None,
                "event",
                {
                    "event": "tick",
                    "at": due,
                    "status": "paused",
                    "apply": True,
                    "decision": "paused",
                },
            ),
        )
    assert (
        failure_preview.observe("restart", name, tmp_path, path, deadline, "1.0.0").state == "held"
    )
    fired = tmp_path / "fired"
    fired.mkdir()
    (fired / name).write_text(json.dumps({"target_minute": 1, "session_id": "invalid"}))
    assert (
        failure_preview.observe("restart", name, tmp_path, path, deadline, "1.0.0").state
        == "unknown"
    )


def test_document_duplicate_fields_are_unknown(tmp_path: Path) -> None:
    path = tmp_path / "check.json"
    path.write_text(
        '{"schema_version":1,"version":"1.0.0","generated_at":1800000000,"checks":[{"name":"disk","pass":false,"pass":true,"message":"bad"}]}'
    )
    assert (
        failure_preview.observe("selfcheck", f"disk@{NOW}", path, path, NOW, "1.0.0").state
        == "unknown"
    )


def test_selfcheck_freshness_identity_and_optional_message(tmp_path: Path) -> None:
    path = tmp_path / "check.json"
    doc = {
        "schema_version": 1,
        "version": "1.0.0",
        "generated_at": NOW,
        "checks": [{"name": "disk", "pass": False}],
    }
    path.write_text(json.dumps(doc))
    assert (
        failure_preview.observe("selfcheck", f"disk@{NOW}", path, path, NOW, "1.0.0").state
        == "failure"
    )
    assert (
        failure_preview.observe("selfcheck", f"disk@{NOW}", path, path, NOW + 301, "1.0.0").state
        == "unknown"
    )
    assert (
        failure_preview.observe("selfcheck", f"disk@{NOW}", path, path, NOW - 1, "1.0.0").state
        == "unknown"
    )
    assert (
        failure_preview.observe("selfcheck", f"disk@0{NOW}", path, path, NOW, "1.0.0").state
        == "unknown"
    )
    assert (
        failure_preview.observe("typo", f"disk@{NOW}", path, path, NOW, "1.0.0").state == "unknown"
    )


def test_history_wal_snapshot_does_not_change_source(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite3"
    history(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute(
            "INSERT INTO events(at,run_id,trigger_id,kind,body) VALUES(?,?,?,?,?)",
            (NOW, "other", None, "event", json.dumps({"event": "fixture", "at": NOW})),
        )
        db.commit()
        before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
        assert preview(tmp_path)["state"] == "eligible"
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_fresh_health_document_cannot_revive_old_failure(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    doc = {
        "schema_version": 1,
        "version": "1.0.0",
        "generated_at": NOW,
        "status": "ok",
        "jobs": [
            {
                "name": "clock-tick",
                "healthy": False,
                "failed_runs": [],
                "last_error": {"at": NOW - 86401, "message": "old"},
                "launchd_last_exit": 1,
                "last_run_at": NOW - 86401,
            }
        ],
    }
    path.write_text(json.dumps(doc))
    assert (
        failure_preview.observe("health", f"clock-tick@{NOW}", path, path, NOW, "1.0.0").state
        == "unknown"
    )


def test_large_valid_document_and_distinct_receipts(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    doc = {
        "schema_version": 1,
        "version": "1.0.0",
        "generated_at": NOW,
        "status": "ok",
        "padding": "x" * 70000,
        "jobs": [
            {
                "name": "clock-tick",
                "healthy": False,
                "failed_runs": [{"started_at": NOW - 1, "exit": 1}],
            }
        ],
    }
    path.write_text(json.dumps(doc))
    name = f"clock-tick@{NOW}"
    assert failure_preview.observe("health", name, path, path, NOW, "1.0.0").state == "failure"
    history(tmp_path / "history.sqlite3")
    task = failure_preview.task_key("run", "run-example")
    record_request(tmp_path, Request(failure_preview.PROJECT, task, "lead", "profile", "fixture"))
    assert preview(tmp_path)["state"] == "pending"
    assert (
        failure_preview.preview("health", name, path, path, tmp_path, NOW, "1.0.0", ALLOWED)[
            "state"
        ]
        == "eligible"
    )


def test_history_duplicate_fields_and_readable_permissions(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite3"
    history(path)
    path.chmod(0o644)
    assert preview(tmp_path)["state"] == "eligible"
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE events SET body=? WHERE kind='run-finish'", ('{"exit":0,"exit":1}',))
        db.commit()
    assert preview(tmp_path)["state"] == "unknown"


def test_restart_with_contradictory_intent_is_unknown(tmp_path: Path) -> None:
    name = "agent__" + datetime.fromtimestamp(NOW).strftime("%Y%m%d-%H%M") + ".json"
    pending = tmp_path / "pending"
    pending.mkdir()
    intent = Intent("restart", "old-session", message="cb_123456789abc").encode()
    (pending / name).write_text(
        intent.replace('"action": "restart"', '"action": "launch", "action": "restart"')
    )
    path = tmp_path / "history.sqlite3"
    history(path)
    deadline = recovery_deadline(due_time(name.split("__")[1].removesuffix(".json")) // 60)
    assert (
        failure_preview.observe("restart", name, tmp_path, path, deadline, "1.0.0").state
        == "unknown"
    )


def test_health_producer_does_not_count_failure_before_later_success(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    failed = health.Run(NOW - 8090, NOW - 8088, 1)
    success = health.Run(NOW - 902, NOW - 900, 0)
    job = health.job_health("clock-tick", [failed, success], [], NOW, 0)
    doc = {
        "schema_version": 1,
        "version": "1.0.0",
        "generated_at": NOW,
        "status": "ok",
        "jobs": [job],
    }
    path.write_text(json.dumps(doc))
    assert job["healthy"] is False
    assert (
        failure_preview.observe("health", f"clock-tick@{NOW}", path, path, NOW, "1.0.0").state
        == "unknown"
    )
    later = health.Run(NOW - 300, NOW - 298, 1)
    doc["jobs"] = [health.job_health("clock-tick", [failed, success, later], [], NOW, 1)]
    path.write_text(json.dumps(doc))
    assert (
        failure_preview.observe("health", f"clock-tick@{NOW}", path, path, NOW, "1.0.0").state
        == "failure"
    )


def test_overlapping_failure_with_empty_message_is_observed(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    success = health.Run(NOW - 902, NOW - 900, 0)
    failure = health.Run(NOW - 901, NOW - 899, 1, [""])
    job = health.job_health("clock-tick", [success, failure], [], NOW, None)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "version": "1.0.0",
                "generated_at": NOW,
                "status": "ok",
                "jobs": [job],
            }
        )
    )
    assert (
        failure_preview.observe("health", f"clock-tick@{NOW}", path, path, NOW, "1.0.0").state
        == "failure"
    )
