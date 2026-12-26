from pathlib import Path

import pytest

from slimemold.diagnostics.standards_runner import (
    CheckOutput,
    ProjectCheckOutput,
    RawCheckResult,
    StandardDef,
)
from slimemold.diagnostics.standards_store import (
    JudgementRecord,
    StoreError,
    apply_check,
    apply_failure,
    apply_record,
    load_state,
    project_document,
    save_state,
)


def _standards(*, docs_judged: bool = True) -> tuple[StandardDef, ...]:
    return (
        StandardDef("lint", "Lint", ("all",), "Linter passes.", False),
        StandardDef("docs", "Docs", ("lib",), "Docs are clear.", docs_judged),
        StandardDef("deploy", "Deploy", ("service",), "Has deploy config.", False),
    )


def _first_output() -> CheckOutput:
    return CheckOutput(
        standards=_standards(),
        projects=(
            ProjectCheckOutput(
                name="widget",
                repo="acme/widget",
                owner="team-alpha",
                kinds=("all", "lib"),
                results={"lint": RawCheckResult(True, None)},
                exceptions={},
            ),
            ProjectCheckOutput(
                name="sprocket",
                repo="acme/sprocket",
                owner="team-beta",
                kinds=("all", "service"),
                results={
                    "lint": RawCheckResult(False, "lint config missing"),
                    "deploy": RawCheckResult(True, None),
                },
                exceptions={},
            ),
        ),
        problems=(),
    )


def test_complete_check_projection_and_judgements() -> None:
    state = apply_check(None, _first_output(), now=1000)
    doc = project_document(state, now=1100, stale_after_days=8)

    assert doc["schema_version"] == 1
    assert doc["generated_at"] == 1100
    assert doc["stale_after_days"] == 8
    assert doc["checked_at"] == 1000
    assert doc["problems"] == []

    projects = doc["projects"]
    assert isinstance(projects, list)
    assert [r["status"] for r in projects[0]["results"]] == [
        "follows",
        "unchecked",
        "not_applicable",
    ]
    assert [r["standard"] for r in projects[0]["results"]] == ["lint", "docs", "deploy"]
    assert projects[0]["results"][1]["checked_at"] is None
    assert projects[0]["results"][2]["checked_at"] is None
    assert projects[1]["results"][0] == {
        "standard": "lint",
        "status": "differs",
        "checked_at": 1000,
        "detail": "lint config missing",
        "reason": None,
    }

    judged = apply_record(
        state,
        JudgementRecord("widget", "docs", "differs", "missing quickstart"),
        now=1200,
    )
    judged_doc = project_document(judged, now=1250, stale_after_days=8)
    assert isinstance(judged_doc["projects"], list)
    assert judged_doc["projects"][0]["results"][1] == {
        "standard": "docs",
        "status": "differs",
        "checked_at": 1200,
        "detail": "missing quickstart",
        "reason": None,
    }

    # Judged result survives a subsequent check run while standard stays judged.
    after_second = apply_check(judged, _first_output(), now=2000)
    second_doc = project_document(after_second, now=2050, stale_after_days=8)
    assert isinstance(second_doc["projects"], list)
    assert second_doc["projects"][0]["results"][1]["status"] == "differs"
    assert second_doc["projects"][0]["results"][1]["checked_at"] == 1200

    # Judged result is dropped when the standard stops being judged.
    unjudged_output = CheckOutput(
        standards=_standards(docs_judged=False),
        projects=_first_output().projects,
        problems=(),
    )
    after_unjudged = apply_check(after_second, unjudged_output, now=3000)
    unjudged_doc = project_document(after_unjudged, now=3050, stale_after_days=8)
    assert isinstance(unjudged_doc["projects"], list)
    assert unjudged_doc["projects"][0]["results"][1]["status"] == "unchecked"
    assert unjudged_doc["projects"][0]["results"][1]["checked_at"] is None


def test_exceptions_precedence_rules() -> None:
    output = CheckOutput(
        standards=_standards(),
        projects=(
            ProjectCheckOutput(
                name="widget",
                repo="acme/widget",
                owner="team-alpha",
                kinds=("all", "lib"),
                results={"lint": RawCheckResult(True, None)},
                exceptions={
                    "lint": "should not override follows",
                    "docs": "approved temporary waiver",
                    "deploy": "should not override not_applicable",
                },
            ),
            ProjectCheckOutput(
                name="sprocket",
                repo="acme/sprocket",
                owner="team-beta",
                kinds=("all", "service"),
                results={
                    "lint": RawCheckResult(False, "lint config missing"),
                    "deploy": RawCheckResult(True, None),
                },
                exceptions={"lint": "legacy build"},
            ),
        ),
        problems=(),
    )
    state = apply_check(None, output, now=1000)
    doc = project_document(state, now=1000, stale_after_days=8)
    assert isinstance(doc["projects"], list)
    # follows wins over exception; unchecked stays unchecked; not_applicable wins over exception
    assert [r["status"] for r in doc["projects"][0]["results"]] == [
        "follows",
        "unchecked",
        "not_applicable",
    ]
    assert doc["projects"][0]["results"][0]["reason"] is None
    # exception wins over differs and keeps detail + reason
    assert doc["projects"][1]["results"][0] == {
        "standard": "lint",
        "status": "exception",
        "checked_at": 1000,
        "detail": "lint config missing",
        "reason": "legacy build",
    }

    # Exception also wins over judged differs.
    judged = apply_record(
        state,
        JudgementRecord("widget", "docs", "differs", "no examples"),
        now=1100,
    )
    judged_doc = project_document(judged, now=1150, stale_after_days=8)
    assert isinstance(judged_doc["projects"], list)
    assert judged_doc["projects"][0]["results"][1] == {
        "standard": "docs",
        "status": "exception",
        "checked_at": 1100,
        "detail": "no examples",
        "reason": "approved temporary waiver",
    }


def test_partial_answer_preserves_missing_project_and_complete_removes_it() -> None:
    initial = apply_check(None, _first_output(), now=1000)

    partial = CheckOutput(
        standards=_standards(),
        projects=(
            ProjectCheckOutput(
                name="widget",
                repo="acme/widget",
                owner="team-alpha",
                kinds=("all", "lib"),
                results={},
                exceptions={},
            ),
        ),
        problems=("could not inspect sprocket",),
    )
    after_partial = apply_check(initial, partial, now=2000)
    doc = project_document(after_partial, now=2100, stale_after_days=8)
    # Top-level checked_at stays at last complete run.
    assert doc["checked_at"] == 1000
    assert doc["problems"] == ["could not inspect sprocket"]
    assert isinstance(doc["projects"], list)
    assert [p["name"] for p in doc["projects"]] == ["widget", "sprocket"]
    # Both widget's omitted lint and sprocket's results kept their old checked_at.
    assert doc["projects"][0]["results"][0]["checked_at"] == 1000
    assert doc["projects"][1]["results"][0]["checked_at"] == 1000

    # Complete run without sprocket removes sprocket from the table.
    complete_removed = CheckOutput(
        standards=_standards(),
        projects=(_first_output().projects[0],),
        problems=(),
    )
    after_complete = apply_check(after_partial, complete_removed, now=3000)
    removed_doc = project_document(after_complete, now=3100, stale_after_days=8)
    assert removed_doc["checked_at"] == 3000
    assert removed_doc["problems"] == []
    assert isinstance(removed_doc["projects"], list)
    assert [p["name"] for p in removed_doc["projects"]] == ["widget"]


def test_failure_keeps_stored_results_until_next_success() -> None:
    initial = apply_check(None, _first_output(), now=1000)
    failed = apply_failure(initial, "check command exited with status 2")
    doc = project_document(failed, now=1500, stale_after_days=8)
    assert doc["checked_at"] == 1000
    assert doc["problems"] == ["check command exited with status 2"]
    assert isinstance(doc["projects"], list)
    assert len(doc["projects"]) == 2

    recovered = apply_check(failed, _first_output(), now=2000)
    recovered_doc = project_document(recovered, now=2050, stale_after_days=8)
    assert recovered_doc["checked_at"] == 2000
    assert recovered_doc["problems"] == []


def test_apply_record_refusals_and_follows_clears_detail() -> None:
    with pytest.raises(ValueError, match="no standards data"):
        apply_record(None, JudgementRecord("widget", "docs", "follows"), now=100)

    state = apply_check(None, _first_output(), now=1000)
    with pytest.raises(ValueError, match="unknown standard"):
        apply_record(state, JudgementRecord("widget", "missing", "follows"), now=1100)
    with pytest.raises(ValueError, match="not judged"):
        apply_record(state, JudgementRecord("widget", "lint", "follows"), now=1100)
    with pytest.raises(ValueError, match="unknown project"):
        apply_record(state, JudgementRecord("missing", "docs", "follows"), now=1100)
    with pytest.raises(ValueError, match="does not apply"):
        apply_record(state, JudgementRecord("sprocket", "docs", "follows"), now=1100)
    with pytest.raises(ValueError, match="status"):
        apply_record(state, JudgementRecord("widget", "docs", "exception"), now=1100)

    updated = apply_record(
        state,
        JudgementRecord("widget", "docs", "follows", "detail ignored on follows"),
        now=1100,
    )
    doc = project_document(updated, now=1100, stale_after_days=8)
    assert isinstance(doc["projects"], list)
    assert doc["projects"][0]["results"][1] == {
        "standard": "docs",
        "status": "follows",
        "checked_at": 1100,
        "detail": None,
        "reason": None,
    }


def test_partial_answer_preserves_omitted_standard_and_exception() -> None:
    initial_output = CheckOutput(
        standards=_standards(),
        projects=(
            ProjectCheckOutput(
                name="widget",
                repo="acme/widget",
                owner="team-alpha",
                kinds=("all", "lib"),
                results={"lint": RawCheckResult(True, None)},
                exceptions={"docs": "approved temporary waiver"},
            ),
            _first_output().projects[1],
        ),
        problems=(),
    )
    initial = apply_check(None, initial_output, now=1000)
    initial = apply_record(initial, JudgementRecord("widget", "docs", "differs", "old note"), 1050)
    before_doc = project_document(initial, now=1060, stale_after_days=8)
    assert isinstance(before_doc["projects"], list)
    assert before_doc["projects"][0]["results"][1]["status"] == "exception"

    partial_missing_std = CheckOutput(
        standards=(_standards()[0],),
        projects=(
            ProjectCheckOutput(
                name="widget",
                repo="acme/widget",
                owner="team-alpha",
                kinds=("all", "lib"),
                results={"lint": RawCheckResult(True, None)},
                exceptions={},
            ),
        ),
        problems=("docs standard check failed",),
    )
    after = apply_check(initial, partial_missing_std, now=2000)
    doc = project_document(after, now=2100, stale_after_days=8)
    assert isinstance(doc["standards"], list)
    assert [s["id"] for s in doc["standards"]] == ["lint", "docs", "deploy"]
    assert isinstance(doc["projects"], list)
    assert doc["projects"][0]["results"][1] == {
        "standard": "docs",
        "status": "exception",
        "checked_at": 1050,
        "detail": "old note",
        "reason": "approved temporary waiver",
    }


def test_failure_on_empty_state_and_sanitization() -> None:
    failed = apply_failure(None, "bad\x1b[31moutput")
    assert failed.run_problem == "bad?[31moutput"
    with pytest.raises(ValueError, match="no standards data"):
        apply_record(failed, JudgementRecord("widget", "docs", "follows"), now=100)


def test_save_and_load_state_roundtrip_and_corruption(tmp_path: Path) -> None:
    store = tmp_path / "standards.json"
    assert load_state(store) is None

    state = apply_check(None, _first_output(), now=1000)
    state = apply_record(state, JudgementRecord("widget", "docs", "differs", "needs guide"), 1100)
    save_state(store, state)
    loaded = load_state(store)
    assert loaded == state

    store.write_text("{bad json", encoding="utf-8")
    with pytest.raises(StoreError):
        load_state(store)

    store.write_text('{"store_version": 99}', encoding="utf-8")
    with pytest.raises(StoreError):
        load_state(store)
