import json
import sys
from pathlib import Path

import pytest

from slimemold.diagnostics.standards_runner import (
    CommandFailedError,
    CommandNotFoundError,
    CommandOutputError,
    CommandOutputLimitError,
    CommandTimeoutError,
    parse_output,
    run_check,
)


def _sample_payload() -> dict[str, object]:
    return {
        "schema_version": 1,
        "standards": [
            {
                "id": "lint",
                "title": "Lint",
                "kinds": ["all"],
                "description": "Repository passes linter.",
                "judged": False,
            },
            {
                "id": "architecture",
                "title": "Architecture",
                "kinds": ["service"],
                "description": "Service follows boundary rules.",
                "judged": True,
            },
        ],
        "projects": [
            {
                "name": "widget",
                "repo": "acme/widget",
                "owner": "team-alpha",
                "kinds": ["service"],
                "results": {
                    "lint": {"follows": False, "detail": "missing linter config"},
                },
                "exceptions": {"lint": "legacy package"},
            }
        ],
        "problems": [],
    }


def test_parse_output_valid_and_normalizes_all_kind() -> None:
    raw = json.dumps(_sample_payload()).encode("utf-8")
    parsed = parse_output(raw)
    assert len(parsed.standards) == 2
    assert parsed.standards[0].id == "lint"
    assert parsed.standards[1].judged is True
    assert len(parsed.projects) == 1
    proj = parsed.projects[0]
    assert proj.kinds == ("all", "service")
    assert proj.results["lint"].follows is False
    assert proj.results["lint"].detail == "missing linter config"
    assert proj.exceptions == {"lint": "legacy package"}


def test_parse_output_clears_detail_when_follows_true() -> None:
    payload = _sample_payload()
    projects = payload["projects"]
    assert isinstance(projects, list)
    projects[0]["results"] = {"lint": {"follows": True, "detail": "ignored"}}
    parsed = parse_output(json.dumps(payload).encode("utf-8"))
    assert parsed.projects[0].results["lint"].follows is True
    assert parsed.projects[0].results["lint"].detail is None


@pytest.mark.parametrize(
    "mutator",
    [
        lambda d: d.update(schema_version=2),
        lambda d: d.update(schema_version=True),
        lambda d: d.update(extra="nope"),
        lambda d: d.pop("problems"),
        lambda d: d.update(standards=[{**d["standards"][0], "judged": "no"}]),
        lambda d: d.update(standards=[{**d["standards"][0], "id": "bad\nline"}]),
        lambda d: d.update(standards=[{**d["standards"][0], "kinds": ["all", "all"]}]),
        lambda d: d.update(standards=[d["standards"][0], d["standards"][0]]),
        lambda d: d.update(projects=[d["projects"][0], d["projects"][0]]),
        lambda d: d["projects"][0]["results"].update(unknown={"follows": True}),
        lambda d: d["projects"][0]["results"].update(architecture={"follows": True}),
        lambda d: d["projects"][0]["results"].update(lint={"follows": "yes"}),
        lambda d: d["projects"][0]["results"].update(lint={"follows": False, "detail": "a\nb"}),
        lambda d: d["projects"][0]["exceptions"].update(unknown="why"),
        lambda d: d["projects"][0]["exceptions"].update(lint="   "),
        lambda d: d.update(problems=["bad\x07bell"]),
    ],
)
def test_parse_output_rejects_invalid_shapes(mutator: object) -> None:
    payload = _sample_payload()
    assert callable(mutator)
    mutator(payload)
    with pytest.raises(CommandOutputError):
        parse_output(json.dumps(payload).encode("utf-8"))


def test_parse_output_rejects_empty_and_nan() -> None:
    with pytest.raises(CommandOutputError):
        parse_output(b"   ")
    with pytest.raises(CommandOutputError):
        parse_output(b'{"schema_version": NaN}')


def test_run_check_success_and_error_modes(tmp_path: Path) -> None:
    script = tmp_path / "check.py"
    script.write_text(
        f"print({json.dumps(_sample_payload())!r})\n",
        encoding="utf-8",
    )
    out = run_check([sys.executable, str(script)], timeout_seconds=10)
    assert out.projects[0].name == "widget"

    fail_script = tmp_path / "fail.py"
    fail_script.write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
    with pytest.raises(CommandFailedError, match="status 3"):
        run_check([sys.executable, str(fail_script)], timeout_seconds=10)

    slow_script = tmp_path / "slow.py"
    slow_script.write_text("import time\ntime.sleep(5)\n", encoding="utf-8")
    with pytest.raises(CommandTimeoutError):
        run_check([sys.executable, str(slow_script)], timeout_seconds=0.2)

    noisy_script = tmp_path / "noisy.py"
    noisy_script.write_text("print('x' * 5000)\n", encoding="utf-8")
    with pytest.raises(CommandOutputLimitError):
        run_check([sys.executable, str(noisy_script)], timeout_seconds=10, max_output_bytes=1024)

    with pytest.raises(CommandNotFoundError):
        run_check([str(tmp_path / "missing-binary")], timeout_seconds=10)
