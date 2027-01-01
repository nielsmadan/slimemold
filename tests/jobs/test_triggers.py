import json
import os
import sys
import time
from pathlib import Path

import pytest

from slimemold.jobs.triggers import (
    TriggerError,
    TriggerTimeoutError,
    filter_new_items,
    run_trigger,
)


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_run_trigger_returns_valid_items_and_filters_handed_over() -> None:
    cmd = _py(
        "import json; print(json.dumps(["
        "{'id': 'a', 'title': 'first'}, {'id': 'b', 'n': 2}, {'id': 'c'}"
        "]))"
    )
    items = run_trigger(cmd, env={"PATH": os.environ.get("PATH", "")})
    assert items == [{"id": "a", "title": "first"}, {"id": "b", "n": 2}, {"id": "c"}]
    assert filter_new_items(items, {"b"}) == [{"id": "a", "title": "first"}, {"id": "c"}]


def test_run_trigger_passes_minimal_env_only(tmp_path: Path) -> None:
    cmd = _py("import json, os; print(json.dumps([{'id': 'env', 'keys': sorted(os.environ)}]))")
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "LANG": "en_US.UTF-8",
        "SECRET_TOKEN": "top-secret",
        "GITHUB_TOKEN": "gh-secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
    }
    (item,) = run_trigger(cmd, env=env)
    keys = item["keys"]
    assert isinstance(keys, list)
    assert (
        {"PATH", "HOME", "LANG"} <= set(keys) <= {"PATH", "HOME", "LANG", "__CF_USER_TEXT_ENCODING"}
    )


def test_run_trigger_rejects_bad_commands() -> None:
    for bad in ([], [" "], ["echo", "a\0b"], "/bin/echo"):
        with pytest.raises(TriggerError):
            run_trigger(bad, env={})
    with pytest.raises(TriggerError, match="unavailable"):
        run_trigger(["/nonexistent/slimemold-trigger-binary"], env={})
    with pytest.raises(TriggerError, match="timeout") as exc_info:
        run_trigger(_py("pass"), env={}, timeout_seconds=0)
    assert not isinstance(exc_info.value, TriggerTimeoutError)
    with pytest.raises(TriggerError, match="output limit"):
        run_trigger(_py("pass"), env={}, max_output_bytes=0)


def test_run_trigger_times_out_waiting_after_pipes_close() -> None:
    cmd = _py("import os, time; os.close(1); os.close(2); time.sleep(5)")
    with pytest.raises(TriggerTimeoutError, match="timeout"):
        run_trigger(cmd, env={}, timeout_seconds=0.4)


def test_run_trigger_fails_on_nonzero_exit_with_stderr_detail() -> None:
    cmd = _py("import sys; sys.stderr.write('boom\\n'); sys.exit(3)")
    with pytest.raises(TriggerError) as exc_info:
        run_trigger(cmd, env={})
    assert str(exc_info.value) == "trigger exited with status 3: boom"


def test_run_trigger_reports_traceback_tail_beyond_512_bytes() -> None:
    cmd = _py(
        "def depth(n):\n"
        "    if n == 0:\n"
        "        raise RuntimeError('missing config key')\n"
        "    depth(n - 1)\n"
        "depth(20)\n"
    )
    with pytest.raises(TriggerError) as exc_info:
        run_trigger(cmd, env={})
    message = str(exc_info.value)
    prefix = "trigger exited with status 1: "
    assert message.startswith(prefix)
    detail = message[len(prefix) :]
    assert detail.startswith("…")
    assert detail.endswith("RuntimeError: missing config key")
    assert len(detail) <= 200
    assert detail.isprintable()


def test_run_trigger_reports_beginning_of_oversized_last_line() -> None:
    long_msg = "x" * 2000
    single_line = _py(
        f"import sys; sys.stderr.write('ValueError: bad token {long_msg}\\n'); sys.exit(2)"
    )
    with pytest.raises(TriggerError) as exc_info:
        run_trigger(single_line, env={})
    detail = str(exc_info.value).removeprefix("trigger exited with status 2: ")
    assert detail.startswith("ValueError: bad token ")
    assert detail.endswith("…")
    assert len(detail) == 200
    assert detail.isprintable()

    multi_line = _py(
        "import sys; "
        "sys.stderr.write('Traceback (most recent call last):\\n' + '  frame\\n' * 10); "
        f"sys.stderr.write('KeyError: missing_key {long_msg}\\n'); sys.exit(2)"
    )
    with pytest.raises(TriggerError) as exc_info:
        run_trigger(multi_line, env={})
    detail = str(exc_info.value).removeprefix("trigger exited with status 2: ")
    assert detail.startswith("…KeyError: missing_key ")
    assert detail.endswith("…")
    assert len(detail) == 200
    assert detail.isprintable()

    huge_line = _py("import sys; sys.stderr.write('Error: ' + 'z' * 10000 + '\\n'); sys.exit(2)")
    with pytest.raises(TriggerError) as exc_info:
        run_trigger(huge_line, env={})
    detail = str(exc_info.value).removeprefix("trigger exited with status 2: ")
    assert detail.startswith("…")
    assert len(detail) == 200
    assert detail.isprintable()


def test_run_trigger_keeps_control_chars_on_one_printable_line() -> None:
    cmd = _py(
        "import sys; sys.stderr.write('first\\x00\\x1b[31m\\nValueError: oops\\r\\n'); sys.exit(1)"
    )
    with pytest.raises(TriggerError) as exc_info:
        run_trigger(cmd, env={})
    detail = str(exc_info.value).removeprefix("trigger exited with status 1: ")
    assert detail.isprintable()
    assert "ValueError: oops" in detail


def test_run_trigger_times_out_and_kills_grandchild_holding_stdout(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    grandchild_code = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"
    )
    script = (
        "import pathlib, subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}], "
        "stdout=None, close_fds=False); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
        "time.sleep(30)"
    )
    started = time.monotonic()
    with pytest.raises(TriggerTimeoutError, match="timeout"):
        run_trigger(_py(script), env={}, timeout_seconds=1.5)
    assert time.monotonic() - started < 8.0
    wait_deadline = time.monotonic() + 5.0
    while (
        not (pid_file.exists() and pid_file.read_text(encoding="utf-8").strip())
        and time.monotonic() < wait_deadline
    ):
        time.sleep(0.02)
    assert pid_file.exists()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"grandchild {grandchild_pid} still alive after trigger timeout")


def test_run_trigger_normal_exit_kills_background_grandchild(tmp_path: Path) -> None:
    pid_file = tmp_path / "bg.pid"
    grandchild_code = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"
    )
    script = (
        "import json, pathlib, subprocess, sys; "
        f"p = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
        "print(json.dumps([{'id': 'done'}]))"
    )
    assert run_trigger(_py(script), env={}, timeout_seconds=5.0) == [{"id": "done"}]
    grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"grandchild {grandchild_pid} survived normal trigger exit")


def test_run_trigger_rejects_oversized_output() -> None:
    cmd = _py("import sys; sys.stdout.write('[' + '\"' + 'x' * 400 + '\"]'); sys.stdout.flush()")
    with pytest.raises(TriggerError, match="too large"):
        run_trigger(cmd, env={}, max_output_bytes=128)


def test_run_trigger_drains_large_stderr_without_deadlock() -> None:
    cmd = _py(
        "import json, sys; sys.stderr.write('e' * 200000); sys.stderr.flush(); "
        "sys.stdout.write(json.dumps([{'id': 'ok'}]))"
    )
    assert run_trigger(cmd, env={}, timeout_seconds=5.0) == [{"id": "ok"}]


@pytest.mark.parametrize(
    "raw_expr",
    [
        "b'\\xff\\xfe'",
        "b'not json'",
        'b\'[{"id": "a", "x": NaN}]\'',
        'b\'[{"id": "a", "x": Infinity}]\'',
        'b\'[{"id": "a", "x": -Infinity}]\'',
        "b'{}'",
        "b'\"text\"'",
        "b'123'",
        "b'null'",
        "b'[1]'",
        "b'[{}]'",
        f"b{json.dumps([{'id': ''}]).encode()!r}",
        f"b{json.dumps([{'id': '   '}]).encode()!r}",
        f"b{json.dumps([{'id': 42}]).encode()!r}",
        f"b{json.dumps([{'id': True}]).encode()!r}",
        f"b{json.dumps([{'id': None}]).encode()!r}",
        f"b{json.dumps([{'id': 'a\\nb'}]).encode()!r}",
        f"b{json.dumps([{'id': 'a\\x00b'}]).encode()!r}",
        f"b{json.dumps([{'id': 'dup'}, {'id': 'dup'}]).encode()!r}",
    ],
)
def test_run_trigger_rejects_invalid_payloads(raw_expr: bytes | str) -> None:
    expr = raw_expr.decode() if isinstance(raw_expr, bytes) else raw_expr
    cmd = _py(f"import sys; sys.stdout.buffer.write({expr})")
    with pytest.raises(TriggerError):
        run_trigger(cmd, env={})
