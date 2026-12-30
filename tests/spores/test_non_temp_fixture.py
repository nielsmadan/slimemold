import tempfile
from pathlib import Path
from typing import Any

import pytest

from fixtures.non_temp import NON_TEMP_ROOT, non_temp_dir


def test_non_temp_dir_falls_back_to_cwd_when_var_tmp_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_tempdir = tempfile.TemporaryDirectory
    cwd = Path.cwd().resolve()

    def guarded(
        suffix: str | None = None,
        prefix: str | None = None,
        dir: str | Path | None = None,
        ignore_cleanup_errors: bool = False,
    ) -> Any:
        if dir == NON_TEMP_ROOT:
            raise PermissionError("sandbox denied /var/tmp")
        return real_tempdir(
            suffix=suffix,
            prefix=prefix,
            dir=dir,
            ignore_cleanup_errors=ignore_cleanup_errors,
        )

    monkeypatch.setattr(tempfile, "TemporaryDirectory", guarded)
    with non_temp_dir("fallback-check-") as path:
        assert path.is_dir()
        assert path.parent == cwd
    assert not path.exists()


def test_non_temp_dir_reraises_when_cwd_is_inside_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_tempdir = tempfile.TemporaryDirectory

    def guarded(
        suffix: str | None = None,
        prefix: str | None = None,
        dir: str | Path | None = None,
        ignore_cleanup_errors: bool = False,
    ) -> Any:
        if dir == NON_TEMP_ROOT:
            raise PermissionError("sandbox denied /var/tmp")
        return real_tempdir(
            suffix=suffix,
            prefix=prefix,
            dir=dir,
            ignore_cleanup_errors=ignore_cleanup_errors,
        )

    monkeypatch.setattr(tempfile, "TemporaryDirectory", guarded)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(PermissionError, match="sandbox denied /var/tmp"), non_temp_dir("fail-"):
        pass


def test_non_temp_dir_propagates_body_permission_error_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_tempdir = tempfile.TemporaryDirectory
    created_dirs: list[str | Path | None] = []
    cwd = Path.cwd().resolve()

    def tracking(
        suffix: str | None = None,
        prefix: str | None = None,
        dir: str | Path | None = None,
        ignore_cleanup_errors: bool = False,
    ) -> Any:
        created_dirs.append(dir)
        actual_dir = tmp_path if dir == NON_TEMP_ROOT else dir
        return real_tempdir(
            suffix=suffix,
            prefix=prefix,
            dir=actual_dir,
            ignore_cleanup_errors=ignore_cleanup_errors,
        )

    monkeypatch.setattr(tempfile, "TemporaryDirectory", tracking)

    with pytest.raises(PermissionError, match="caller body failed"), non_temp_dir("body-err-"):
        raise PermissionError("caller body failed")

    assert created_dirs == [NON_TEMP_ROOT]
    assert list(cwd.glob(".body-err-*")) == []


def test_non_temp_dir_checks_both_env_tmpdir_and_gettempdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_tempdir = tempfile.TemporaryDirectory
    env_dir = tmp_path / "env-tmp"
    sys_dir = tmp_path / "sys-tmp"
    env_dir.mkdir()
    sys_dir.mkdir()

    def guarded(
        suffix: str | None = None,
        prefix: str | None = None,
        dir: str | Path | None = None,
        ignore_cleanup_errors: bool = False,
    ) -> Any:
        if dir == NON_TEMP_ROOT:
            raise PermissionError("sandbox denied /var/tmp")
        return real_tempdir(
            suffix=suffix,
            prefix=prefix,
            dir=dir,
            ignore_cleanup_errors=ignore_cleanup_errors,
        )

    monkeypatch.setattr(tempfile, "TemporaryDirectory", guarded)
    monkeypatch.setenv("TMPDIR", str(env_dir))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_dir))

    monkeypatch.chdir(sys_dir)
    with pytest.raises(PermissionError, match="sandbox denied /var/tmp"), non_temp_dir("sys-"):
        pass

    monkeypatch.chdir(env_dir)
    with pytest.raises(PermissionError, match="sandbox denied /var/tmp"), non_temp_dir("env-"):
        pass
