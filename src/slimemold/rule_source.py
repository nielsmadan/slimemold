import os
import re
import subprocess
from pathlib import Path


def git(directory: Path, *args: str) -> bytes:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_TERMINAL_PROMPT": "0",
    }
    command = [
        "git",
        "--no-pager",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-C",
        str(directory),
        *args,
    ]
    try:
        return subprocess.run(
            command, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=True
        ).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"cannot read local definitions repository ({args[0]})") from exc


def repository(agents: Path) -> Path:
    return Path(os.fsdecode(git(agents, "rev-parse", "--show-toplevel").removesuffix(b"\n")))


def has_rules(agents: Path) -> bool:
    root = agents.resolve()
    root = next((p for p in (root, *root.parents) if (p / ".git").exists()), root)
    rules = root / "rules"
    return rules.is_dir() and not rules.is_symlink() and next(rules.iterdir(), None) is not None


def entries(raw: bytes) -> list[tuple[bytes, bytes, str, str]]:
    result = []
    for line in raw.split(b"\0")[:-1]:
        meta, name = line.split(b"\t", 1)
        mode, kind, oid = meta.split(b" ")
        result.append((mode, kind, oid.decode("ascii"), os.fsdecode(name)))
    return result


def read_rules(agents: Path, commit: str, accepted: set[str]) -> dict[str, bytes]:
    root = repository(agents)
    fmt = git(root, "rev-parse", "--show-object-format=storage").strip()
    width = {b"sha1": 40, b"sha256": 64}.get(fmt)
    if width is None or len(commit) != width or not re.fullmatch("[0-9a-f]+", commit):
        raise ValueError("rules commit must be a full hexadecimal object ID")
    if (
        git(root, "rev-parse", f"--disambiguate={commit}").splitlines() != [commit.encode()]
        or git(root, "cat-file", "-t", commit) != b"commit\n"
    ):
        raise ValueError(f"unknown or non-commit rules object: {commit}")
    tree = entries(git(root, "ls-tree", "-z", commit, "--", "rules"))
    if not tree:
        return {}
    mode, kind, oid, name = tree[0]
    if (mode, kind, name) != (b"040000", b"tree", "rules"):
        raise ValueError("rules: expected a directory")
    blobs = entries(git(root, "ls-tree", "-z", oid))
    for mode, kind, _, name in blobs:
        if name not in accepted or mode not in {b"100644", b"100755"} or kind != b"blob":
            raise ValueError(f"refused rules entry {name!r}: expected an accepted regular file")
    return {name: git(root, "cat-file", "blob", oid) for _, _, oid, name in blobs}
