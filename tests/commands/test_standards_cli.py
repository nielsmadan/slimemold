import json
import sys
import threading
import time
from pathlib import Path

import pytest

from slimemold import cli
from slimemold.commands.standards_cli import UNCONFIGURED_PROBLEM, format_table
from slimemold.diagnostics.standards_store import STORE_NAME, check_lock


def _write_check_script(
    path: Path, payload: dict[str, object], *, sleep_seconds: float = 0
) -> None:
    lines = ["import time"]
    if sleep_seconds:
        lines.append(f"time.sleep({sleep_seconds})")
    lines.append(f"print({json.dumps(payload)!r})")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_config(path: Path, script: Path, *, stale_days: int = 8, timeout: int = 30) -> None:
    path.write_text(
        f'command = ["{sys.executable}", "{script}"]\n'
        f"stale_after_days = {stale_days}\n"
        f"timeout_seconds = {timeout}\n",
        encoding="utf-8",
    )


def _sample_payload() -> dict[str, object]:
    return {
        "schema_version": 1,
        "standards": [
            {
                "id": "lint",
                "title": "Lint",
                "kinds": ["all"],
                "description": "Linter passes.",
                "judged": False,
            },
            {
                "id": "docs",
                "title": "Docs",
                "kinds": ["lib"],
                "description": "Docs are clear.",
                "judged": True,
            },
        ],
        "projects": [
            {
                "name": "widget",
                "repo": "acme/widget",
                "owner": "team-alpha",
                "kinds": ["all", "lib"],
                "results": {"lint": {"follows": False, "detail": "no linter config"}},
                "exceptions": {},
            }
        ],
        "problems": [],
    }


def test_unconfigured_exits_zero_with_empty_lists_and_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "missing.toml"
    state_dir = tmp_path / "state"

    assert (
        cli.main(["standards", "--json", "--config", str(config), "--state-dir", str(state_dir)])
        == 0
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema_version"] == 1
    assert doc["checked_at"] is None
    assert doc["standards"] == []
    assert doc["projects"] == []
    assert doc["problems"] == [UNCONFIGURED_PROBLEM]
    assert doc["totals"] is None

    assert cli.main(["standards", "--config", str(config), "--state-dir", str(state_dir)]) == 0
    assert UNCONFIGURED_PROBLEM in capsys.readouterr().out

    assert (
        cli.main(["standards", "check", "--config", str(config), "--state-dir", str(state_dir)])
        == 1
    )
    assert UNCONFIGURED_PROBLEM in capsys.readouterr().err


def test_check_record_show_and_table_formatting(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "check.py"
    _write_check_script(script, _sample_payload())
    config = tmp_path / "standards.toml"
    _write_config(config, script)
    state_dir = tmp_path / "state"

    assert (
        cli.main(["standards", "check", "--config", str(config), "--state-dir", str(state_dir)])
        == 0
    )
    assert "Checked 1 projects against 2 standards." in capsys.readouterr().out

    assert (
        cli.main(
            [
                "standards",
                "record",
                "--project",
                "widget",
                "--standard",
                "docs",
                "--status",
                "follows",
                "--config",
                str(config),
                "--state-dir",
                str(state_dir),
            ]
        )
        == 0
    )
    assert "Recorded follows" in capsys.readouterr().out

    assert (
        cli.main(["standards", "--json", "--config", str(config), "--state-dir", str(state_dir)])
        == 0
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["projects"][0]["results"][0]["status"] == "differs"
    assert doc["projects"][0]["results"][1]["status"] == "follows"
    assert doc["projects"][0]["results"][0]["stale"] is False
    assert doc["totals"] == {
        "complete": True,
        "differs": 1,
        "follows": 1,
        "exception": 0,
        "not_applicable": 0,
        "unchecked": 0,
        "old": 0,
        "problems": 1,
        "affected_projects": 1,
        "total_projects": 1,
    }

    assert cli.main(["standards", "--config", str(config), "--state-dir", str(state_dir)]) == 0
    table = capsys.readouterr().out
    assert "widget" in table
    assert "differs" in table
    assert "follows" in table
    assert "no linter config" in table


def test_concurrent_check_is_refused_while_reader_never_waits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "check.py"
    _write_check_script(script, _sample_payload())
    config = tmp_path / "standards.toml"
    _write_config(config, script)
    state_dir = tmp_path / "state"

    assert (
        cli.main(["standards", "check", "--config", str(config), "--state-dir", str(state_dir)])
        == 0
    )
    capsys.readouterr()

    with check_lock(state_dir):
        assert (
            cli.main(["standards", "check", "--config", str(config), "--state-dir", str(state_dir)])
            == 1
        )
        assert "already running" in capsys.readouterr().err

        # Reader does not wait on the check lock.
        assert (
            cli.main(
                ["standards", "--json", "--config", str(config), "--state-dir", str(state_dir)]
            )
            == 0
        )
        doc = json.loads(capsys.readouterr().out)
        assert doc["projects"][0]["name"] == "widget"


def test_record_succeeds_during_running_check_and_survives_merge(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fast_script = tmp_path / "fast.py"
    _write_check_script(fast_script, _sample_payload())
    started = tmp_path / "started"
    release = tmp_path / "release"
    gated_script = tmp_path / "gated.py"
    gated_script.write_text(
        "import time\n"
        "from pathlib import Path\n"
        f"Path({str(started)!r}).write_text('ready')\n"
        f"while not Path({str(release)!r}).exists():\n"
        "    time.sleep(0.01)\n"
        f"print({json.dumps(_sample_payload())!r})\n",
        encoding="utf-8",
    )
    config = tmp_path / "standards.toml"
    state_dir = tmp_path / "state"

    _write_config(config, fast_script)
    assert (
        cli.main(["standards", "check", "--config", str(config), "--state-dir", str(state_dir)])
        == 0
    )
    capsys.readouterr()

    _write_config(config, gated_script)
    check_rc: list[int] = []

    def run_gated_check() -> None:
        check_rc.append(
            cli.main(["standards", "check", "--config", str(config), "--state-dir", str(state_dir)])
        )

    worker = threading.Thread(target=run_gated_check)
    worker.start()
    deadline = time.monotonic() + 5.0
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert started.exists()

    rc = cli.main(
        [
            "standards",
            "record",
            "--project",
            "widget",
            "--standard",
            "docs",
            "--status",
            "differs",
            "--detail",
            "recorded during check",
            "--config",
            str(config),
            "--state-dir",
            str(state_dir),
        ]
    )
    release.write_text("go")
    worker.join(timeout=5)
    capsys.readouterr()

    assert rc == 0
    assert check_rc == [0]

    assert (
        cli.main(["standards", "--json", "--config", str(config), "--state-dir", str(state_dir)])
        == 0
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["projects"][0]["results"][1]["status"] == "differs"
    assert doc["projects"][0]["results"][1]["detail"] == "recorded during check"


def test_failing_check_persists_problem_and_table_marks_stale_boundary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "check.py"
    _write_check_script(script, _sample_payload())
    config = tmp_path / "standards.toml"
    _write_config(config, script, stale_days=1)
    state_dir = tmp_path / "state"

    assert (
        cli.main(["standards", "check", "--config", str(config), "--state-dir", str(state_dir)])
        == 0
    )
    capsys.readouterr()

    fail_script = tmp_path / "fail.py"
    fail_script.write_text("import sys\nsys.exit(2)\n", encoding="utf-8")
    _write_config(config, fail_script, stale_days=1)
    assert (
        cli.main(["standards", "check", "--config", str(config), "--state-dir", str(state_dir)])
        == 1
    )
    assert "status 2" in capsys.readouterr().err

    assert (
        cli.main(["standards", "--json", "--config", str(config), "--state-dir", str(state_dir)])
        == 0
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["projects"][0]["name"] == "widget"
    assert doc["problems"] == ["check command exited with status 2"]

    checked_at = doc["checked_at"]
    exact_boundary = {**doc, "generated_at": checked_at + 86400}
    past_boundary = {**doc, "generated_at": checked_at + 86401}
    assert "differs*" not in format_table(exact_boundary)
    assert "differs*" in format_table(past_boundary)


def test_unreadable_config_and_store_report_problems(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "standards.toml"
    state_dir = tmp_path / "state"
    config.write_text("bad = 1\n", encoding="utf-8")

    assert (
        cli.main(["standards", "--json", "--config", str(config), "--state-dir", str(state_dir)])
        == 0
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["projects"] == []
    assert len(doc["problems"]) == 1

    script = tmp_path / "check.py"
    _write_check_script(script, _sample_payload())
    _write_config(config, script)
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / STORE_NAME).write_text("{corrupt", encoding="utf-8")

    assert (
        cli.main(["standards", "--json", "--config", str(config), "--state-dir", str(state_dir)])
        == 0
    )
    corrupt_doc = json.loads(capsys.readouterr().out)
    assert corrupt_doc["projects"] == []
    assert len(corrupt_doc["problems"]) == 1
