import argparse
import re
from pathlib import Path

from slimemold import cli
from slimemold.install import cli as install_cli

ROOT = Path(__file__).resolve().parents[2]
COMMANDS_DOC = ROOT / "docs/user/commands.md"
HELP_FLAGS = frozenset({"-h", "--help"})
SECTION_HEADING = re.compile(r"^#{2,3} `([^`]+)`(?:\s+\([^)]*\))?$", re.MULTILINE)


def _walk_parser(
    parser: argparse.ArgumentParser,
    path: tuple[str, ...] = (),
) -> dict[tuple[str, ...], set[str]]:
    found: dict[tuple[str, ...], set[str]] = {}
    visible_options = {
        option
        for action in parser._actions
        if not isinstance(action, argparse._SubParsersAction) and action.help != argparse.SUPPRESS
        for option in action.option_strings
        if option not in HELP_FLAGS
    }
    if path:
        found[path] = visible_options
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, subparser in action.choices.items():
                found.update(_walk_parser(subparser, (*path, name)))
    return found


def _documented_sections(text: str) -> dict[str, str]:
    matches = list(SECTION_HEADING.finditer(text))
    sections: dict[str, str] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections[match.group(1)] = text[match.start() : end]
    return sections


def _section_text(sections: dict[str, str], path: tuple[str, ...]) -> str | None:
    if len(path) >= 2:
        parent = " ".join(path[:2])
        if parent in sections:
            return sections[parent]
    name = " ".join(path)
    return sections.get(name)


def test_commands_doc_covers_every_command_and_visible_option() -> None:
    text = COMMANDS_DOC.read_text(encoding="utf-8")
    sections = _documented_sections(text)

    commands = _walk_parser(cli.build_parser())
    self_commands = _walk_parser(install_cli.build_fixed_parser(prog="slimemold self"), ("self",))
    self_fixed = self_commands.pop(("self",))
    commands.update(self_commands)

    missing_commands: list[str] = []
    missing_options: list[str] = []
    for path, options in sorted(commands.items()):
        body = _section_text(sections, path)
        if body is None or (
            len(path) >= 3
            and not re.search(rf"(?<![A-Za-z0-9_-]){re.escape(path[-1])}(?![A-Za-z0-9_-])", body)
        ):
            missing_commands.append(" ".join(path))
            continue
        expected = options | (self_fixed if path[0] == "self" else set())
        if path[0] == "self":
            body = sections.get("self", "") + "\n" + body
        for option in sorted(expected):
            if not re.search(rf"(?<![A-Za-z0-9_-]){re.escape(option)}(?![A-Za-z0-9_-])", body):
                missing_options.append(f"{' '.join(path)}: {option}")

    assert not missing_commands, f"Missing commands in commands.md: {missing_commands}"
    assert not missing_options, f"Missing options in commands.md: {missing_options}"
