from pathlib import Path

import pytest

from slimemold.alerts import Alert, Failure, alerts, failures, load_command, load_position
from slimemold.store import Entry, Record


def run(
    name: str, first: int, exit: int, *, service: bool = True, error: str | None = None
) -> list[Record]:
    start = {"job": "clock-tick", "version": "1.2.3", "service": service, "pid": 1}
    event = {"event": "tick", "status": "error", "error": error, "at": 1_800_000_000}
    entries = [
        Entry(1_800_000_000, name, None, "run-start", start),
        *([Entry(1_800_000_000, name, None, "event", event)] if error else []),
        Entry(1_800_000_060, name, None, "run-finish", {"exit": exit}),
    ]
    return [Record(first + offset, entry) for offset, entry in enumerate(entries)]


def test_failed_service_runs_after_the_position_are_failures() -> None:
    records = [
        *run("run_before", 1, 1),
        *run("run_ok", 3, 0),
        *run("run_manual", 5, 1, service=False),
        *run("run_failed", 7, 1, error="schedule unreadable"),
        *run("run_silent", 10, 2),
    ]
    assert failures(records, 2) == [
        Failure(9, "run_failed", "clock-tick", 1_800_000_060, 1, "schedule unreadable"),
        Failure(11, "run_silent", "clock-tick", 1_800_000_060, 2, None),
    ]


def test_each_failure_is_one_alert_keyed_by_its_run() -> None:
    failed = [Failure(9, "run_failed", "clock-tick", 1_800_000_060, 1, "schedule unreadable")]
    assert alerts(failed) == [
        Alert(
            "slimemold-run-run_failed",
            "clock-tick failed with exit 1 at 2027-01-15 08:01 UTC: schedule unreadable",
            9,
        )
    ]


def test_failures_beyond_the_batch_are_summed_up_in_one_alert() -> None:
    failed = [Failure(n, f"run_{n}", "clock-nudge", 1_800_000_060, 1, None) for n in range(1, 6)]
    sent = alerts(failed)
    assert [(a.key, a.through) for a in sent] == [
        ("slimemold-run-run_1", 1),
        ("slimemold-run-run_2", 2),
        ("slimemold-run-run_3", 3),
        ("slimemold-runs-through-run_5", 5),
    ]
    assert sent[-1].text == (
        "2 more clock runs failed since; the latest: "
        "clock-nudge failed with exit 1 at 2027-01-15 08:01 UTC"
    )


def test_no_alerts_file_means_alerting_is_off(tmp_path: Path) -> None:
    assert load_command(tmp_path / "alerts.toml") is None


def test_the_alert_command_is_read_as_an_argv_list(tmp_path: Path) -> None:
    path = tmp_path / "alerts.toml"
    path.write_text('command = ["/bin/send", "room", "--key", "{key}"]\n')
    assert load_command(path) == ("/bin/send", "room", "--key", "{key}")


@pytest.mark.parametrize(
    "text",
    [
        'command = "/bin/send {key}"\n',
        "command = []\n",
        'command = ["send", "{key}"]\n',
        'command = ["/bin/send"]\n',
        'command = ["/bin/send", "{key}", "{key}"]\n',
        'command = ["/bin/send", "{key}"]\nroom = "alerts"\n',
    ],
)
def test_a_malformed_alert_command_is_refused(text: str, tmp_path: Path) -> None:
    path = tmp_path / "alerts.toml"
    path.write_text(text)
    with pytest.raises(ValueError, match="expected command"):
        load_command(path)


@pytest.mark.parametrize("text", ["", "not json", "[]", '{"after": "7"}', '{"after": true}'])
def test_an_unreadable_position_counts_as_none(text: str, tmp_path: Path) -> None:
    path = tmp_path / "alerts.json"
    path.write_text(text)
    assert load_position(path) is None
