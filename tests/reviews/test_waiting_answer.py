import io
import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from reviews.test_waiting import DAY, Waits, keys, requested, task, utc
from reviews.test_waiting import waits as waits  # noqa: PLC0414
from reviews.test_waiting_snooze import snooze_cmd
from reviews.test_work import NOW
from reviews.test_work import fleet as fleet  # noqa: PLC0414
from slimemold.cli import main
from slimemold.commands import waiting_answer
from slimemold.reviews import waiting, waiting_answers
from slimemold.reviews.github import Requests
from slimemold.scheduler.clock_io import ServiceError, Services

WRITER = """
import json, sys, time
from pathlib import Path
root = Path(sys.argv[1])
answer = json.load(sys.stdin)
with (root / "calls").open("a") as out:
    print(json.dumps(answer), file=out)
print(answer["text"])
print(answer["text"], file=sys.stderr)
if (root / "hang").exists():
    time.sleep(60)
if (root / "fail").exists():
    sys.exit(1)
with (root / "recorded").open("a") as out:
    print(json.dumps(answer), file=out)
source = root / "listed.json"
data = json.loads(source.read_text())
data["tasks"] = [t for t in data["tasks"] if t["key"] != answer["key"]]
source.write_text(json.dumps(data))
if (root / "lost-reply").exists():
    sys.exit(1)
"""


def configure(waits: Waits, *rows: object, **changes: Any) -> None:
    root = waits.fleet.root
    settings = {
        "confirm_tag": "try",
        "asked_by_field": "asker",
        "detail_field": "instructions",
        "decision_tag": "choice",
        "parked_tag": "hold",
        "answer_fallback": "birch",
        "answer_command": [sys.executable, "-c", WRITER, str(root)],
    }
    waits.fleet.tasks(*rows, **(settings | changes))
    sync = waits.fleet.config.read_text()
    if "clock_recipients" not in sync:
        waits.fleet.config.write_text('clock_recipients = ["lead", "birch"]\n' + sync)
    waits.poll()


def args(waits: Waits, key: str, outcome: str) -> list[str]:
    return [
        "waiting",
        "answer",
        key,
        f"--{outcome}",
        "--config",
        str(waits.fleet.root / "poll.toml"),
        "--state-dir",
        str(waits.fleet.state),
    ]


def answer(
    waits: Waits,
    capsys: pytest.CaptureFixture[str],
    text: bytes = b"",
    *,
    key: str = "P-1",
    outcome: str = "confirm",
) -> dict[str, Any]:
    capsys.readouterr()
    waits.patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(text)))
    code = main(args(waits, key, outcome))
    output = capsys.readouterr()
    assert output.err == ""
    result: dict[str, Any] = json.loads(output.out)
    assert result["key"] == key and result["event"] == "waiting-answer"
    assert code == (0 if result["status"] == "answered" else 1)
    assert "text" not in result
    return result


def calls(waits: Waits) -> list[dict[str, Any]]:
    path = waits.fleet.root / "calls"
    return [json.loads(row) for row in path.read_text().splitlines()] if path.exists() else []


def trial(asker: str = "lead") -> dict[str, object]:
    return task(1, tags=("for-keeper", "try"), asker=asker, instructions="Try it once")


def test_confirm_fields_priority_and_snoozed_answer(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(
        waits,
        trial(),
        task(2, tags=("for-keeper", "try", "choice"), asker="lead"),
        task(3, tags=("for-keeper", "try", "choice", "hold")),
        task(4, state="blocked", why="Ada", tags=("try",), instructions="x" * 1500),
    )
    items = waits.shown(capsys)["items"]
    assert [i["needs"] for i in items] == ["confirm", "decision", "parked", "confirm"]
    assert items[0]["asked_by"] == "lead" and items[0]["detail"] == "Try it once"
    assert "asked_by" not in items[1]
    assert items[3]["detail"] == "x" * 999 + "…"
    assert snooze_cmd(waits, capsys, "P-1", utc(NOW + DAY))[0] == 0
    snoozed = waits.shown(capsys)["snoozed"][0]
    assert {k: snoozed[k] for k in ("needs", "asked_by", "detail")} == {
        "needs": "confirm",
        "asked_by": "lead",
        "detail": "Try it once",
    }
    saved = (waits.fleet.state / waiting.NAME).read_bytes()
    result = answer(waits, capsys, b"worked\n")
    assert result["status"] == "answered"
    assert calls(waits) == [
        {
            "schema_version": 1,
            "key": "P-1",
            "id": result["id"],
            "outcome": "confirm",
            "at": utc(NOW),
            "text": "worked\n",
        }
    ]
    assert (waits.fleet.state / waiting.NAME).read_bytes() == saved
    assert waits.shown(capsys)["snoozed"] == []
    assert snooze_cmd(waits, capsys, "P-1", utc(NOW + DAY))[1]["reason"] == "unknown-key"
    assert answer(waits, capsys)["reason"] == "unknown-key"
    waits.poll(at=NOW + 1)
    assert keys(waits.shown(capsys)) == ["P-2", "P-3", "P-4"]
    configure(waits, trial())
    assert keys(waits.shown(capsys)) == ["P-1"]
    assert answer(waits, capsys)["id"] != result["id"]


def test_a_trial_described_by_its_hold_reason_carries_the_text_once(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    steps = "Open the window and look at the list. " * 15
    configure(
        waits,
        task(1, tags=("for-keeper", "try"), asker="lead", why=steps),
        detail_field="why",
    )

    item = waits.shown(capsys)["items"][0]

    assert item["reason"] == steps.strip()
    assert "detail" not in item
    assert answer(waits, capsys)["status"] == "answered"


@pytest.mark.parametrize(
    ("key", "text", "reason"),
    [
        ("P-9", b"", "unknown-key"),
        ("P-2", b"", "not-confirm"),
        ("P-3", b"", "not-confirm"),
        ("P-4", b"", "not-confirm"),
        ("o/project#12", b"", "not-confirm"),
        ("P-1", b"x" * 4097, "text-too-long"),
        ("P-1", b"\xff", "invalid-utf8"),
    ],
)
def test_refusals(
    waits: Waits, capsys: pytest.CaptureFixture[str], key: str, text: bytes, reason: str
) -> None:
    waits.answer = Requests((requested(12),))
    configure(
        waits,
        trial(),
        task(2, tags=("for-keeper", "choice")),
        task(3, tags=("for-keeper", "hold")),
        task(4, tags=("for-keeper",)),
    )
    result = answer(waits, capsys, text, key=key)
    assert (result["status"], result["reason"]) == ("refused", reason)
    assert calls(waits) == []


@pytest.mark.parametrize("name", [waiting.NAME, waiting.SNOOZES])
def test_damaged_list_refused(waits: Waits, capsys: pytest.CaptureFixture[str], name: str) -> None:
    configure(waits, trial())
    (waits.fleet.state / name).write_text("{")
    assert answer(waits, capsys)["reason"] == "list-unavailable"
    assert calls(waits) == []


def test_disabled_and_legacy_installation(waits: Waits, capsys: pytest.CaptureFixture[str]) -> None:
    configure(waits, trial(), answer_command=None)
    assert answer(waits, capsys)["reason"] == "no-answer-command"
    waits.fleet.tasks(trial())
    waits.poll()
    item = waits.shown(capsys)["items"][0]
    assert item["needs"] is None and "asked_by" not in item and "detail" not in item
    assert answer(waits, capsys)["reason"] == "not-confirm"
    assert calls(waits) == []
    assert not (waits.fleet.state / waiting_answers.NAME).exists()


@pytest.mark.parametrize(
    ("failure", "seconds", "error"),
    [
        pytest.param("fail", 30, "answer-command-failed", id="fail"),
        pytest.param("hang", 0.3, "answer-command-timeout", id="hang"),
    ],
)
def test_retry_retains_private_input_until_written(
    waits: Waits,
    capsys: pytest.CaptureFixture[str],
    *,
    failure: str,
    seconds: float,
    error: str,
) -> None:
    configure(waits, trial())
    trigger = waits.fleet.root / failure
    trigger.touch()
    note = "private feedback 🎯\n".encode()
    with waits.patch.context() as patch:
        patch.setattr(waiting_answers, "SECONDS", seconds)
        first = answer(waits, capsys, note)
    assert first["error"] == error
    journal = waits.fleet.state / waiting_answers.NAME
    assert journal.stat().st_mode & 0o777 == 0o600
    assert waiting_answers.load(waits.fleet.state)[first["id"]].text == note.decode()
    assert keys(waits.shown(capsys)) == ["P-1"]
    trigger.unlink()
    waits.clock += 60
    assert answer(waits, capsys, note)["id"] == first["id"]
    recorded = json.loads((waits.fleet.root / "recorded").read_text())
    assert (recorded["id"], recorded["text"]) == (first["id"], note.decode())
    assert recorded == calls(waits)[0]
    assert b"private feedback" not in journal.read_bytes()
    assert keys(waits.shown(capsys)) == []


@pytest.mark.parametrize(
    ("failure", "outcome", "text"),
    [
        ("fail", "confirm", b"new text"),
        ("fail", "error", b"original"),
        ("lost-reply", "error", b"original"),
    ],
)
def test_changed_answer_replaces_unfinished_write(
    waits: Waits, capsys: pytest.CaptureFixture[str], failure: str, outcome: str, text: bytes
) -> None:
    configure(waits, trial(""), answer_fallback=None)
    trigger = waits.fleet.root / failure
    trigger.touch()
    first = answer(waits, capsys, b"original")
    assert first["error"] == "answer-command-failed"
    waits.poll(at=NOW + 60)
    assert keys(waits.shown(capsys)) == ["P-1"]
    trigger.unlink()
    second = answer(waits, capsys, text, outcome=outcome)
    assert second["status"] == "answered" and second["id"] != first["id"]
    attempts = calls(waits)
    assert [a["at"] for a in attempts] == [utc(NOW), utc(NOW + 60)]
    assert attempts[1]["outcome"] == outcome and attempts[1]["text"] == text.decode()
    recorded = (waits.fleet.root / "recorded").read_text().splitlines()
    assert [json.loads(row) for row in recorded] == (
        attempts if failure == "lost-reply" else attempts[1:]
    )
    saved = waiting_answers.load(waits.fleet.state)
    assert set(saved) == {second["id"]}
    assert saved[second["id"]].text is None and saved[second["id"]].written_at is not None
    assert keys(waits.shown(capsys)) == []
    waits.poll(at=NOW + 120)
    assert keys(waits.shown(capsys)) == []
    assert not waiting_answers.load(waits.fleet.state)


def test_replacing_a_failed_answer_keeps_other_records(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    def offline(self: Services, *argv: str) -> dict[str, object]:
        raise ServiceError("offline")

    waits.patch.setattr(Services, "board", offline)
    configure(
        waits, trial(), task(2, tags=("for-keeper", "try")), task(3, tags=("for-keeper", "try"))
    )
    queued = answer(waits, capsys, key="P-2", outcome="error")
    assert queued["notification"] == "pending"
    (waits.fleet.root / "fail").touch()
    other = answer(waits, capsys, b"other task", key="P-3")
    first = answer(waits, capsys, b"old note")
    second = answer(waits, capsys, b"new note")
    assert second["error"] == "answer-command-failed" and second["id"] != first["id"]
    saved = waiting_answers.load(waits.fleet.state)
    assert set(saved) == {queued["id"], other["id"], second["id"]}
    assert saved[queued["id"]].notify
    assert saved[other["id"]].text == "other task"
    assert saved[second["id"]].text == "new note"
    assert keys(waits.shown(capsys)) == ["P-1", "P-3"]


def test_concurrent_processes_write_once(waits: Waits) -> None:
    configure(waits, trial())
    command = [sys.executable, "-m", "slimemold", *args(waits, "P-1", "confirm")]
    with (
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as first,
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as second,
    ):
        try:
            outputs = [json.loads(child.communicate(timeout=10)[0]) for child in (first, second)]
        except BaseException:
            for child in (first, second):
                if child.returncode is None:
                    child.kill()
            raise
    assert {first.returncode, second.returncode} == {0, 1}
    assert {output["status"] for output in outputs} == {"answered", "refused"}
    assert len(calls(waits)) == 1


def test_snooze_and_poll_can_finish_during_the_write(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(waits, trial(), task(2, tags=("for-keeper",)))
    write = waiting_answers.write
    waits.patch.setattr(waiting, "LOCK_WAIT", 0.05)

    def overlap(
        command: tuple[str, ...], env: Mapping[str, str], entry: waiting_answers.Answer
    ) -> str | None:
        assert snooze_cmd(waits, capsys, "P-2", utc(NOW + DAY))[0] == 0
        problem = write(command, env, entry)
        waits.poll(at=NOW + 1)
        stored = waiting.load(waits.fleet.state / waiting.NAME)
        assert stored is not None and stored.tasks.read_at == NOW + 1
        return problem

    waits.patch.setattr(waiting_answers, "write", overlap)
    assert answer(waits, capsys)["status"] == "answered"
    shown = waits.shown(capsys)
    assert keys(shown) == []
    assert [item["key"] for item in shown["snoozed"]] == ["P-2"]


def test_poll_keeps_a_retry_after_the_writer_lost_its_reply(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(waits, trial())
    trigger = waits.fleet.root / "lost-reply"
    trigger.touch()
    failed = answer(waits, capsys, b"worked")
    assert failed["status"] == "error"
    waits.poll(at=NOW + 1)
    assert keys(waits.shown(capsys)) == ["P-1"]
    trigger.unlink()
    assert answer(waits, capsys, b"worked")["id"] == failed["id"]
    assert keys(waits.shown(capsys)) == []


def test_poll_between_writer_success_and_recording_cannot_restore_the_item(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(waits, trial())
    record = waiting_answer.record

    def overlap(state: Path, entry: waiting_answers.Answer) -> waiting_answers.Answer:
        waits.poll(at=NOW + 1)
        return record(state, entry)

    waits.patch.setattr(waiting_answer, "record", overlap)
    assert answer(waits, capsys)["status"] == "answered"
    assert keys(waits.shown(capsys)) == []
    assert answer(waits, capsys)["reason"] == "unknown-key"
    assert len(calls(waits)) == 1


def test_a_poll_started_before_the_answer_cannot_restore_the_item(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(waits, trial())
    read = waiting.read_tasks

    def overlap(config_dir: Path, env: dict[str, str], at: int) -> waiting.TaskRead:
        captured = read(config_dir, env, at)
        waits.clock += 1
        assert answer(waits, capsys)["status"] == "answered"
        return captured

    waits.patch.setattr(waiting, "read_tasks", overlap)
    waits.poll(at=NOW + 1)
    assert keys(waits.shown(capsys)) == []


@pytest.mark.parametrize("stored", [False, True])
def test_error_message_recovered_once(
    waits: Waits, capsys: pytest.CaptureFixture[str], stored: bool
) -> None:
    messages: list[str] = []
    attempts = 0

    def board(self: Services, *argv: str) -> dict[str, object]:
        nonlocal attempts
        if argv[0] == "who":
            return {"you": "sender"}
        if argv[0] == "search":
            assert argv[2:] == ("--in", "@lead", "--from", "sender", "--include-archived")
            return {"matches": [{"preview": body} for body in messages if argv[1] in body]}
        action, recipient, body = argv
        assert action == "dm" and recipient == "lead"
        attempts += 1
        if attempts == 1:
            if stored:
                messages.append(body)
            raise ServiceError("no response")
        messages.append(body)
        return {"message": {"id": "cb_123456789abc"}}

    waits.patch.setattr(Services, "board", board)
    configure(waits, trial())
    result = answer(waits, capsys, b"private detail", outcome="error")
    assert result["notification"] == "pending"
    assert calls(waits)[0]["asked_by"] == "lead"
    assert keys(waits.shown(capsys)) == []
    waits.poll(at=NOW + 1)
    waits.poll(at=NOW + 2)
    assert len(messages) == 1 and attempts == (1 if stored else 2)
    assert "P-1" in messages[0] and "error" in messages[0] and "private detail" not in messages[0]
    assert len(calls(waits)) == 1


def test_retry_defers_until_the_original_sender_can_check_its_conversation(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    sender = "first"
    messages: list[str] = []

    def board(self: Services, *argv: str) -> dict[str, object]:
        if argv[0] == "who":
            return {"you": sender}
        if argv[0] == "search":
            assert sender == "first"
            return {"matches": [{"preview": body} for body in messages if argv[1] in body]}
        messages.append(argv[2])
        raise ServiceError("reply lost")

    waits.patch.setattr(Services, "board", board)
    configure(waits, trial())
    assert answer(waits, capsys, outcome="error")["notification"] == "pending"
    sender = "second"
    waits.poll(at=NOW + 1)
    sender = "first"
    waits.poll(at=NOW + 2)
    assert len(messages) == 1
    assert not any(a.notify for a in waiting_answers.load(waits.fleet.state).values())


def test_work_reads_the_answers_before_poll_can_prune_them(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(waits, trial())
    assert answer(waits, capsys)["status"] == "answered"
    load = waiting_answers.load

    def overlap(state: Path) -> waiting_answers.Answers:
        waits.patch.setattr(waiting_answers, "load", load)
        waits.poll(at=NOW + 1)
        return load(state)

    waits.patch.setattr(waiting_answers, "load", overlap)
    assert keys(waits.shown(capsys, at=NOW + 1)) == []
    assert not load(waits.fleet.state)


def test_fallback_and_unlisted_recipient(waits: Waits, capsys: pytest.CaptureFixture[str]) -> None:
    sent: list[str] = []

    def board(self: Services, *argv: str) -> dict[str, object]:
        if argv[0] == "who":
            return {"you": "sender"}
        sent.append(argv[1])
        return {"message": {"id": "cb_123456789abc"}}

    waits.patch.setattr(Services, "board", board)
    configure(waits, trial(""), task(2, tags=("for-keeper", "try"), asker="other"))
    assert answer(waits, capsys, outcome="error")["notification"] == "sent"
    assert answer(waits, capsys, key="P-2", outcome="error")["notification"] == "recipient-removed"
    assert [a["asked_by"] for a in calls(waits)] == ["birch", "other"]
    waits.poll(at=NOW + 1)
    assert sent == ["birch"]
    assert keys(waits.shown(capsys)) == []
