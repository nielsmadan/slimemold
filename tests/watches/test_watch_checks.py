import json
import os
from pathlib import Path

import pytest

from slimemold.reviews import github
from slimemold.watches import checks
from slimemold.watches.config import Settings, VersionSource

TOKEN_ENV = {"GH_TOKEN_ACME": "readonly-token"}


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _settings(**kwargs: object) -> Settings:
    defaults: dict[str, object] = {
        "allowed_repos": frozenset({"acme/widget"}),
    }
    defaults.update(kwargs)
    return Settings(**defaults)  # type: ignore[arg-type]


def _pr_reply(*, pull_request: object = None, errors: object = None) -> bytes:
    payload: dict[str, object] = {"data": {"repository": {"pullRequest": pull_request}}}
    if errors is not None:
        payload["errors"] = errors
    return json.dumps(payload).encode("utf-8")


def _release_reply(*, release: object = None, errors: object = None) -> bytes:
    payload: dict[str, object] = {"data": {"repository": {"release": release}}}
    if errors is not None:
        payload["errors"] = errors
    return json.dumps(payload).encode("utf-8")


def test_pr_merged_uses_direct_graphql_transport_and_token_for() -> None:
    captured: list[tuple[dict[str, object], str, float]] = []

    def fake_post(body: bytes, token: str, *, timeout: float = 10) -> bytes:
        captured.append((json.loads(body.decode("utf-8")), token, timeout))
        return _pr_reply(
            pull_request={
                "url": "https://github.com/acme/widget/pull/7",
                "state": "MERGED",
                "mergeCommit": {"oid": "c" * 40},
                "mergedAt": "2026-12-27T12:00:00Z",
            }
        )

    expected_tok = "readonly-token-123"
    res = checks.evaluate_watch(
        "pr-merged",
        {"repo": "acme/widget", "pr": 7},
        _settings(),
        service_env={},
        token_env={"GH_TOKEN_ACME": expected_tok, "ANTHROPIC_API_KEY": "nope"},
        timeout_seconds=5.0,
        post_fn=fake_post,
    )
    assert res.outcome == "passed"
    assert "cccccccccccc" in res.detail
    assert expected_tok not in res.detail
    assert len(captured) == 1
    req, seen_tok, timeout = captured[0]
    assert seen_tok == expected_tok
    assert timeout == 5.0
    assert req["variables"] == {"owner": "acme", "name": "widget", "number": 7}
    assert "pullRequest(number: $number)" in str(req["query"])
    assert "checkSuites" not in str(req["query"])
    assert "workflowRun" not in str(req["query"])


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
def test_pr_open_and_closed_unmerged_stay_pending(state: str) -> None:
    res = checks.evaluate_watch(
        "pr-merged",
        {"repo": "acme/widget", "pr": 7},
        _settings(),
        service_env={},
        token_env=TOKEN_ENV,
        timeout_seconds=5.0,
        post_fn=lambda *_a, **_k: _pr_reply(
            pull_request={
                "url": "https://github.com/acme/widget/pull/7",
                "state": state,
                "mergeCommit": None,
                "mergedAt": None,
            }
        ),
    )
    assert res.outcome == "pending"


@pytest.mark.parametrize(
    ("raw_reply", "expected_code"),
    [
        (b"not json", "malformed_output"),
        (_pr_reply(pull_request=None), "not_found"),
        (_pr_reply(errors=[{"type": "NOT_FOUND", "message": "missing"}]), "malformed_output"),
        (
            _pr_reply(
                pull_request={
                    "url": "https://github.com/other/repo/pull/7",
                    "state": "MERGED",
                    "mergeCommit": {"oid": "c" * 40},
                    "mergedAt": "2026-12-27T12:00:00Z",
                }
            ),
            "target_mismatch",
        ),
        (
            _pr_reply(
                pull_request={
                    "url": "https://github.com/acme/widget/pull/7",
                    "state": "MERGED",
                    "mergeCommit": None,
                    "mergedAt": "2026-12-27T12:00:00Z",
                }
            ),
            "malformed_output",
        ),
        (
            _pr_reply(
                pull_request={
                    "url": "https://github.com/acme/widget/pull/7",
                    "state": "MERGED",
                    "mergeCommit": {"oid": "0" * 40},
                    "mergedAt": "2026-12-27T12:00:00Z",
                }
            ),
            "malformed_output",
        ),
    ],
)
def test_pr_merged_errors_never_pass(raw_reply: bytes, expected_code: str) -> None:
    res = checks.evaluate_watch(
        "pr-merged",
        {"repo": "acme/widget", "pr": 7},
        _settings(),
        service_env={},
        token_env=TOKEN_ENV,
        timeout_seconds=5.0,
        post_fn=lambda *_a, **_k: raw_reply,
    )
    assert res.outcome == "error"
    assert res.error_code == expected_code


def test_github_transport_errors_and_timeouts() -> None:
    for exc, expected_code in (
        (github.Unreachable("GitHub is unreachable: URLError"), "github_unreachable"),
        (ValueError("GitHub refused the query with HTTP 403"), "github_refused"),
    ):
        res = checks.evaluate_watch(
            "pr-merged",
            {"repo": "acme/widget", "pr": 7},
            _settings(),
            service_env={},
            token_env=TOKEN_ENV,
            timeout_seconds=5.0,
            post_fn=lambda *_a, _e=exc, **_k: (_ for _ in ()).throw(_e),
        )
        assert res.outcome == "error"
        assert res.error_code == expected_code
        assert "readonly-token" not in res.detail

    for timeout_exc in (
        TimeoutError("timed out"),
        github.Unreachable("GitHub is unreachable: TimeoutError"),
    ):
        with pytest.raises(checks.CheckTimeoutError):
            checks.evaluate_watch(
                "pr-merged",
                {"repo": "acme/widget", "pr": 7},
                _settings(),
                service_env={},
                token_env=TOKEN_ENV,
                timeout_seconds=5.0,
                post_fn=lambda *_a, _e=timeout_exc, **_k: (_ for _ in ()).throw(_e),
            )


def test_release_published_missing_draft_and_published() -> None:
    for reply, expected in (
        (_release_reply(release=None), "pending"),
        (
            _release_reply(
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
            _release_reply(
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
        res = checks.evaluate_watch(
            "release-published",
            {"repo": "acme/widget", "tag": "v0.1.1"},
            _settings(),
            service_env={},
            token_env=TOKEN_ENV,
            timeout_seconds=5.0,
            post_fn=lambda *_a, _r=reply, **_k: _r,
        )
        assert res.outcome == expected


@pytest.mark.parametrize(
    ("raw_reply", "expected_code"),
    [
        (_release_reply(errors=[{"message": "boom"}]), "malformed_output"),
        (
            _release_reply(
                release={
                    "tagName": "v9.9.9",
                    "isDraft": False,
                    "publishedAt": "2026-12-27T12:10:00Z",
                    "url": "https://github.com/acme/widget/releases/tag/v9.9.9",
                }
            ),
            "target_mismatch",
        ),
        (
            _release_reply(
                release={
                    "tagName": "v0.1.1",
                    "isDraft": False,
                    "publishedAt": "2026-12-27T12:10:00Z",
                    "url": "https://github.com/other/repo/releases/tag/v0.1.1",
                }
            ),
            "target_mismatch",
        ),
        (
            _release_reply(
                release={
                    "tagName": "v0.1.1",
                    "isDraft": False,
                    "publishedAt": "2026-12-27T12:10:00Z",
                }
            ),
            "malformed_output",
        ),
        (
            _release_reply(
                release={
                    "tagName": "v0.1.1",
                    "isDraft": False,
                    "publishedAt": None,
                    "url": "https://github.com/acme/widget/releases/tag/v0.1.1",
                }
            ),
            "malformed_output",
        ),
        (
            _release_reply(
                release={
                    "tagName": "v0.1.1",
                    "isDraft": False,
                    "publishedAt": "not-a-timestamp",
                    "url": "https://github.com/acme/widget/releases/tag/v0.1.1",
                }
            ),
            "malformed_output",
        ),
    ],
)
def test_release_errors_never_pass(raw_reply: bytes, expected_code: str) -> None:
    res = checks.evaluate_watch(
        "release-published",
        {"repo": "acme/widget", "tag": "v0.1.1"},
        _settings(),
        service_env={},
        token_env=TOKEN_ENV,
        timeout_seconds=5.0,
        post_fn=lambda *_a, **_k: raw_reply,
    )
    assert res.outcome == "error"
    assert res.error_code == expected_code


def test_release_query_only_reads_release_publication_via_graphql() -> None:
    captured: list[dict[str, object]] = []

    def fake_post(body: bytes, seen_tok: str, *, timeout: float = 10) -> bytes:
        assert seen_tok == TOKEN_ENV["GH_TOKEN_ACME"]
        assert timeout == 5.0
        captured.append(json.loads(body.decode("utf-8")))
        return _release_reply(release=None)

    res = checks.evaluate_watch(
        "release-published",
        {"repo": "acme/widget", "tag": "v0.1.1"},
        _settings(),
        service_env={},
        token_env=TOKEN_ENV,
        timeout_seconds=5.0,
        post_fn=fake_post,
    )
    assert res.outcome == "pending"
    assert len(captured) == 1
    query = str(captured[0]["query"])
    assert "release(tagName: $tag)" in query
    assert "checkSuites" not in query
    assert "workflowRun" not in query
    assert captured[0]["variables"] == {"owner": "acme", "name": "widget", "tag": "v0.1.1"}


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
