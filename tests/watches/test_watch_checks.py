import json
import os
from pathlib import Path

import pytest

from slimemold.watches import checks
from slimemold.watches.config import Settings, VersionSource


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_fake_gh(
    tmp_path: Path, *, stdout: str = "", stderr: str = "", exit_code: int = 0, sleep_s: float = 0.0
) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    env_dump = tmp_path / "env-dump.json"
    _write_exec(
        bin_dir / "gh",
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys, time\n"
        f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)))\n"
        f"if {sleep_s!r}: time.sleep({sleep_s!r})\n"
        f"sys.stdout.write({stdout!r})\n"
        f"sys.stderr.write({stderr!r})\n"
        f"raise SystemExit({exit_code!r})\n",
    )
    return (
        {
            "HOME": str(tmp_path / "home"),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "LANG": "en_US.UTF-8",
            "AWS_SECRET_ACCESS_KEY": "ambient-secret",
            "ANTHROPIC_API_KEY": "ambient-key",
            "GITHUB_TOKEN": "ambient-github",
            "SSH_AUTH_SOCK": str(tmp_path / "agent.sock"),
        },
        env_dump,
    )


TOKEN_ENV = {"GH_TOKEN_ACME": "readonly-token"}


def _settings(**kwargs: object) -> Settings:
    defaults: dict[str, object] = {
        "allowed_repos": frozenset({"acme/widget"}),
    }
    defaults.update(kwargs)
    return Settings(**defaults)  # type: ignore[arg-type]


def _graphql_reply(
    *,
    release: object = None,
    errors: object = None,
) -> str:
    payload: dict[str, object] = {"data": {"repository": {"release": release}}}
    if errors is not None:
        payload["errors"] = errors
    return json.dumps(payload)


def test_pr_merged_env_isolation_and_states(tmp_path: Path) -> None:
    svc_env, dump = _make_fake_gh(
        tmp_path,
        stdout=json.dumps(
            {
                "url": "https://github.com/acme/widget/pull/7",
                "state": "MERGED",
                "mergeCommit": {"oid": "c" * 40},
                "mergedAt": "2026-12-27T12:00:00Z",
            }
        ),
    )
    expected_tok = "readonly-token-123"
    res = checks.evaluate_watch(
        "pr-merged",
        {"repo": "acme/widget", "pr": 7},
        _settings(),
        service_env=svc_env,
        token_env={"GH_TOKEN_ACME": expected_tok, "ANTHROPIC_API_KEY": "nope"},
        timeout_seconds=5.0,
    )
    assert res.outcome == "passed"
    assert "cccccccccccc" in res.detail
    seen_env = json.loads(dump.read_text(encoding="utf-8"))
    assert seen_env["GH_PROMPT_DISABLED"] == "1"
    assert seen_env["GH_TOKEN"] == expected_tok
    assert "AWS_SECRET_ACCESS_KEY" not in seen_env
    assert "ANTHROPIC_API_KEY" not in seen_env
    assert "GITHUB_TOKEN" not in seen_env
    assert "SSH_AUTH_SOCK" not in seen_env


@pytest.mark.parametrize(
    ("stdout", "exit_code", "expected_code"),
    [
        ("not json", 0, "malformed_output"),
        (
            '{"url": "https://github.com/other/repo/pull/7", "state": "MERGED"}',
            0,
            "target_mismatch",
        ),
        (
            '{"url": "https://github.com/acme/widget/pull/7", "state": "MERGED", "mergeCommit": null, "mergedAt": "2026-12-27T12:00:00Z"}',
            0,
            "malformed_output",
        ),
        (
            '{"url": "https://github.com/acme/widget/pull/7", "state": "MERGED", "mergeCommit": {"oid": "'
            + "0" * 40
            + '"}, "mergedAt": "2026-12-27T12:00:00Z"}',
            0,
            "malformed_output",
        ),
        ("", 1, "command_failed"),
    ],
)
def test_pr_merged_errors_never_pass_or_leak_stderr(
    tmp_path: Path, stdout: str, exit_code: int, expected_code: str
) -> None:
    svc_env, _ = _make_fake_gh(
        tmp_path, stdout=stdout, stderr="SECRET_RAW_STDERR_LINE", exit_code=exit_code
    )
    res = checks.evaluate_watch(
        "pr-merged",
        {"repo": "acme/widget", "pr": 7},
        _settings(),
        service_env=svc_env,
        token_env=TOKEN_ENV,
        timeout_seconds=5.0,
    )
    assert res.outcome == "error"
    assert res.error_code == expected_code
    assert "SECRET_RAW_STDERR_LINE" not in res.detail


def test_pr_merged_timeout_raises_check_timeout(tmp_path: Path) -> None:
    svc_env, _ = _make_fake_gh(tmp_path, sleep_s=2.0)
    with pytest.raises(checks.CheckTimeoutError):
        checks.evaluate_watch(
            "pr-merged",
            {"repo": "acme/widget", "pr": 7},
            _settings(),
            service_env=svc_env,
            token_env=TOKEN_ENV,
            timeout_seconds=0.1,
        )


def test_release_published_missing_draft_and_published(tmp_path: Path) -> None:
    for reply, expected in (
        (_graphql_reply(release=None), "pending"),
        (
            _graphql_reply(
                release={
                    "tagName": "v0.1.1",
                    "isDraft": True,
                    "publishedAt": None,
                    "url": "https://github.com/acme/widget/releases/tag/v0.1.1",
                },
            ),
            "pending",
        ),
        (
            _graphql_reply(
                release={
                    "tagName": "v0.1.1",
                    "isDraft": False,
                    "publishedAt": "2026-12-27T12:10:00Z",
                    "url": "https://github.com/acme/widget/releases/tag/v0.1.1",
                },
            ),
            "passed",
        ),
    ):
        svc_env, _ = _make_fake_gh(tmp_path, stdout=reply)
        res = checks.evaluate_watch(
            "release-published",
            {"repo": "acme/widget", "tag": "v0.1.1"},
            _settings(),
            service_env=svc_env,
            token_env=TOKEN_ENV,
            timeout_seconds=5.0,
        )
        assert res.outcome == expected


@pytest.mark.parametrize(
    ("stdout", "exit_code", "expected_code"),
    [
        ("", 1, "command_failed"),
        (_graphql_reply(errors=[{"message": "boom"}]), 0, "malformed_output"),
        (
            _graphql_reply(
                release={
                    "tagName": "v9.9.9",
                    "isDraft": False,
                    "publishedAt": "2026-12-27T12:10:00Z",
                    "url": "https://github.com/acme/widget/releases/tag/v9.9.9",
                }
            ),
            0,
            "target_mismatch",
        ),
        (
            _graphql_reply(
                release={
                    "tagName": "v0.1.1",
                    "isDraft": False,
                    "publishedAt": "2026-12-27T12:10:00Z",
                    "url": "https://github.com/other/repo/releases/tag/v0.1.1",
                }
            ),
            0,
            "target_mismatch",
        ),
        (
            _graphql_reply(
                release={
                    "tagName": "v0.1.1",
                    "isDraft": False,
                    "publishedAt": "2026-12-27T12:10:00Z",
                }
            ),
            0,
            "malformed_output",
        ),
        (
            _graphql_reply(
                release={
                    "tagName": "v0.1.1",
                    "isDraft": False,
                    "publishedAt": None,
                    "url": "https://github.com/acme/widget/releases/tag/v0.1.1",
                }
            ),
            0,
            "malformed_output",
        ),
        (
            _graphql_reply(
                release={
                    "tagName": "v0.1.1",
                    "isDraft": False,
                    "publishedAt": "not-a-timestamp",
                    "url": "https://github.com/acme/widget/releases/tag/v0.1.1",
                }
            ),
            0,
            "malformed_output",
        ),
    ],
)
def test_release_errors_never_pass_and_do_not_query_workflow_runs(
    tmp_path: Path, stdout: str, exit_code: int, expected_code: str
) -> None:
    svc_env, _ = _make_fake_gh(tmp_path, stdout=stdout, stderr="RAW_ERR", exit_code=exit_code)
    res = checks.evaluate_watch(
        "release-published",
        {"repo": "acme/widget", "tag": "v0.1.1"},
        _settings(),
        service_env=svc_env,
        token_env=TOKEN_ENV,
        timeout_seconds=5.0,
    )
    assert res.outcome == "error"
    assert res.error_code == expected_code
    assert "RAW_ERR" not in res.detail


def test_release_query_only_reads_release_publication_on_github_com(tmp_path: Path) -> None:
    argv_dump = tmp_path / "argv-dump.json"
    env_dump = tmp_path / "env-dump.json"
    bin_dir = tmp_path / "bin-release"
    bin_dir.mkdir(exist_ok=True)
    _write_exec(
        bin_dir / "gh",
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        f"pathlib.Path({str(argv_dump)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)))\n"
        f"sys.stdout.write({_graphql_reply(release=None)!r})\n",
    )
    res = checks.evaluate_watch(
        "release-published",
        {"repo": "acme/widget", "tag": "v0.1.1"},
        _settings(),
        service_env={
            "HOME": str(tmp_path / "home"),
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "LANG": "en_US.UTF-8",
        },
        token_env=TOKEN_ENV,
        timeout_seconds=5.0,
    )
    assert res.outcome == "pending"
    argv = json.loads(argv_dump.read_text(encoding="utf-8"))
    argv_text = " ".join(argv)
    assert argv[:5] == ["api", "graphql", "--hostname", "github.com", "-f"]
    assert "release(tagName: $tag)" in argv_text
    assert "checkSuites" not in argv_text
    assert "workflowRun" not in argv_text
    seen_env = json.loads(env_dump.read_text(encoding="utf-8"))
    assert seen_env["GH_HOST"] == "github.com"
    assert "XDG_CONFIG_HOME" not in seen_env
    assert seen_env["GH_CONFIG_DIR"] and seen_env["GH_CONFIG_DIR"] != str(tmp_path / "xdg")


def test_installed_version_pending_pass_and_errors(tmp_path: Path) -> None:
    env_dump = tmp_path / "ver-env.json"
    out_file = tmp_path / "ver-out.txt"
    code_file = tmp_path / "ver-code.txt"
    tool = _write_exec(
        tmp_path / "fake-ver",
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)))\n"
        f"sys.stdout.write(pathlib.Path({str(out_file)!r}).read_text())\n"
        f"raise SystemExit(int(pathlib.Path({str(code_file)!r}).read_text()))\n",
    )
    settings = _settings(
        version_sources={"demo": VersionSource("demo", (str(tool), "--version"), prefix="demo ")}
    )
    svc_env = {
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ["PATH"],
        "LANG": "en_US.UTF-8",
        "GH_TOKEN": "should-not-pass",
    }

    out_file.write_text("demo 0.4.0\n", encoding="utf-8")
    code_file.write_text("0", encoding="utf-8")
    r_pending = checks.evaluate_watch(
        "installed-version",
        {"source": "demo", "version": "0.5.0"},
        settings,
        service_env=svc_env,
        timeout_seconds=5.0,
    )
    assert r_pending.outcome == "pending"
    assert "GH_TOKEN" not in json.loads(env_dump.read_text(encoding="utf-8"))

    out_file.write_text("demo 0.5.0\n", encoding="utf-8")
    r_pass = checks.evaluate_watch(
        "installed-version",
        {"source": "demo", "version": "0.5.0"},
        settings,
        service_env=svc_env,
        timeout_seconds=5.0,
    )
    assert r_pass.outcome == "passed"

    for raw_out, exit_code, expected_code in (
        ("other 0.5.0\n", 0, "malformed_output"),
        ("demo 0.5.0\nextra\n", 0, "malformed_output"),
        ("", 0, "malformed_output"),
        ("demo 0.5.0\n", 1, "command_failed"),
    ):
        out_file.write_text(raw_out, encoding="utf-8")
        code_file.write_text(str(exit_code), encoding="utf-8")
        r_err = checks.evaluate_watch(
            "installed-version",
            {"source": "demo", "version": "0.5.0"},
            settings,
            service_env=svc_env,
            timeout_seconds=5.0,
        )
        assert r_err.outcome == "error" and r_err.error_code == expected_code

    missing_src = _settings(
        version_sources={"missing": VersionSource("missing", (str(tmp_path / "nope"),))}
    )
    r_unavail = checks.evaluate_watch(
        "installed-version",
        {"source": "missing", "version": "1.0.0"},
        missing_src,
        service_env=svc_env,
        timeout_seconds=5.0,
    )
    assert r_unavail.outcome == "error" and r_unavail.error_code == "command_unavailable"
