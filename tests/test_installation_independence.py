import re
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src"
INSTALLATION_LITERALS = re.compile(
    r"(?<![a-z0-9])(?:niels(?:madan)?|quantumcraft(?:io|dev|review)?|enki|brigid|lu[-_]ban"
    r"|heimdall|(?:ac|bellhop|callboard|hooklinesinker|lightbooth|stagedoor)-lead|stagedoor)"
    r"(?![a-z0-9])|['\"]rollout['\"]|(?:/opt/(?:bin|rc|homebrew/bin)|~/fleet)(?![\w.-])",
    re.IGNORECASE,
)
ALLOWED_LINES = {
    "slimemold/alerts.py": {'SENDER = "stagedoor"'},
    "slimemold/poll_compat.py": {
        'EARLIER = "niels"',
        '"maintainer_head": "niels_head",',
        '"maintainer_rounds": "niels_rounds",',
        '"maintainer_involved": "niels",',
        '"maintainer_asked": "niels_asked",',
        '"maintainer_renewed": "niels_renewed",',
    },
}


def test_runtime_source_does_not_name_this_installation() -> None:
    files = sorted(p for p in SOURCE.rglob("*") if p.suffix in {".py", ".ts"} and p.is_file())
    assert files, f"no runtime source files under {SOURCE}"
    violations: list[str] = []
    for path in files:
        name = path.relative_to(SOURCE).as_posix()
        allowed = ALLOWED_LINES.get(name, set())
        violations.extend(
            f"src/{name}:{number}: {match.group()!r}"
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            if line.strip() not in allowed
            for match in INSTALLATION_LITERALS.finditer(line)
        )
    assert not violations, "Move installation-specific details to config:\n" + "\n".join(violations)
