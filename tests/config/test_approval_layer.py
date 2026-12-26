from collections.abc import Callable
from pathlib import Path

import pytest

from slimemold.runtime.layout import load_agents
from slimemold.spores.spore_start import prepare_role

MANIFEST = 'harness = "claude"\nmodel = "example"\neffort = "low"\n'
AGENT = "# AGENTS.md\n\nFleet\n\n# team/AGENTS.md\n\nTeam\n"
WORKER = "# AGENTS.md\n\nFleet\n\n# spores/AGENTS.md\n\nWorker\n"


@pytest.fixture
def definitions(tmp_path: Path) -> Path:
    root = tmp_path / "agents"
    for name, text in (
        ("AGENTS.md", "Fleet"),
        ("team/AGENTS.md", "Team"),
        ("team/APPROVAL.md", "Only the root file counts"),
        ("team/alder/agent.toml", MANIFEST),
        ("spores/AGENTS.md", "Worker"),
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def agent_prompt(root: Path) -> str:
    (agent,) = load_agents(root)
    return agent.prompt


def worker_prompt(root: Path) -> str:
    return prepare_role(root.parent / "state", root, "spore-fixture").read_text()


def test_prompts_without_the_approval_file(definitions: Path) -> None:
    assert agent_prompt(definitions) == AGENT
    assert worker_prompt(definitions) == WORKER


def test_approval_file_follows_the_root_layer(definitions: Path) -> None:
    (definitions / "APPROVAL.md").write_text("Approval rules\n")
    layered = "Fleet\n\n# APPROVAL.md\n\nApproval rules\n\n"

    assert agent_prompt(definitions) == AGENT.replace("Fleet\n\n", layered)
    assert worker_prompt(definitions) == WORKER.replace("Fleet\n\n", layered)


def test_approval_file_leads_when_the_root_has_no_instructions(definitions: Path) -> None:
    (definitions / "AGENTS.md").unlink()
    (definitions / "APPROVAL.md").write_text("Approval rules")

    assert agent_prompt(definitions) == (
        "# APPROVAL.md\n\nApproval rules\n\n# team/AGENTS.md\n\nTeam\n"
    )


def symlink_to_a_file(path: Path) -> None:
    target = path.with_name("elsewhere.md")
    target.write_text("Approval rules")
    path.symlink_to(target)


def dangling_symlink(path: Path) -> None:
    path.symlink_to(path.with_name("missing.md"))


@pytest.mark.parametrize("make", [symlink_to_a_file, dangling_symlink, Path.mkdir])
@pytest.mark.parametrize("render", [agent_prompt, worker_prompt])
def test_refuses_an_approval_path_that_is_not_a_regular_file(
    definitions: Path, make: Callable[[Path], None], render: Callable[[Path], str]
) -> None:
    path = definitions / "APPROVAL.md"
    make(path)

    with pytest.raises(ValueError) as refused:
        render(definitions)

    assert str(refused.value) == f"expected a regular file: {path}"
