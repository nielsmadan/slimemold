import json
from pathlib import Path

import pytest

from slimemold import cli
from slimemold.cli import main
from slimemold.poll import Pull, Snapshot


def test_poll_is_off_without_its_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["poll", "--config", str(tmp_path / "poll.toml")]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "disabled"


def test_poll_refuses_a_wrong_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "poll.toml"
    config.write_text("dev = 1\n")
    assert main(["poll", "--config", str(config)]) == 1
    assert "alerts_room" in json.loads(capsys.readouterr().err)["error"]


def test_poll_previews_what_github_shows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "poll.toml"
    config.write_text(
        'dev = "dev"\nreview = "rev"\nmaintainer = "maintainer"\nalerts_room = "alerts"\n'
        '[reviewers]\nlead = ["enki"]\n[repo."o/n"]\nlead = "lead"\n'
    )
    asked = []

    def fetch(slug: str, token: str) -> Snapshot:
        asked.append((slug, token))
        red = Pull(3, "dev", False, "h", "FAILURE", "MERGEABLE", frozenset(), ())
        return Snapshot("m", "SUCCESS", None, (red,), ())

    monkeypatch.setattr(cli, "fetch", fetch)
    monkeypatch.setenv("GH_TOKEN_O", "secret")
    assert main(["poll", "--config", str(config)]) == 0
    printed = capsys.readouterr()
    lines = [json.loads(line) for line in printed.out.splitlines()]
    assert asked == [("o/n", "secret")]
    assert [(line["kind"], line["to"], line["trigger"]) for line in lines] == [
        ("red", ["lead"], "poll:o/n#3:red:h")
    ]
    assert "secret" not in printed.out + printed.err


def test_poll_fails_when_a_token_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "poll.toml"
    config.write_text(
        'dev = "dev"\nreview = "rev"\nmaintainer = "maintainer"\nalerts_room = "alerts"\n'
        '[repo."o/n"]\nlead = "lead"\nreview = "maintainer"\n'
    )
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN_O", raising=False)
    assert main(["poll", "--config", str(config)]) == 1
    line = json.loads(capsys.readouterr().out)
    assert (line["status"], line["repo"]) == ("error", "o/n")
    assert "GH_TOKEN_O" in line["error"]
