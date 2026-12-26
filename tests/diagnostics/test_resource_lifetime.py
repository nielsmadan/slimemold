import ctypes
import errno
import os
import signal
import sys
from dataclasses import replace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from slimemold.diagnostics import resource_lifetime as lifetime
from slimemold.runtime import resource_sample


def reading(target: lifetime.Lifetime) -> resource_sample.ProcessReading:
    return resource_sample.ProcessReading(
        target.pid, 1, target.started_us, 0, 0, "test", target.uid
    )


def kernel_identity(target: lifetime.Lifetime) -> lifetime._KernelIdentity:
    return lifetime._KernelIdentity(
        lifetime._AuditToken(), target.pid, target.uid, target.uid, target.version
    )


@pytest.fixture
def target(monkeypatch: pytest.MonkeyPatch) -> lifetime.Lifetime:
    recorded = lifetime.Lifetime("boot", os.getpid() + 1, 200_123_456, os.getuid(), 30)

    def forbidden_signal(token: lifetime._AuditToken, signum: int) -> int:
        pytest.fail("the adapter attempted a signal without the expected identity")

    monkeypatch.setattr(resource_sample, "boot_identity", lambda: recorded.boot)
    monkeypatch.setattr(resource_sample, "read_process", lambda _pid: reading(recorded))
    monkeypatch.setattr(lifetime, "_token_for_pid", lambda _pid: kernel_identity(recorded))
    monkeypatch.setattr(lifetime, "_send", forbidden_signal)
    return recorded


def test_observe_records_the_kernel_version(target: lifetime.Lifetime) -> None:
    assert (
        lifetime.observe(target.pid, boot=target.boot, started_us=target.started_us, uid=target.uid)
        == target
    )
    assert lifetime.check(target) == "live"


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGKILL])
def test_signal_passes_the_fresh_token_after_rechecking_the_sampled_start(
    target: lifetime.Lifetime, monkeypatch: pytest.MonkeyPatch, signum: int
) -> None:
    calls = Mock()
    current = kernel_identity(target)
    calls.boot.return_value = target.boot
    calls.process.return_value = reading(target)
    calls.token.return_value = current
    calls.send.return_value = 0
    monkeypatch.setattr(resource_sample, "boot_identity", calls.boot)
    monkeypatch.setattr(resource_sample, "read_process", calls.process)
    monkeypatch.setattr(lifetime, "_token_for_pid", calls.token)
    monkeypatch.setattr(lifetime, "_send", calls.send)

    assert lifetime.signal_lifetime(target, signum) == "sent"
    assert [entry[0] for entry in calls.mock_calls] == [
        "boot",
        "process",
        "token",
        "process",
        "send",
    ]
    calls.send.assert_called_once_with(current.token, signum)


def test_pid_reuse_during_token_acquisition_proves_the_old_start_is_gone(
    target: lifetime.Lifetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    replacement = replace(reading(target), started_us=target.started_us + 1)
    source = Mock(side_effect=[reading(target), replacement])
    monkeypatch.setattr(resource_sample, "read_process", source)

    assert lifetime.signal_lifetime(target, signal.SIGTERM) == "gone"
    assert source.call_count == 2


@pytest.mark.parametrize("field", ["version", "pid", "euid", "ruid"])
def test_a_mismatching_token_cannot_authorize_a_stop_or_prove_exit(
    target: lifetime.Lifetime, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    observed = kernel_identity(target)
    changed = replace(observed, **{field: getattr(observed, field) + 1})
    monkeypatch.setattr(lifetime, "_token_for_pid", lambda _pid: changed)

    assert lifetime.check(target) == "unavailable"
    assert lifetime.signal_lifetime(target, signal.SIGKILL) == "unavailable"


@pytest.mark.parametrize("failure, status", [(errno.ESRCH, "gone"), (errno.EPERM, "unavailable")])
def test_only_native_absence_establishes_an_unreadable_process_is_gone(
    target: lifetime.Lifetime, monkeypatch: pytest.MonkeyPatch, failure: int, status: str
) -> None:
    monkeypatch.setattr(resource_sample, "read_process", Mock(side_effect=OSError(failure, "read")))

    assert lifetime.check(target) == status
    assert lifetime.signal_lifetime(target, signal.SIGTERM) == status


def test_os_errors_and_invalid_inputs_withhold_signaling(
    target: lifetime.Lifetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert lifetime.signal_lifetime(replace(target, boot="earlier-boot"), signal.SIGTERM) == (
        "unavailable"
    )
    assert lifetime.signal_lifetime(replace(target, uid=target.uid + 1), signal.SIGTERM) == (
        "unavailable"
    )
    assert lifetime.signal_lifetime(replace(target, version=0), signal.SIGTERM) == "unavailable"
    assert (
        lifetime.signal_lifetime(replace(target, version=cast(int, None)), signal.SIGTERM)
        == "unavailable"
    )
    assert (
        lifetime.signal_lifetime(replace(target, pid=-target.pid), signal.SIGTERM) == "unavailable"
    )
    assert (
        lifetime.signal_lifetime(replace(target, pid=os.getpid()), signal.SIGTERM) == "unavailable"
    )
    assert lifetime.signal_lifetime(target, signal.SIGINT) == "unavailable"

    monkeypatch.setattr(resource_sample, "boot_identity", Mock(side_effect=OSError()))
    assert lifetime.check(target) == "unavailable"


@pytest.mark.parametrize("error, status", [(errno.ESRCH, "unavailable"), (errno.EPERM, "failed")])
def test_signal_errors_do_not_establish_that_a_still_present_process_exited(
    target: lifetime.Lifetime, monkeypatch: pytest.MonkeyPatch, error: int, status: str
) -> None:
    monkeypatch.setattr(lifetime, "_send", lambda _token, _signum: error)

    assert lifetime.signal_lifetime(target, signal.SIGTERM) == status


def test_target_disappearance_at_the_signal_boundary_is_reobserved(
    target: lifetime.Lifetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Mock(side_effect=[reading(target), reading(target), OSError(errno.ESRCH, "read")])
    monkeypatch.setattr(resource_sample, "read_process", source)
    monkeypatch.setattr(lifetime, "_send", lambda _token, _signum: errno.ESRCH)

    assert lifetime.signal_lifetime(target, signal.SIGTERM) == "gone"
    assert source.call_count == 3


def test_libproc_receives_the_audit_token_address_and_returns_its_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = Mock()
    token = lifetime._AuditToken()

    def send(token_ptr: Any, signum: int) -> int:
        supplied = ctypes.cast(token_ptr, ctypes.POINTER(lifetime._AuditToken))
        assert ctypes.addressof(supplied.contents) == ctypes.addressof(token)
        assert signum == signal.SIGTERM
        return errno.EPERM

    api.proc_signal_with_audittoken.side_effect = send
    monkeypatch.setattr(lifetime, "_system", lambda: (api, 42))

    assert lifetime._send(token, signal.SIGTERM) == errno.EPERM


@pytest.mark.parametrize(("result", "reported_words"), [(5, 8), (0, 7)])
def test_an_unusable_mach_token_releases_the_task_port(
    monkeypatch: pytest.MonkeyPatch, result: int, reported_words: int
) -> None:
    api = Mock()

    def task_name(_self_port: int, _pid: int, port_out: Any) -> int:
        ctypes.cast(port_out, ctypes.POINTER(ctypes.c_uint32))[0] = 77
        return 0

    def task_info(_port: Any, _flavor: int, _token_out: Any, words_out: Any) -> int:
        ctypes.cast(words_out, ctypes.POINTER(ctypes.c_uint32))[0] = reported_words
        return result

    api.task_name_for_pid.side_effect = task_name
    api.task_info.side_effect = task_info
    monkeypatch.setattr(lifetime, "_system", lambda: (api, 42))

    assert lifetime._read_audit_token(177) is None
    self_port, task_port = api.mach_port_deallocate.call_args.args
    assert (self_port, task_port.value) == (42, 77)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires a macOS task audit token")
def test_macos_can_observe_the_callers_task_without_sending_a_signal() -> None:
    process = resource_sample.read_process(os.getpid())
    observed = lifetime.observe(
        process.pid,
        boot=resource_sample.boot_identity(),
        started_us=process.started_us,
        uid=process.uid,
    )

    assert observed is not None
    assert observed.version > 0
    assert lifetime.check(observed) == "live"
