from pathlib import Path

import pytest

from slimemold.runtime.session_dirs import claude_project_folder, pi_project_folder


@pytest.mark.parametrize(
    ("cwd", "expected"),
    [
        (Path("/work/repo_1/spore-01"), "-work-repo-1-spore-01"),
        (Path("/work/cafe\u0301/run"), "-work-caf--run"),
        (Path("/work/caf\u00e9/run"), "-work-caf--run"),
        (Path("/work/dog\U0001f415/run"), "-work-dog---run"),
    ],
    ids=["plain-ascii", "decomposed-e", "composed-e", "emoji-dog"],
)
def test_claude_project_folder_uses_nfc_and_utf16_code_units(cwd: Path, expected: str) -> None:
    assert claude_project_folder(cwd) == expected


@pytest.mark.parametrize(
    ("cwd", "expected"),
    [
        (Path("/work/repo_1/tmp.1/spore-01"), "--work-repo_1-tmp.1-spore-01--"),
        (Path("/work/a:b/c"), "--work-a-b-c--"),
    ],
    ids=["preserves-dots-and-underscores", "replaces-colons"],
)
def test_pi_project_folder_keeps_existing_encoding(cwd: Path, expected: str) -> None:
    assert pi_project_folder(cwd) == expected
