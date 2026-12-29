import errno
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from slimemold.diagnostics import leftover_alerts
from slimemold.runtime import files


def test_a_clock_leftover_opt_in_accepts_no_routing_override(tmp_path: Path) -> None:
    path = tmp_path / leftover_alerts.CONFIG
    path.write_text('enabled = true\nroom = "different-room"\n')
    with pytest.raises(ValueError, match="expected only enabled"):
        leftover_alerts.enabled(path)


def test_a_link_is_read_only_when_the_caller_asks_to_follow_it(tmp_path: Path) -> None:
    (tmp_path / "target").write_bytes(b"data")
    link = tmp_path / "link"
    link.symlink_to("target")
    with pytest.raises(OSError) as refused:
        files.read_file(link, 16)
    assert refused.value.errno == errno.ELOOP
    assert files.read_file(link, 16, follow=True) == b"data"
    with pytest.raises(ValueError, match="exceeds its size limit"):
        files.read_file(link, 3, follow=True)


def test_timing_out_the_worker_removes_its_private_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launches = tmp_path / "launches"
    launches.mkdir()
    record = launches / "existing.json"
    record.write_text("fixture")

    def interrupted(
        argv: list[str], env: Mapping[str, str], text: str | None, timeout: float
    ) -> tuple[int, str, str]:
        scratch = Path(argv[-1])
        assert scratch.parent == tmp_path
        assert scratch.stat().st_mode & 0o777 == 0o700
        assert timeout == 0.1
        (scratch / "partial-copy").write_bytes(b"not a usable snapshot")
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(leftover_alerts, "exchange", interrupted)
    with pytest.raises(leftover_alerts.ScanUnavailable, match="observation timed out") as failure:
        leftover_alerts.observe(launches, tmp_path / "bellhop.sqlite", {}, 0.1)
    assert failure.value.issue == "observation_timeout"
    assert list(tmp_path.iterdir()) == [launches]
    assert record.read_text() == "fixture"


def test_finished_finding_alert_omits_receipt_when_absent() -> None:
    finding: dict[str, object] = {
        "id": "worker.pi." + "a" * 32,
        "agent": "worker",
        "harness": "pi",
        "launch_id": "b" * 32,
        "session_id": None,
        "reason": "finished",
        "processes": [{"pid": 10, "started_at": 1_800_000_000}],
        "task": "project/work",
        "lead": "lead",
    }
    alerts = leftover_alerts.complete_alerts({"status": "ok", "issues": [], "findings": [finding]})
    assert alerts is not None and len(alerts) == 1
    assert "worker" in alerts[0].text
    assert "project/work" in alerts[0].text
    assert "lead" in alerts[0].text
    assert "slimemold spore close." in alerts[0].text


def test_enabled_follows_config_links_while_state_refuses_symlinks(tmp_path: Path) -> None:
    store = tmp_path / ".slimemold-rules" / "current"
    store.mkdir(parents=True)
    for name, value in (
        (leftover_alerts.CONFIG, True),
        ("leftover-coverage-alerts.toml", False),
    ):
        (store / name).write_text(f"enabled = {'true' if value else 'false'}\n")
        link = tmp_path / name
        link.symlink_to(Path(".slimemold-rules", "current", name))
        assert leftover_alerts.enabled(link) is value
    (store / "oversized.toml").write_bytes(b"enabled = true\n" + b" " * 1024)
    big_link = tmp_path / "oversized.toml"
    big_link.symlink_to(Path(".slimemold-rules", "current", "oversized.toml"))
    with pytest.raises(ValueError, match="exceeds its size limit"):
        leftover_alerts.enabled(big_link)
    target_state = tmp_path / "state-target.json"
    target_state.write_text('{"handled": []}\n')
    target_state.chmod(0o600)
    state_link = tmp_path / leftover_alerts.STATE
    state_link.symlink_to("state-target.json")
    with pytest.raises(OSError) as refused:
        leftover_alerts.load_handled(state_link)
    assert refused.value.errno == errno.ELOOP
