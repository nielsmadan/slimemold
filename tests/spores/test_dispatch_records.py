import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from fixtures.non_temp import non_temp_dir
from slimemold.jobs import store as job_store
from slimemold.spores import (
    attempt_checkout_cleanup,
    attempt_drop,
    attempt_readiness,
    attempt_start,
    dispatch,
    dispatch_records,
    nono_sandbox,
    spore_checkout,
    spore_sandbox,
    spore_start,
)
from slimemold.spores.dispatch import Choice, Request, begin_attempt, record_request, transaction


def _sample_checkout(
    attempt: str, receipt: str, root: Path, repository: str = "file:///origin"
) -> dispatch_records.CheckoutRecord:
    return dispatch_records.CheckoutRecord(
        attempt=attempt,
        receipt=receipt,
        root=str(root),
        repository=repository,
        launcher_digest="d" * 64,
        root_identity=(10, 20),
        identity=(10, 30),
    )


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("project", "other"),
        ("task", "other"),
        ("lead", "other"),
        ("profile", "huge"),
        ("brief", "changed brief"),
        ("is_job", True),
    ],
)
def test_verify_request_refuses_each_changed_field(
    tmp_path: Path, field: str, changed: object
) -> None:
    request = Request("widgets", "task-a", "lead", "small", "original brief")
    receipt = record_request(tmp_path, request)
    actual: dict[str, object] = {
        "project": request.project,
        "task": request.task,
        "lead": request.lead,
        "profile": request.profile,
        "brief": request.brief,
        "is_job": False,
    }
    actual[field] = changed
    with pytest.raises(ValueError, match=rf"request {receipt}: {field} differs"):
        dispatch_records.verify_request(
            tmp_path,
            receipt,
            project=str(actual["project"]),
            task=str(actual["task"]),
            lead=str(actual["lead"]),
            profile=str(actual["profile"]),
            brief=str(actual["brief"]),
            is_job=bool(actual["is_job"]),
        )


def test_write_request_never_overwrites_an_existing_record(tmp_path: Path) -> None:
    receipt = "a" * 32
    original = dispatch_records.RequestRecord(
        receipt, "widgets", "task-a", "lead", "small", "brief", False
    )
    dispatch_records.write_request(tmp_path, original)
    dispatch_records.write_request(tmp_path, original)
    altered = dispatch_records.RequestRecord(
        receipt, "widgets", "task-a", "lead", "large", "brief", False
    )
    with pytest.raises(ValueError, match="already exists: profile differs"):
        dispatch_records.write_request(tmp_path, altered)


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("receipt", "b" * 32),
        ("root", "/elsewhere"),
        ("repository", "file:///other"),
        ("launcher_digest", "e" * 64),
        ("root_identity", (99, 20)),
        ("identity", (10, 99)),
    ],
)
def test_verify_checkout_refuses_each_changed_field(
    tmp_path: Path, field: str, changed: object
) -> None:
    attempt, receipt = "c" * 32, "a" * 32
    record = _sample_checkout(attempt, receipt, tmp_path)
    dispatch_records.write_checkout(tmp_path, record)
    values: dict[str, object] = {
        "receipt": record.receipt,
        "root": record.root,
        "repository": record.repository,
        "launcher_digest": record.launcher_digest,
        "root_identity": record.root_identity,
        "identity": record.identity,
    }
    values[field] = changed
    with pytest.raises(ValueError, match=rf"checkout {attempt}: {field} differs"):
        dispatch_records.verify_checkout(
            tmp_path,
            attempt,
            str(values["receipt"]),
            root=str(values["root"]),
            repository=str(values["repository"]),
            launcher_digest=str(values["launcher_digest"]),
            root_identity=values["root_identity"],  # type: ignore[arg-type]
            identity=values["identity"],  # type: ignore[arg-type]
        )


def test_backfill_migrates_existing_store_once_and_refuses_later_unrecorded_rows(
    tmp_path: Path,
) -> None:
    receipt_old, attempt_old = "1" * 32, "2" * 32
    receipt_new = "3" * 32
    db_path = tmp_path / dispatch.NAME
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(dispatch.SCHEMA)
        db.execute(dispatch.ATTEMPTS_SCHEMA)
        db.execute(spore_checkout.SCHEMA)
        db.execute("PRAGMA user_version = 1")
        db.execute(
            "INSERT INTO requests VALUES (?,?,?,?,?,?)",
            ("widgets", "old", "lead", "small", "old brief", receipt_old),
        )
        db.execute("INSERT INTO attempts VALUES (?,?)", (receipt_old, attempt_old))
        db.execute(
            "INSERT INTO attempt_checkouts VALUES (?,?,?,?,?,?,?,?,'ready')",
            (attempt_old, str(tmp_path), "file:///origin", "d" * 64, 1, 2, 3, 4),
        )
    assert not (tmp_path / "requests" / ".backfilled").exists()
    dispatch_records.ensure_backfilled(tmp_path)
    assert (tmp_path / "requests" / ".backfilled").is_file()
    assert (tmp_path / "requests" / f"{receipt_old}.json").is_file()
    assert (tmp_path / "attempts" / f"{attempt_old}.json").is_file()
    assert (tmp_path / "checkouts" / f"{attempt_old}.json").is_file()
    with transaction(tmp_path, initialize=False, read_only=True) as db:
        assert attempt_start.request_for(db, receipt_old).profile == "small"

    # A row added after backfill (e.g. after rollback to an older build) has no record.
    with transaction(tmp_path, initialize=False) as db:
        db.execute(
            "INSERT INTO requests VALUES (?,?,?,?,?,?)",
            ("widgets", "post-rollback", "lead", "small", "brief", receipt_new),
        )
    dispatch_records.ensure_backfilled(tmp_path)
    assert not (tmp_path / "requests" / f"{receipt_new}.json").exists()
    with pytest.raises(
        ValueError,
        match=(
            rf"dispatch request {receipt_new} has no immutable record; "
            r"if it has an attempt, handle it and ensure no worker is running, "
            r"then dispatch under a new task key \(for a job, start a new run\)"
        ),
    ):
        begin_attempt(tmp_path, receipt_new)


def test_changed_request_and_attempt_rows_are_refused(tmp_path: Path) -> None:
    request = Request("widgets", "task-b", "lead", "small", "safe brief")
    receipt = record_request(tmp_path, request)
    attempt = begin_attempt(tmp_path, receipt).id
    with transaction(tmp_path, initialize=False) as db:
        db.execute("UPDATE requests SET profile='admin' WHERE receipt=?", (receipt,))
    with pytest.raises(ValueError, match=r"profile differs"):
        begin_attempt(tmp_path, receipt)
    with pytest.raises(ValueError, match=r"profile differs"):
        record_request(tmp_path, Request("widgets", "task-b", "lead", "admin", "safe brief"))
    with transaction(tmp_path, initialize=False) as db:
        db.execute("UPDATE requests SET profile='small' WHERE receipt=?", (receipt,))
        db.execute("UPDATE requests SET brief='other' WHERE receipt=?", (receipt,))
    with (
        pytest.raises(ValueError, match=r"brief differs"),
        transaction(tmp_path, initialize=False, read_only=True) as db,
    ):
        attempt_start.request_for(db, receipt)
    other_receipt = record_request(tmp_path, Request("widgets", "task-c", "lead", "small", "other"))
    with transaction(tmp_path, initialize=False) as db:
        db.execute("UPDATE requests SET brief='safe brief' WHERE receipt=?", (receipt,))
        db.execute("UPDATE attempts SET receipt=? WHERE attempt_id=?", (other_receipt, attempt))
    with pytest.raises(ValueError, match=r"receipt differs"):
        dispatch_records.verify_attempt(tmp_path, attempt, other_receipt)


def test_preparing_checkout_with_changed_root_is_refused_before_removal(tmp_path: Path) -> None:
    receipt = record_request(tmp_path, Request("widgets", "prep", "lead", "small", "brief"))
    attempt = begin_attempt(tmp_path, receipt).id
    with non_temp_dir("dispatch-records-") as base:
        other_root = base / "other"
        other_dir = other_root / f"spore-{attempt}"
        other_dir.mkdir(parents=True, mode=0o700)
        real_root = base / "real"
        real_root.mkdir(mode=0o700)
        root_info = other_root.lstat()
        dir_info = other_dir.lstat()
        with transaction(tmp_path, initialize=False) as db:
            db.execute(spore_checkout.SCHEMA)
            db.execute(
                "INSERT INTO attempt_checkouts VALUES (?,?,?,?,?,?,?,?,'preparing')",
                (
                    attempt,
                    str(other_root.resolve()),
                    "file:///origin",
                    "d" * 64,
                    root_info.st_dev,
                    root_info.st_ino,
                    dir_info.st_dev,
                    dir_info.st_ino,
                ),
            )
        with pytest.raises(ValueError, match="spore checkout settings changed"):
            spore_checkout.prepare(
                tmp_path, attempt, real_root, "file:///origin", "d" * 64, {"TMPDIR": str(tmp_path)}
            )
        assert other_dir.is_dir()


def test_cleanup_refuses_changed_checkout_record_without_removing_folder(tmp_path: Path) -> None:
    receipt = record_request(tmp_path, Request("widgets", "clean", "lead", "small", "brief"))
    attempt = begin_attempt(tmp_path, receipt).id
    other_root = tmp_path / "other"
    other_dir = other_root / f"spore-{attempt}"
    other_dir.mkdir(parents=True, mode=0o700)
    root_info, dir_info = other_root.lstat(), other_dir.lstat()
    dispatch_records.write_checkout(
        tmp_path,
        dispatch_records.CheckoutRecord(
            attempt,
            receipt,
            str(tmp_path / "different"),
            "file:///origin",
            "d" * 64,
            (root_info.st_dev, root_info.st_ino),
            (dir_info.st_dev, dir_info.st_ino),
        ),
    )
    with transaction(tmp_path, initialize=False) as db:
        db.execute(spore_checkout.SCHEMA)
        db.execute(
            "INSERT INTO attempt_checkouts VALUES (?,?,?,?,?,?,?,?,'ready')",
            (
                attempt,
                str(other_root.resolve()),
                "file:///origin",
                "d" * 64,
                root_info.st_dev,
                root_info.st_ino,
                dir_info.st_dev,
                dir_info.st_ino,
            ),
        )
    with pytest.raises(ValueError, match=r"root differs"):
        spore_checkout.cleanup(tmp_path, attempt, {})
    assert other_dir.is_dir()


def test_cleanup_reports_mismatched_request_rows(tmp_path: Path) -> None:
    receipt = record_request(tmp_path, Request("widgets", "cand", "lead", "small", "brief"))
    attempt = begin_attempt(tmp_path, receipt).id
    with transaction(tmp_path, initialize=False) as db:
        db.execute(spore_checkout.SCHEMA)
        db.execute("CREATE TABLE attempt_finishes (attempt_id TEXT, receipt TEXT, report TEXT)")
        db.execute("CREATE TABLE attempt_shutdowns (finish_receipt TEXT)")
        db.execute("CREATE TABLE attempt_acceptances (attempt_id TEXT, lead TEXT, outcome TEXT)")
        db.execute("CREATE TABLE attempt_launches (attempt_id TEXT, harness TEXT)")
        db.execute(
            "INSERT INTO attempt_checkouts VALUES (?,?,?,?,?,?,?,?,'ready')",
            (attempt, str(tmp_path), "file:///origin", "d" * 64, 1, 2, 3, 4),
        )
        db.execute(
            "INSERT INTO attempt_finishes VALUES (?,?,?)",
            (attempt, "f" * 32, json.dumps({"outcome": "merged"})),
        )
        db.execute("INSERT INTO attempt_shutdowns VALUES (?)", ("f" * 32,))
        db.execute("INSERT INTO attempt_acceptances VALUES (?,?,?)", (attempt, "lead", "merged"))
        db.execute("INSERT INTO attempt_launches VALUES (?,?)", (attempt, "pi"))
        db.execute("UPDATE requests SET brief='other' WHERE receipt=?", (receipt,))
        assert attempt_checkout_cleanup._pending_candidates(db) == []
    events = attempt_checkout_cleanup.cleanup_closed_checkouts(tmp_path, {})
    assert len(events) == 1
    assert events[0]["status"] == "retained"
    assert events[0]["attempt"] == attempt
    assert f"request {receipt}: brief differs" in str(events[0]["reason"])
    assert attempt_checkout_cleanup.cleanup_closed_checkouts(tmp_path, {}) == []


def test_backfill_marks_job_requests_with_is_job_true(tmp_path: Path) -> None:
    receipt, attempt = "4" * 32, "5" * 32
    with closing(sqlite3.connect(tmp_path / dispatch.NAME)) as db, db:
        db.execute(dispatch.SCHEMA)
        db.execute(dispatch.ATTEMPTS_SCHEMA)
        db.execute(job_store.JOB_RUNS_SCHEMA)
        db.execute(job_store.JOB_RUN_ATTEMPTS_SCHEMA)
        db.execute("PRAGMA user_version = 1")
        db.execute(
            "INSERT INTO requests VALUES (?,?,?,?,?,?)",
            ("widgets", "job-task", "lead", "small", "job brief", receipt),
        )
        db.execute("INSERT INTO attempts VALUES (?,?)", (receipt, attempt))
        db.execute(
            "INSERT INTO job_runs (run_id, job, source, state, limit_minutes, created_at) "
            "VALUES ('run-1', 'nightly', 'manual', 'starting', 10, 1)"
        )
        db.execute(
            "INSERT INTO job_runs (run_id, job, source, state, limit_minutes, created_at) "
            "VALUES ('run-2', 'nightly', 'manual', 'succeeded', 10, 2)"
        )
        db.execute(
            "INSERT INTO job_run_attempts "
            "(attempt_id, run_id, receipt, job, try_number, last_result_path, input_path) "
            "VALUES (?, 'run-1', ?, 'nightly', 1, '/results/last.md', '/inputs/input.json')",
            (attempt, receipt),
        )
    dispatch_records.ensure_backfilled(tmp_path)
    loaded = dispatch_records.read_request(tmp_path, receipt)
    assert loaded.is_job is True
    assert loaded.job_fields == dispatch_records.JobFields(
        "nightly", "run-1", "/results/last.md", "/inputs/input.json"
    )
    assert spore_start._verify_launcher_attempt(tmp_path, attempt) is True
    for column, value, field in (
        ("job", "other-job", "job"),
        ("run_id", "run-2", "run_id"),
        ("last_result_path", "/results/other.md", "last_result_path"),
        ("input_path", "/inputs/other.json", "input_path"),
    ):
        with transaction(tmp_path, initialize=False) as db:
            db.execute(
                f"UPDATE job_run_attempts SET {column}=? WHERE attempt_id=?",  # noqa: S608
                (value, attempt),
            )
        with pytest.raises(ValueError, match=rf"{field} differs"):
            spore_start._verify_launcher_attempt(tmp_path, attempt)
        with transaction(tmp_path, initialize=False) as db:
            original = {
                "job": "nightly",
                "run_id": "run-1",
                "last_result_path": "/results/last.md",
                "input_path": "/inputs/input.json",
            }[column]
            db.execute(
                f"UPDATE job_run_attempts SET {column}=? WHERE attempt_id=?",  # noqa: S608
                (original, attempt),
            )
    with transaction(tmp_path, initialize=False) as db:
        db.execute("DELETE FROM job_run_attempts WHERE attempt_id=?", (attempt,))
    with pytest.raises(ValueError, match=r"is_job differs"):
        spore_start._verify_launcher_attempt(tmp_path, attempt)


def test_prepare_worker_assigned_and_register_wrapper_refuse_changed_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    clock = state / "slimemold" / "clock"
    clock.mkdir(parents=True, mode=0o700)
    launcher_path = tmp_path / "launcher.toml"
    root = tmp_path / "checkouts"
    root.mkdir(mode=0o700)
    pi_home = tmp_path / "pi"
    pi_home.mkdir(mode=0o700)
    launcher_path.write_text(
        f"""
[injector]
command = ["/bin/echo"]
[pi]
home = {json.dumps(str(pi_home))}
[spore_sandbox]
root = {json.dumps(str(root))}
[spore_sandbox.profiles]
small = ["/bin/echo", "{{workdir}}"]
[spore_sandbox.repositories]
widgets = "file:///origin"
"""
    )
    resolved_path, file = spore_sandbox.config_file(launcher_path, tmp_path)
    assert file is not None
    request = Request("widgets", "task-s", "lead", "small", "safe brief")
    receipt = record_request(clock, request)
    attempt = begin_attempt(clock, receipt).id
    checkout_dir = root / f"spore-{attempt}"
    checkout_dir.mkdir(mode=0o700)
    root_info, dir_info = root.lstat(), checkout_dir.lstat()
    dispatch_records.write_checkout(
        clock,
        dispatch_records.CheckoutRecord(
            attempt,
            receipt,
            str(root.resolve()),
            "file:///origin",
            file.digest,
            (root_info.st_dev, root_info.st_ino),
            (dir_info.st_dev, dir_info.st_ino),
        ),
    )
    with transaction(clock, initialize=False) as db:
        db.execute(spore_checkout.SCHEMA)
        db.execute(
            "INSERT INTO attempt_checkouts VALUES (?,?,?,?,?,?,?,?,'ready')",
            (
                attempt,
                str(root.resolve()),
                "file:///origin",
                file.digest,
                root_info.st_dev,
                root_info.st_ino,
                dir_info.st_dev,
                dir_info.st_ino,
            ),
        )
    role = clock / "spores" / "rev" / f"spore-{attempt}.md"
    role.parent.mkdir(parents=True, mode=0o700)
    role.write_text("role\n")
    monkeypatch.chdir(checkout_dir.resolve())
    assert spore_sandbox._assigned(file, state, ("pi", "-p", str(role)), attempt) == (
        "small",
        checkout_dir.resolve(),
    )

    with transaction(clock, initialize=False) as db:
        db.execute("UPDATE requests SET profile='admin' WHERE receipt=?", (receipt,))
    with pytest.raises(ValueError, match=r"profile differs"):
        spore_sandbox.prepare_worker(
            clock,
            resolved_path,
            file,
            request,
            attempt,
            {"HOME": str(tmp_path)},
            None,
            harness="pi",
        )
    with pytest.raises(ValueError, match=r"profile differs"):
        spore_sandbox._assigned(file, state, ("pi", "-p", str(role)), attempt)

    with transaction(clock, initialize=False) as db:
        db.execute("UPDATE requests SET profile='small' WHERE receipt=?", (receipt,))
        db.execute(
            "UPDATE attempt_checkouts SET repository='file:///other' WHERE attempt_id=?", (attempt,)
        )
    with pytest.raises(ValueError, match=r"repository differs"):
        spore_sandbox._assigned(file, state, ("pi", "-p", str(role)), attempt)
    with pytest.raises(ValueError, match=r"repository differs"):
        spore_sandbox.register_wrapper(clock, attempt, "pi")


def test_cleanup_verifies_preparing_checkout_when_record_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt = record_request(tmp_path, Request("widgets", "prep-clean", "lead", "small", "brief"))
    attempt = begin_attempt(tmp_path, receipt).id
    root = tmp_path / "root"
    checkout_dir = root / f"spore-{attempt}"
    checkout_dir.mkdir(parents=True, mode=0o700)
    root_info, dir_info = root.lstat(), checkout_dir.lstat()
    dispatch_records.write_checkout(
        tmp_path,
        dispatch_records.CheckoutRecord(
            attempt,
            receipt,
            str(tmp_path / "different"),
            "file:///origin",
            "d" * 64,
            (root_info.st_dev, root_info.st_ino),
            (dir_info.st_dev, dir_info.st_ino),
        ),
    )
    with transaction(tmp_path, initialize=False) as db:
        db.execute(spore_checkout.SCHEMA)
        db.execute(
            "INSERT INTO attempt_checkouts VALUES (?,?,?,?,?,?,?,?,'preparing')",
            (
                attempt,
                str(root.resolve()),
                "file:///origin",
                "d" * 64,
                root_info.st_dev,
                root_info.st_ino,
                dir_info.st_dev,
                dir_info.st_ino,
            ),
        )
    called = False

    def fail_if_called(*_args: object, **_kwargs: object) -> None:
        nonlocal called
        called = True
        raise AssertionError("check_work should not run")

    monkeypatch.setattr(spore_checkout, "check_work", fail_if_called)
    with pytest.raises(ValueError, match=r"root differs"):
        spore_checkout.cleanup(tmp_path, attempt, {})
    assert not called
    assert checkout_dir.is_dir()


def test_backfill_skips_empty_existing_file_and_odd_row(tmp_path: Path) -> None:
    empty_receipt, good_receipt, bad_receipt = "1" * 32, "2" * 32, "not-hex"
    with closing(sqlite3.connect(tmp_path / dispatch.NAME)) as db, db:
        db.execute(dispatch.SCHEMA)
        db.execute(dispatch.ATTEMPTS_SCHEMA)
        db.execute("PRAGMA user_version = 1")
        db.executemany(
            "INSERT INTO requests VALUES (?,?,?,?,?,?)",
            [
                ("widgets", "empty", "lead", "small", "brief", empty_receipt),
                ("widgets", "good", "lead", "small", "brief", good_receipt),
                ("widgets", "bad", "lead", "small", "brief", bad_receipt),
            ],
        )
    requests_dir = tmp_path / "requests"
    requests_dir.mkdir(mode=0o700)
    empty_file = requests_dir / f"{empty_receipt}.json"
    empty_file.write_bytes(b"")
    empty_file.chmod(0o600)
    dispatch_records.ensure_backfilled(tmp_path)
    assert (requests_dir / ".backfilled").is_file()
    assert dispatch_records.read_request(tmp_path, good_receipt).task == "good"
    assert not (requests_dir / f"{bad_receipt}.json").exists()
    with pytest.raises(
        ValueError, match=rf"dispatch record requests/{empty_receipt}\.json is invalid"
    ):
        begin_attempt(tmp_path, empty_receipt)
    assert begin_attempt(tmp_path, good_receipt).created is True


def test_concurrent_backfill_completes_across_processes(tmp_path: Path) -> None:
    receipts = [f"{idx:032x}" for idx in range(1, 25)]
    with closing(sqlite3.connect(tmp_path / dispatch.NAME)) as db, db:
        db.execute(dispatch.SCHEMA)
        db.execute(dispatch.ATTEMPTS_SCHEMA)
        db.execute("PRAGMA user_version = 1")
        db.executemany(
            "INSERT INTO requests VALUES (?,?,?,?,?,?)",
            [
                ("widgets", f"task-{idx}", "lead", "small", "brief", r)
                for idx, r in enumerate(receipts)
            ],
        )
    script = (
        "from pathlib import Path; import sys; "
        "from slimemold.spores.dispatch_records import ensure_backfilled, read_request; "
        "d = Path(sys.argv[1]); ensure_backfilled(d); "
        "[read_request(d, r) for r in sys.argv[2:]]"
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(tmp_path), *receipts],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    results: list[tuple[int, str]] = []
    try:
        for proc in procs:
            _out, err = proc.communicate(timeout=30)
            results.append((proc.returncode, err))
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    for code, err in results:
        assert code == 0, err
    assert (tmp_path / "requests" / ".backfilled").is_file()
    for receipt in receipts:
        path = tmp_path / "requests" / f"{receipt}.json"
        assert path.lstat().st_nlink == 1
        assert dispatch_records.read_request(tmp_path, receipt).receipt == receipt


@pytest.mark.parametrize("stop_at", ["before_stat", "before_rename", "before_fsync"])
def test_interrupted_write_leaves_record_readable_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_at: str
) -> None:
    receipt = "9" * 32
    record = dispatch_records.RequestRecord(
        receipt, "widgets", "retry-write", "lead", "small", "brief", False
    )
    real_stat = os.stat
    real_rename = os.rename
    real_fsync = os.fsync
    fsync_calls = 0

    def interrupted_stat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if stop_at == "before_stat" and path == f"{receipt}.json":
            raise RuntimeError("stopped before stat")
        return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

    def interrupted_rename(src: object, dst: object, *args: object, **kwargs: object) -> None:
        if stop_at == "before_rename" and dst == f"{receipt}.json":
            raise RuntimeError("stopped before rename")
        real_rename(src, dst, *args, **kwargs)  # type: ignore[arg-type]

    def interrupted_fsync(fd: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1
        if stop_at == "before_fsync" and fsync_calls == 2:
            raise RuntimeError("stopped before dir fsync")
        real_fsync(fd)

    monkeypatch.setattr(os, "stat", interrupted_stat)
    monkeypatch.setattr(os, "rename", interrupted_rename)
    monkeypatch.setattr(os, "fsync", interrupted_fsync)
    with pytest.raises(RuntimeError, match="stopped"):
        dispatch_records.write_request(tmp_path, record)
    monkeypatch.undo()
    dispatch_records.write_request(tmp_path, record)
    path = tmp_path / "requests" / f"{receipt}.json"
    assert path.lstat().st_nlink == 1
    assert dispatch_records.read_request(tmp_path, receipt) == record


def test_prepare_promotes_preparing_checkout_with_matching_record_in_place(
    tmp_path: Path,
) -> None:
    git_env = {
        "PATH": os.defpath,
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    with non_temp_dir("dispatch-promote-") as base:
        origin = base / "origin"
        origin.mkdir(mode=0o700)
        for args in (
            ("init", "-q", "-b", "trunk"),
            ("commit", "-q", "--allow-empty", "-m", "initial"),
        ):
            subprocess.run(
                ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
                cwd=origin,
                env=git_env,
                stdin=subprocess.DEVNULL,
                check=True,
                timeout=10,
            )
        root = base / "checkouts"
        root.mkdir(mode=0o700)
        receipt = record_request(tmp_path, Request("widgets", "promote", "lead", "small", "brief"))
        attempt = begin_attempt(tmp_path, receipt).id
        first = spore_checkout.prepare(
            tmp_path, attempt, root, origin.as_uri(), "d" * 64, {"TMPDIR": str(tmp_path)}
        )
        assert first.state == "ready"
        with transaction(tmp_path, initialize=False) as db:
            db.execute(
                "UPDATE attempt_checkouts SET state='preparing' WHERE attempt_id=?", (attempt,)
            )
        retried = spore_checkout.prepare(
            tmp_path, attempt, root, origin.as_uri(), "d" * 64, {"TMPDIR": str(tmp_path)}
        )
        assert retried == first
        with transaction(tmp_path, initialize=False, read_only=True) as db:
            assert spore_checkout.recorded(db, attempt) == first


def test_prepare_refuses_and_keeps_preparing_checkout_with_record_and_broken_clone(
    tmp_path: Path,
) -> None:
    with non_temp_dir("dispatch-broken-") as base:
        root = base / "checkouts"
        root.mkdir(mode=0o700)
        receipt = record_request(tmp_path, Request("widgets", "broken", "lead", "small", "brief"))
        attempt = begin_attempt(tmp_path, receipt).id
        checkout_dir = root / f"spore-{attempt}"
        checkout_dir.mkdir(mode=0o700)
        root_info, dir_info = root.lstat(), checkout_dir.lstat()
        dispatch_records.write_checkout(
            tmp_path,
            dispatch_records.CheckoutRecord(
                attempt,
                receipt,
                str(root.resolve()),
                "file:///origin",
                "d" * 64,
                (root_info.st_dev, root_info.st_ino),
                (dir_info.st_dev, dir_info.st_ino),
            ),
        )
        with transaction(tmp_path, initialize=False) as db:
            db.execute(spore_checkout.SCHEMA)
            db.execute(
                "INSERT INTO attempt_checkouts VALUES (?,?,?,?,?,?,?,?,'preparing')",
                (
                    attempt,
                    str(root.resolve()),
                    "file:///origin",
                    "d" * 64,
                    root_info.st_dev,
                    root_info.st_ino,
                    dir_info.st_dev,
                    dir_info.st_ino,
                ),
            )
        with pytest.raises((OSError, ValueError)):
            spore_checkout.prepare(
                tmp_path, attempt, root, "file:///origin", "d" * 64, {"TMPDIR": str(tmp_path)}
            )
        assert checkout_dir.is_dir()
        with transaction(tmp_path, initialize=False, read_only=True) as db:
            saved = spore_checkout.recorded(db, attempt)
            assert saved is not None and saved.state == "preparing"


def test_cleanup_refuses_when_request_record_is_missing(tmp_path: Path) -> None:
    receipt = record_request(tmp_path, Request("widgets", "missing-req", "lead", "small", "brief"))
    attempt = begin_attempt(tmp_path, receipt).id
    root = tmp_path / "root"
    checkout_dir = root / f"spore-{attempt}"
    checkout_dir.mkdir(parents=True, mode=0o700)
    root_info, dir_info = root.lstat(), checkout_dir.lstat()
    dispatch_records.write_checkout(
        tmp_path,
        dispatch_records.CheckoutRecord(
            attempt,
            receipt,
            str(root.resolve()),
            "file:///origin",
            "d" * 64,
            (root_info.st_dev, root_info.st_ino),
            (dir_info.st_dev, dir_info.st_ino),
        ),
    )
    with transaction(tmp_path, initialize=False) as db:
        db.execute(spore_checkout.SCHEMA)
        db.execute(
            "INSERT INTO attempt_checkouts VALUES (?,?,?,?,?,?,?,?,'ready')",
            (
                attempt,
                str(root.resolve()),
                "file:///origin",
                "d" * 64,
                root_info.st_dev,
                root_info.st_ino,
                dir_info.st_dev,
                dir_info.st_ino,
            ),
        )
    (tmp_path / "requests" / f"{receipt}.json").unlink()
    with pytest.raises(ValueError, match=rf"dispatch request {receipt} has no immutable record"):
        spore_checkout.cleanup(tmp_path, attempt, {}, accepted=True)
    assert checkout_dir.is_dir()


def test_prepare_state_handles_concurrent_lock_and_folder_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = tmp_path / "slimemold" / "clock"
    real_lexists = os.path.lexists

    def stale_lexists(path: str | os.PathLike[str]) -> bool:
        text = os.fspath(path)
        if text == str(clock) or text.endswith(("launch.lock", "claims.lock")):
            return False
        return real_lexists(path)

    nono_sandbox.prepare_state(clock, "codex")
    monkeypatch.setattr(os.path, "lexists", stale_lexists)
    nono_sandbox.prepare_state(clock, "codex")
    for name in ("launch.lock", "claims.lock"):
        info = (clock / name).lstat()
        assert info.st_mode & 0o077 == 0 and info.st_nlink == 1


def test_ready_brief_checks_attempt_and_request_records_read_only(tmp_path: Path) -> None:
    request = Request("widgets", "oc-task", "lead", "small", "original brief")
    receipt = record_request(tmp_path, request)
    attempt = begin_attempt(tmp_path, receipt).id
    exchange = attempt_readiness.Exchange(9999999999, "c" * 32, "sess-1", True, True, None)
    with transaction(tmp_path, initialize=False) as db:
        db.execute(attempt_readiness.SCHEMA)
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?,?,?,?,?,?,?)",
            (attempt, exchange.deadline, exchange.challenge, exchange.session, 1, 1, None),
        )
    assert attempt_readiness.ready_brief(tmp_path, attempt, exchange) == (
        "Task widgets/oc-task from lead:\noriginal brief"
    )
    with transaction(tmp_path, initialize=False) as db:
        db.execute("UPDATE requests SET brief='changed' WHERE receipt=?", (receipt,))
    with pytest.raises(ValueError, match=r"brief differs"):
        attempt_readiness.ready_brief(tmp_path, attempt, exchange)
    with transaction(tmp_path, initialize=False) as db:
        db.execute("UPDATE requests SET brief='original brief' WHERE receipt=?", (receipt,))
    req_file = tmp_path / "requests" / f"{receipt}.json"
    saved_req = req_file.read_bytes()
    req_file.unlink()
    with pytest.raises(ValueError, match=rf"dispatch request {receipt} has no immutable record"):
        attempt_readiness.ready_brief(tmp_path, attempt, exchange)
    req_file.write_bytes(saved_req)
    req_file.chmod(0o600)
    (tmp_path / "attempts" / f"{attempt}.json").unlink()
    with pytest.raises(ValueError, match=rf"dispatch attempt {attempt} has no immutable record"):
        attempt_readiness.ready_brief(tmp_path, attempt, exchange)


def test_missing_record_recovery_steps_behave_as_documented(tmp_path: Path) -> None:
    req = Request("widgets", "old-task", "lead", "small", "brief")
    old_receipt = record_request(tmp_path, req)
    with pytest.raises(ValueError, match="unknown dispatch attempt"):
        attempt_drop.record_drop(tmp_path, old_receipt, "stale", lambda: "lead")
    old_attempt = begin_attempt(tmp_path, old_receipt).id
    attempt_drop.record_drop(tmp_path, old_attempt, "stale", lambda: "lead")
    assert record_request(tmp_path, req) == old_receipt
    new_receipt = record_request(tmp_path, Request("widgets", "new-task", "lead", "small", "brief"))
    assert new_receipt != old_receipt

    with job_store.job_transaction(tmp_path, initialize=True) as db:
        run1 = job_store.create_run(
            db,
            job="nightly",
            source="manual",
            limit_minutes=10,
            created_at=1,
            project="widgets",
        )
        run2 = job_store.create_run(
            db,
            job="nightly",
            source="manual",
            limit_minutes=10,
            created_at=2,
            item_key="item-2",
            project="widgets",
        )
    choose = lambda _last: Choice("small", "sub", "reason")  # noqa: E731
    job1 = job_store.create_job_attempt(
        tmp_path,
        run_id=run1.run_id,
        job="nightly",
        project="widgets",
        level="mid",
        priority="normal",
        brief="job brief",
        try_number=1,
        choose=choose,
        last_result_path="/results/prev.md",
        input_path="/inputs/in.json",
        now=1,
    )
    with pytest.raises(ValueError, match="job attempts cannot be dropped with spore drop"):
        attempt_drop.record_drop(tmp_path, job1.attempt_id, "stale", lambda: "job-nightly")
    job2 = job_store.create_job_attempt(
        tmp_path,
        run_id=run2.run_id,
        job="nightly",
        project="widgets",
        level="mid",
        priority="normal",
        brief="job brief",
        try_number=1,
        choose=choose,
        now=2,
    )
    assert job2.receipt != job1.receipt
    assert dispatch_records.read_request(tmp_path, job1.receipt).job_fields == (
        dispatch_records.JobFields("nightly", run1.run_id, "/results/prev.md", "/inputs/in.json")
    )
    assert dispatch_records.read_request(tmp_path, job2.receipt).job_fields == (
        dispatch_records.JobFields("nightly", run2.run_id, None, None)
    )
