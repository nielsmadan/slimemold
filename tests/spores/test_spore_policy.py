import http.client
import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from slimemold import cli
from slimemold.commands import common
from slimemold.config import service_policy
from slimemold.spores import dispatch, spore_sandbox

URL = "https://github.com/example/widgets.git"
PUBLIC = {"full_name": "example/widgets", "private": False, "visibility": "public"}
PROFILE = '[worker]\nharness="codex"\nmodel="sample"\neffort="low"\n'


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    connect = MagicMock()
    response = connect.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps(PUBLIC).encode()
    monkeypatch.setattr(http.client, "HTTPSConnection", connect)
    return connect


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "config/slimemold"
    config.mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config.parent))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(common, "calling_agent", lambda: "lead")
    (config / "config.toml").write_text(
        'agents_dir="../../agents"\nprompt_dir="prompts"\nwrapper_dir="bin"\n'
        'bellhop_config="../bellhop/config.toml"\ndefault_cwd="work"\n'
        'launcher_file="launcher.toml"\n[homes]\n'
    )
    (config / "launcher.toml").write_text(
        f'[spore_sandbox]\nroot="/checkouts"\n[spore_sandbox.repositories]\nwidgets="{URL}"\n'
    )
    spores = tmp_path / "agents/spores"
    spores.mkdir(parents=True)
    (spores / "profiles.toml").write_text(PROFILE)
    (tmp_path / "brief").write_text("Check the title.")
    return tmp_path


def submit(fleet: Path, *options: str) -> int:
    return cli.main(
        [
            "dispatch",
            "--project",
            "widgets",
            "--task",
            "title",
            "--brief",
            str(fleet / "brief"),
            *(options or ("--profile", "worker")),
        ]
    )


@pytest.mark.parametrize("allow", ["true", "false"])
@pytest.mark.parametrize("mark", ["true", "false", None])
@pytest.mark.parametrize("kind", ["open_source", "own_private", "client", None])
def test_dispatch_policy(  # noqa: PLR0913, PLR0917
    fleet: Path,
    github: MagicMock,
    capsys: pytest.CaptureFixture[str],
    kind: str | None,
    mark: str | None,
    allow: str,
) -> None:
    spores = fleet / "agents/spores"
    entry = f'widgets="{kind}"\n' if kind else ""
    (spores / "projects.toml").write_text(f"allow_own_private={allow}\n[projects]\n{entry}")
    if mark:
        (spores / "profiles.toml").write_text(PROFILE + f"trains_on_requests={mark}\n")
    allowed = (
        mark == "false" or kind == "open_source" or (kind == "own_private" and allow == "true")
    )
    assert submit(fleet) == (0 if allowed else 1)
    result = capsys.readouterr()
    if allowed:
        assert json.loads(result.out)["status"] == "waiting"
    else:
        assert "worker trains on requests" in result.err
        assert "own private" in result.err if kind == "own_private" else "client" in result.err
    assert (fleet / "state/slimemold/clock" / dispatch.NAME).exists() == allowed
    if kind == "open_source" and mark != "false":
        github.assert_called_once_with("api.github.com", timeout=3)
        github.return_value.request.assert_called_once_with(
            "GET", "/repos/example/widgets", headers={"User-Agent": "slimemold"}
        )
    else:
        github.assert_not_called()


@pytest.mark.parametrize("mark", ["true", "false", None])
def test_no_project_file_keeps_legacy_dispatch(
    fleet: Path, github: MagicMock, mark: str | None
) -> None:
    if mark:
        (fleet / "agents/spores/profiles.toml").write_text(PROFILE + f"trains_on_requests={mark}\n")
    assert submit(fleet) == 0
    github.assert_not_called()


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("[projects", "projects.toml"),
        ('[projects]\nwidgets="public"', "open_source"),
        ("[projects]\nwidgets=1", "open_source"),
        ('[projects]\n"Widget"="client"', "project name"),
        ('allow_own_private="true"', "true or false"),
        ("allow_client=true", "unknown keys"),
        ("projects=[]", "table"),
    ],
)
def test_invalid_policy_blocks_even_a_nontraining_profile(
    fleet: Path, capsys: pytest.CaptureFixture[str], raw: str, message: str
) -> None:
    (fleet / "agents/spores/profiles.toml").write_text(PROFILE + "trains_on_requests=false\n")
    (fleet / "agents/spores/projects.toml").write_text(raw)
    assert submit(fleet) == 1
    assert message in capsys.readouterr().err
    assert cli.main(["sync", "--config", str(fleet / "config/slimemold/config.toml")]) == 1
    assert message in capsys.readouterr().err
    assert not (fleet / "state/slimemold/clock" / dispatch.NAME).exists()


@pytest.mark.parametrize("launcher", ["", '[spore_sandbox]\nroot="/checkouts"\n'])
def test_sync_accepts_project_names_without_a_repository_table(fleet: Path, launcher: str) -> None:
    config = fleet / "config/slimemold"
    (config / "launcher.toml").write_text(launcher)
    (fleet / "agents/AGENTS.md").write_text("Fleet rules.\n")
    agent = fleet / "agents/lead"
    agent.mkdir()
    (agent / "agent.toml").write_text('harness="codex"\nmodel="sample"\neffort="low"\n')
    (config / "config.toml").write_text((config / "config.toml").read_text() + 'codex="home"\n')
    (fleet / "agents/spores/projects.toml").write_text(
        '[projects]\nwidgets="own_private"\ncatalog="client"\npublic="open_source"\n'
    )
    assert cli.main(["sync", "--config", str(config / "config.toml")]) == 0


def test_sync_reports_unknown_project(fleet: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (fleet / "agents/spores/projects.toml").write_text('[projects]\nunknown="client"\n')
    assert cli.main(["sync", "--config", str(fleet / "config/slimemold/config.toml")]) == 1
    assert "projects.toml: unknown projects: unknown" in capsys.readouterr().err


def test_non_boolean_mark_is_an_error(fleet: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (fleet / "agents/spores/projects.toml").write_text("[projects]\n")
    (fleet / "agents/spores/profiles.toml").write_text(PROFILE + 'trains_on_requests="false"\n')
    assert submit(fleet) == 1
    assert "trains_on_requests must be true or false" in capsys.readouterr().err
    assert cli.main(["sync", "--config", str(fleet / "config/slimemold/config.toml")]) == 1
    assert (
        "profiles.toml: worker: trains_on_requests must be true or false" in capsys.readouterr().err
    )


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (404, PUBLIC, "private or missing"),
        (403, PUBLIC, "HTTP 403"),
        (301, PUBLIC, "HTTP 301"),
        (200, {**PUBLIC, "private": True}, "not confirmed public"),
        (200, {**PUBLIC, "visibility": "internal"}, "not confirmed public"),
        (200, {**PUBLIC, "full_name": "another/widgets"}, "requested repository"),
        (200, {}, "requested repository"),
        (200, None, "could not verify"),
    ],
)
def test_only_positive_public_evidence_allows_dispatch(  # noqa: PLR0913, PLR0917
    fleet: Path,
    github: MagicMock,
    capsys: pytest.CaptureFixture[str],
    status: int,
    body: dict[str, object] | None,
    reason: str,
) -> None:
    response = github.return_value.getresponse.return_value
    response.status = status
    response.read.return_value = json.dumps(body).encode() if body is not None else b""
    (fleet / "agents/spores/projects.toml").write_text('[projects]\nwidgets="open_source"\n')
    assert submit(fleet) == 1
    assert reason in capsys.readouterr().err
    assert not (fleet / "state/slimemold/clock" / dispatch.NAME).exists()
    github.return_value.close.assert_called_once()


@pytest.mark.parametrize(
    ("failure", "reason"), [(TimeoutError, "timed out"), (OSError, "could not verify")]
)
def test_unreachable_repository(
    fleet: Path,
    github: MagicMock,
    capsys: pytest.CaptureFixture[str],
    failure: type[OSError],
    reason: str,
) -> None:
    github.return_value.request.side_effect = failure
    (fleet / "agents/spores/projects.toml").write_text('[projects]\nwidgets="open_source"\n')
    assert submit(fleet) == 1
    assert reason in capsys.readouterr().err
    assert not (fleet / "state/slimemold/clock" / dispatch.NAME).exists()


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("", "unknown repository"),
        ("https://git.example.test/example/widgets", "unsupported repository"),
        ("https://github.com.example.test/example/widgets", "unsupported repository"),
        ("https://github.com/example/widgets/issues", "unsupported repository"),
        ("https://github.com/example/../", "unsupported repository"),
        ("https://github.com/example/widgets?ref=main", "could not resolve"),
        ("https://github.com:example/widgets", "unsupported repository"),
        ("unknown", "could not resolve"),
    ],
)
def test_unknown_source_is_refused_without_a_request(
    fleet: Path, github: MagicMock, capsys: pytest.CaptureFixture[str], url: str, reason: str
) -> None:
    launcher = fleet / "config/slimemold/launcher.toml"
    launcher.write_text(
        launcher.read_text().replace(f'widgets="{URL}"', f'widgets="{url}"' if url else "")
    )
    (fleet / "agents/spores/projects.toml").write_text('[projects]\nwidgets="open_source"\n')
    assert submit(fleet) == 1
    assert reason in capsys.readouterr().err
    github.assert_not_called()


def test_local_source_checks_its_origin(fleet: Path, github: MagicMock) -> None:
    seed = fleet / "seed"
    subprocess.run(["git", "init", str(seed)], check=True, capture_output=True, timeout=10)
    subprocess.run(["git", "remote", "add", "origin", URL], cwd=seed, check=True, timeout=10)
    launcher = fleet / "config/slimemold/launcher.toml"
    launcher.write_text(launcher.read_text().replace(URL, str(seed)))
    (fleet / "agents/spores/projects.toml").write_text('[projects]\nwidgets="open_source"\n')
    assert submit(fleet) == 0
    github.return_value.request.assert_called_once_with(
        "GET", "/repos/example/widgets", headers={"User-Agent": "slimemold"}
    )


def test_ambiguous_local_origin_is_refused(fleet: Path, github: MagicMock) -> None:
    seed = fleet / "seed"
    subprocess.run(["git", "init", str(seed)], check=True, capture_output=True, timeout=10)
    for url in ("https://github.com/example/private.git", URL):
        subprocess.run(
            ["git", "config", "--add", "remote.origin.url", url], cwd=seed, check=True, timeout=10
        )
    launcher = fleet / "config/slimemold/launcher.toml"
    launcher.write_text(launcher.read_text().replace(URL, str(seed)))
    (fleet / "agents/spores/projects.toml").write_text('[projects]\nwidgets="open_source"\n')
    assert submit(fleet) == 1
    github.assert_not_called()
    assert not (fleet / "state/slimemold/clock" / dispatch.NAME).exists()


@pytest.mark.parametrize("change", ["class", "mark", "visibility"])
def test_start_rechecks_before_preparing_any_worker(
    fleet: Path,
    github: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str,
) -> None:
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "fixture"),
    )
    prepare = MagicMock()
    monkeypatch.setattr(spore_sandbox, "prepare_worker", prepare)
    spores = fleet / "agents/spores"
    projects = spores / "projects.toml"
    profiles = spores / "profiles.toml"
    projects.write_text('[projects]\nwidgets="open_source"\n')
    if change == "mark":
        projects.write_text('[projects]\nwidgets="client"\n')
        profiles.write_text(PROFILE + "trains_on_requests=false\n")
    assert submit(fleet) == 0
    receipt = json.loads(capsys.readouterr().out)["receipt"]
    if change == "class":
        projects.write_text('[projects]\nwidgets="client"\n')
    elif change == "mark":
        profiles.write_text(PROFILE + "trains_on_requests=true\n")
    else:
        github.return_value.getresponse.return_value.status = 404
    assert cli.main(["spore", "start", receipt]) == 1
    reason = "private or missing" if change == "visibility" else "client code"
    assert reason in capsys.readouterr().err
    prepare.assert_not_called()
    assert github.call_count == {"class": 1, "mark": 0, "visibility": 2}[change]
    assert not (fleet / "state/slimemold/clock/spores").exists()
