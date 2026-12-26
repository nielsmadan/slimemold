from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAP_PATH = Path(__file__).with_name("layout_map.json")
SHIM_MARKER = "# thin compatibility shim; canonical module lives in a workflow package"

SHIM_BODIES: dict[str, str] = {
    "antigravity_exit_hook": """from slimemold.adapters.antigravity.antigravity_exit_hook import main

__all__ = ["main"]

if __name__ == "__main__":
    main()
""",
    "antigravity_hook": """from slimemold.adapters.antigravity.antigravity_hook import main

__all__ = ["main"]

if __name__ == "__main__":
    main()
""",
    "antigravity_launch": """from slimemold.adapters.antigravity.antigravity_launch import (
    args_digest,
    exec_antigravity,
    invocation,
    origin_handoff,
    prepare_antigravity,
)

__all__ = [
    "args_digest",
    "exec_antigravity",
    "invocation",
    "origin_handoff",
    "prepare_antigravity",
]
""",
    "claude_host": """import sys

from slimemold.adapters.claude.claude_host import IO_ERRORS, launch

__all__ = ["IO_ERRORS", "launch"]

if __name__ == "__main__":
    try:
        sys.exit(launch(sys.argv[1:]))
    except IO_ERRORS as error:
        sys.exit(f"slimemold Claude adapter: {error}")
""",
    "codex_host": """import sys

from slimemold.adapters.codex.codex_host import HOOK_TRUST, IO_ERRORS, main

__all__ = ["HOOK_TRUST", "IO_ERRORS", "main"]

if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except IO_ERRORS as error:
        sys.exit(f"slimemold Codex adapter: {error}")
""",
    "codex_tool": """from slimemold.adapters.codex.codex_tool import main

__all__ = ["main"]

if __name__ == "__main__":
    main()
""",
    "fork_pane": """import os
import sys
from pathlib import Path

from slimemold.sessions.fork_pane import main

__all__ = ["main"]

if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]), os.environ)
    except (IndexError, ValueError, OSError, RecursionError) as error:
        sys.exit(f"slimemold fork: {error}")
""",
    "launch": """import os
import sqlite3
import subprocess
import sys

from slimemold.config.service_policy import service_home
from slimemold.sessions.launch import main

__all__ = ["main"]

if __name__ == "__main__":
    try:
        main(sys.argv[1:], os.environ, service_home())
    except (ValueError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f"slimemold launch: {error}")
""",
    "launch_records": """from slimemold.runtime.launch_records import main

__all__ = ["main"]

if __name__ == "__main__":
    main()
""",
    "launcher": """from slimemold.sessions.launcher import (
    LaunchPlan,
    StartHeld,
    check_start,
    plan_launch,
    prepare_launch,
    runtime_python,
)

__all__ = [
    "LaunchPlan",
    "StartHeld",
    "check_start",
    "plan_launch",
    "prepare_launch",
    "runtime_python",
]
""",
    "leftover_alerts": """import json
import sys
import time
from pathlib import Path

from slimemold.sessions.leftover_inventory import inspect

__all__ = ["inspect"]

if __name__ == "__main__":
    directory, store, scratch_dir = map(Path, sys.argv[1:])
    print(json.dumps(inspect(directory, store, int(time.time()), scratch_dir=scratch_dir)))
""",
    "pi_confirm": """from slimemold.adapters.pi.pi_confirm import main

__all__ = ["main"]

if __name__ == "__main__":
    main()
""",
    "pi_shutdown": """from slimemold.adapters.pi.pi_shutdown import main

__all__ = ["main"]

if __name__ == "__main__":
    main()
""",
}

PUBLIC_WRAPPER_FIXTURES: dict[str, frozenset[str]] = {
    "tests/fixtures/launcher_wrapper.py": frozenset({"launcher"}),
    "tests/fixtures/antigravity_consumer.py": frozenset({"antigravity_launch", "launcher"}),
}

TEXT_REPLACEMENTS: dict[str, tuple[tuple[str, str], ...]] = {
    ".gitattributes": (
        ("src/slimemold/_build.py export-subst", "src/slimemold/runtime/_build.py export-subst"),
    ),
    "src/slimemold/sessions/launch.py": (
        (
            "source = runtime / Path(__file__).relative_to(prefix)",
            'source = runtime / (Path(__file__).parents[1] / "launch.py").relative_to(prefix)',
        ),
        (
            "            launch.python,\n            Path(__file__),",
            '            launch.python,\n            Path(__file__).parents[1] / "launch.py",',
        ),
    ),
    "src/slimemold/sessions/launcher.py": (
        (
            'extension = Path(__file__).resolve().with_name("adapters") / "pi.ts"',
            'extension = Path(__file__).resolve().parents[1] / "adapters" / "pi.ts"',
        ),
    ),
    "tests/test_installation_independence.py": (
        ('"slimemold/alerts.py"', '"slimemold/diagnostics/alerts.py"'),
    ),
    "tests/runtime/test_build.py": (
        ("ROOT = Path(__file__).parent.parent", "ROOT = Path(__file__).resolve().parents[2]"),
        (
            'module = repo / "src/slimemold/_build.py"',
            'module = repo / "src/slimemold/runtime/_build.py"',
        ),
    ),
    "tests/spores/test_attempt_start.py": (
        (
            'Path(__file__).resolve().parents[1] / "src"',
            'Path(__file__).resolve().parents[2] / "src"',
        ),
    ),
    "tests/diagnostics/test_digest_standing.py": (
        ('Path(__file__).parents[1] / "README.md"', 'Path(__file__).parents[2] / "README.md"'),
    ),
    "tests/sessions/test_launch.py": (
        (
            "ROOT = Path(__file__).resolve().parents[1]",
            "ROOT = Path(__file__).resolve().parents[2]",
        ),
        (
            'Path(__file__).resolve().parent.parent / "README.md"',
            'Path(__file__).resolve().parents[2] / "README.md"',
        ),
        (
            'assert str(launcher.__file__) in line["reason"]',
            'assert str(Path(launcher.__file__).parents[1] / "launch.py") in line["reason"]',
        ),
    ),
    "tests/fixtures/launch_fixture.py": (
        ('package / "service_policy.py"', 'package / "config/service_policy.py"'),
    ),
    "tests/sessions/test_launcher.py": (
        (
            "SOURCE = Path(launcher.__file__).resolve().parents[1]",
            "SOURCE = Path(launcher.__file__).resolve().parents[2]",
        ),
        (
            '    source = package / "launcher.py"\n    source.touch()',
            '    source = package / "sessions/launcher.py"\n    source.parent.mkdir(parents=True)\n    source.touch()',
        ),
    ),
    "tests/adapters/pi/test_pi_spore.py": (
        (
            'Path(__file__).resolve().parents[1] / "src/slimemold/adapters/pi.ts"',
            'Path(__file__).resolve().parents[3] / "src/slimemold/adapters/pi.ts"',
        ),
    ),
    "tests/adapters/test_lifecycle_recovery.py": (
        ("str(Path(__file__).with_name(name))", 'str(Path(__file__).with_name("pi") / name)'),
    ),
    "tests/adapters/pi/pi-adapter.test.mjs": (
        ("'../src/slimemold/adapters/pi.ts'", "'../../../src/slimemold/adapters/pi.ts'"),
    ),
    "tests/providers/test_provider_apply.py": (
        ('("sync", "provider_record")', '("config.sync", "providers.provider_record")'),
    ),
    "tests/adapters/pi/pi-join.test.mjs": (
        ("'../src/slimemold/adapters/pi.ts'", "'../../../src/slimemold/adapters/pi.ts'"),
    ),
}

MONKEYPATCH_RE = re.compile(r"^slimemold\.([a-zA-Z0-9_]+)(\..+)$")
EMBEDDED_FROM_MOD_RE = re.compile(r"\bfrom slimemold\.([a-zA-Z0-9_]+) import\b")
EMBEDDED_FROM_TOP_RE = re.compile(r"^(\s*)from slimemold import ([^;\n]+)(;.*)?$")
SKIP_EMBEDDED_FILES = frozenset({"tests/test_kept_entrypoints.py", "tests/test_layout_rules.py"})
FLAT_MODULE_PARTS = 2


@dataclass(frozen=True)
class RewriteContext:
    src_map: dict[str, str]
    test_mod_map: dict[str, str]
    in_tests: bool
    keep_top_level: frozenset[str]


@dataclass(frozen=True)
class LayoutMap:
    folders: tuple[str, ...]
    adapter_subfolders: tuple[str, ...]
    entry_points: frozenset[str]
    kept_shims: dict[str, str]
    src_modules: dict[str, str]
    src_prefix_rules: tuple[tuple[str, str], ...]
    test_files: dict[str, str]
    test_prefix_rules: tuple[tuple[str, str], ...]
    root_tests: frozenset[str]

    def resolve_src(self, stem: str) -> str | None:
        if stem in self.src_modules:
            return self.src_modules[stem]
        for prefix, target_pkg in self.src_prefix_rules:
            if stem.startswith(prefix):
                return f"{target_pkg}.{stem}"
        return None

    def resolve_test(self, filename: str) -> str | None:
        if filename in self.test_files:
            return self.test_files[filename]
        for prefix, target_folder in self.test_prefix_rules:
            if filename.startswith(prefix):
                return f"{target_folder}/{filename}"
        return None


def load_layout_map(path: Path = MAP_PATH) -> LayoutMap:
    raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return LayoutMap(
        folders=tuple(raw["folders"]),
        adapter_subfolders=tuple(raw["adapter_subfolders"]),
        entry_points=frozenset(raw["entry_points"]),
        kept_shims=dict(raw["kept_shims"]),
        src_modules=dict(raw["src_modules"]),
        src_prefix_rules=tuple((a, b) for a, b in raw["src_prefix_rules"]),
        test_files=dict(raw["test_files"]),
        test_prefix_rules=tuple((a, b) for a, b in raw["test_prefix_rules"]),
        root_tests=frozenset(raw["root_tests"]),
    )


def shim_content(name: str) -> str:
    return f"{SHIM_MARKER}\n{SHIM_BODIES[name]}"


def is_generated_shim(path: Path) -> bool:
    if not path.is_file():
        return False
    first = path.read_text(encoding="utf-8").splitlines()[:1]
    return first == [SHIM_MARKER]


def is_git_tracked(repo: Path, rel: Path) -> bool:
    result = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--error-unmatch", str(rel)],
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def move_file(repo: Path, src: Path, dst: Path, *, use_git: bool, apply: bool) -> None:
    src_rel = src.relative_to(repo)
    dst_rel = dst.relative_to(repo)
    print(f"move  {src_rel} -> {dst_rel}")
    if not apply:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if use_git and is_git_tracked(repo, src_rel):
        subprocess.run(
            ["git", "-C", str(repo), "mv", str(src_rel), str(dst_rel)],
            check=True,
        )
    else:
        shutil.move(str(src), str(dst))


def ensure_packages(repo: Path, layout: LayoutMap, *, apply: bool) -> list[Path]:
    created: list[Path] = []
    pkg_dirs = [repo / "src/slimemold" / folder for folder in layout.folders]
    pkg_dirs.extend(repo / "src/slimemold/adapters" / sub for sub in layout.adapter_subfolders)
    pkg_dirs.append(repo / "tests/fixtures")
    pkg_dirs.extend(repo / "tests" / folder for folder in layout.folders)
    pkg_dirs.extend(repo / "tests/adapters" / sub for sub in layout.adapter_subfolders)
    for directory in pkg_dirs:
        init = directory / "__init__.py"
        if not init.exists():
            created.append(init)
            if apply:
                directory.mkdir(parents=True, exist_ok=True)
                init.write_text("", encoding="utf-8")
    return created


def discover_src_moves(
    repo: Path, layout: LayoutMap
) -> tuple[list[tuple[Path, Path]], dict[str, str]]:
    src_root = repo / "src/slimemold"
    moves: list[tuple[Path, Path]] = []
    resolved = dict(layout.src_modules)
    unknown: list[str] = []
    for path in sorted(src_root.glob("*.py")):
        stem = path.stem
        if stem in layout.entry_points:
            continue
        target = layout.resolve_src(stem)
        if target is None:
            unknown.append(path.name)
            continue
        resolved[stem] = target
        dst = src_root / (target.replace(".", "/") + ".py")
        if stem in layout.kept_shims and is_generated_shim(path) and dst.exists():
            continue
        if dst.exists():
            raise RuntimeError(f"destination already exists for {path.name}: {dst}")
        moves.append((path, dst))
    if unknown:
        raise RuntimeError(
            "unmapped flat src modules (add to scripts/layout_map.json): " + ", ".join(unknown)
        )
    return moves, resolved


def discover_test_moves(
    repo: Path, layout: LayoutMap
) -> tuple[list[tuple[Path, Path]], dict[str, str]]:
    tests_root = repo / "tests"
    moves: list[tuple[Path, Path]] = []
    test_module_map: dict[str, str] = {}
    for name, rel_target in layout.test_files.items():
        if name.endswith(".py"):
            test_module_map[Path(name).stem] = rel_target[:-3].replace("/", ".")
    unknown: list[str] = []
    for path in sorted(tests_root.iterdir()):
        if not path.is_file() or path.name in layout.root_tests:
            continue
        resolved_target = layout.resolve_test(path.name)
        if resolved_target is None:
            unknown.append(path.name)
            continue
        if path.suffix == ".py":
            test_module_map[path.stem] = resolved_target[:-3].replace("/", ".")
        dst = tests_root / resolved_target
        if dst.exists():
            raise RuntimeError(f"destination already exists for {path.name}: {dst}")
        moves.append((path, dst))
    if unknown:
        raise RuntimeError(
            "unmapped flat test files (add to scripts/layout_map.json): " + ", ".join(unknown)
        )
    return moves, test_module_map


def _format_alias(alias: ast.alias) -> str:
    return f"{alias.name} as {alias.asname}" if alias.asname else alias.name


def _trailing_comment(lines: list[str], lineno: int, end_lineno: int) -> str:
    last_line = lines[end_lineno - 1]
    if "#" not in last_line:
        return ""
    comment = last_line[last_line.index("#") :]
    return f"  {comment}" if lineno == end_lineno else ""


def _rewrite_relative_import_from(
    node: ast.ImportFrom,
    indent: str,
    comment: str,
    ctx: RewriteContext,
) -> str | None:
    if node.module is None:
        grouped: dict[str, list[ast.alias]] = defaultdict(list)
        changed = False
        for alias in node.names:
            if alias.name in ctx.src_map:
                parent = "slimemold." + ctx.src_map[alias.name].rsplit(".", 1)[0]
                grouped[parent].append(alias)
                changed = True
            else:
                grouped["."].append(alias)
        if not changed:
            return None
        return "\n".join(
            f"{indent}from {mod_path} import {', '.join(_format_alias(a) for a in aliases)}{comment}"
            for mod_path, aliases in grouped.items()
        )
    if "." not in node.module and node.module in ctx.src_map:
        names = ", ".join(_format_alias(a) for a in node.names)
        return f"{indent}from slimemold.{ctx.src_map[node.module]} import {names}{comment}"
    return None


def _rewrite_import_from(
    node: ast.ImportFrom,
    indent: str,
    comment: str,
    ctx: RewriteContext,
) -> str | None:
    if node.level == 1 and not ctx.in_tests:
        return _rewrite_relative_import_from(node, indent, comment, ctx)
    if node.level != 0 or node.module is None:
        return None

    result: str | None = None
    if node.module == "slimemold":
        grouped: dict[str, list[ast.alias]] = defaultdict(list)
        changed = False
        for alias in node.names:
            if alias.name in ctx.keep_top_level or alias.name not in ctx.src_map:
                grouped["slimemold"].append(alias)
            else:
                parent = "slimemold." + ctx.src_map[alias.name].rsplit(".", 1)[0]
                grouped[parent].append(alias)
                changed = True
        if changed:
            result = "\n".join(
                f"{indent}from {mod_path} import {', '.join(_format_alias(a) for a in aliases)}{comment}"
                for mod_path, aliases in grouped.items()
            )
    elif node.module.startswith("slimemold."):
        parts = node.module.split(".")
        first = parts[1]
        if (
            len(parts) == FLAT_MODULE_PARTS
            and first in ctx.src_map
            and first not in ctx.keep_top_level
        ):
            names = ", ".join(_format_alias(a) for a in node.names)
            result = f"{indent}from slimemold.{ctx.src_map[first]} import {names}{comment}"
    elif ctx.in_tests and "." not in node.module and node.module in ctx.test_mod_map:
        names = ", ".join(_format_alias(a) for a in node.names)
        result = f"{indent}from {ctx.test_mod_map[node.module]} import {names}{comment}"
    return result


def _rewrite_import(
    node: ast.Import,
    indent: str,
    comment: str,
    rel_posix: str,
    ctx: RewriteContext,
) -> str | None:
    emitted: list[str] = []
    changed = False
    for alias in node.names:
        if alias.name.startswith("slimemold."):
            parts = alias.name.split(".")
            first = parts[1]
            if (
                len(parts) == FLAT_MODULE_PARTS
                and first in ctx.src_map
                and first not in ctx.keep_top_level
            ):
                if alias.asname is None:
                    raise RuntimeError(
                        f"{rel_posix}:{node.lineno}: bare `import {alias.name}` cannot be safely "
                        f"rewritten without an alias; change it to "
                        f"`from slimemold.{ctx.src_map[first].rsplit('.', 1)[0]} import {first}`"
                    )
                emitted.append(
                    f"{indent}import slimemold.{ctx.src_map[first]} as {alias.asname}{comment}"
                )
                changed = True
                continue
        if ctx.in_tests and "." not in alias.name and alias.name in ctx.test_mod_map:
            target = ctx.test_mod_map[alias.name]
            parent, leaf = target.rsplit(".", 1)
            as_part = f" as {alias.asname}" if alias.asname else ""
            emitted.append(f"{indent}from {parent} import {leaf}{as_part}{comment}")
            changed = True
            continue
        emitted.append(f"{indent}import {_format_alias(alias)}{comment}")
    return "\n".join(emitted) if changed else None


def _offset_of(lines: list[str], lineno: int, col: int) -> int:
    return sum(len(line) for line in lines[: lineno - 1]) + col


def _rewrite_embedded_imports(snippet: str, ctx: RewriteContext) -> str | None:
    if "from slimemold" not in snippet:
        return None
    updated = EMBEDDED_FROM_MOD_RE.sub(
        lambda m: (
            f"from slimemold.{ctx.src_map[m.group(1)]} import"
            if m.group(1) in ctx.src_map and m.group(1) not in ctx.keep_top_level
            else m.group(0)
        ),
        snippet,
    )
    out_lines: list[str] = []
    for line in updated.splitlines(keepends=True):
        ending = "\n" if line.endswith("\n") else ""
        stripped = line[:-1] if ending else line
        match = EMBEDDED_FROM_TOP_RE.match(stripped)
        if match is None:
            out_lines.append(line)
            continue
        indent, names_part, tail = match.groups()
        tail = tail or ""
        grouped: dict[str, list[str]] = defaultdict(list)
        changed = False
        for item in (part.strip() for part in names_part.split(",")):
            if not item:
                continue
            mod_name = item.split()[0]
            if mod_name in ctx.src_map and mod_name not in ctx.keep_top_level:
                parent = "slimemold." + ctx.src_map[mod_name].rsplit(".", 1)[0]
                grouped[parent].append(item)
                changed = True
            else:
                grouped["slimemold"].append(item)
        if not changed:
            out_lines.append(line)
            continue
        emitted = [
            f"{indent}from {pkg} import {', '.join(items)}" for pkg, items in grouped.items()
        ]
        emitted[-1] += tail
        out_lines.append("\n".join(emitted) + ending)
    result = "".join(out_lines)
    return result if result != snippet else None


def _rewrite_test_string(
    snippet: str, value: str, rel_posix: str, ctx: RewriteContext
) -> str | None:
    match = MONKEYPATCH_RE.match(value)
    if match is not None:
        mod = match.group(1)
        if mod in ctx.src_map and mod not in ctx.keep_top_level:
            old_prefix = f"slimemold.{mod}"
            new_prefix = f"slimemold.{ctx.src_map[mod]}"
            if old_prefix in snippet:
                return snippet.replace(old_prefix, new_prefix, 1)
    if rel_posix not in SKIP_EMBEDDED_FILES:
        return _rewrite_embedded_imports(snippet, ctx)
    return None


def rewrite_python_file(
    path: Path,
    rel_posix: str,
    *,
    src_map: dict[str, str],
    test_mod_map: dict[str, str],
    in_tests: bool,
) -> str:
    original = path.read_text(encoding="utf-8")
    tree = ast.parse(original)
    raw_lines = original.splitlines(keepends=True)
    plain_lines = original.splitlines()
    ctx = RewriteContext(
        src_map=src_map,
        test_mod_map=test_mod_map,
        in_tests=in_tests,
        keep_top_level=PUBLIC_WRAPPER_FIXTURES.get(rel_posix, frozenset()),
    )

    edits: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)) and node.end_lineno is not None:
            end_lineno = node.end_lineno
            indent = plain_lines[node.lineno - 1][: node.col_offset]
            comment = _trailing_comment(plain_lines, node.lineno, end_lineno)
            if isinstance(node, ast.ImportFrom):
                replacement = _rewrite_import_from(node, indent, comment, ctx)
            else:
                replacement = _rewrite_import(node, indent, comment, rel_posix, ctx)
            if replacement is not None:
                start = _offset_of(raw_lines, node.lineno, 0)
                end = _offset_of(raw_lines, end_lineno, len(plain_lines[end_lineno - 1]))
                edits.append((start, end, replacement))
        elif (
            ctx.in_tests
            and isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.end_lineno is not None
            and node.end_col_offset is not None
        ):
            start = _offset_of(raw_lines, node.lineno, node.col_offset)
            end = _offset_of(raw_lines, node.end_lineno, node.end_col_offset)
            replaced = _rewrite_test_string(original[start:end], node.value, rel_posix, ctx)
            if replaced is not None:
                edits.append((start, end, replaced))

    if not edits:
        return original

    edits.sort(key=lambda item: item[0], reverse=True)
    updated = original
    for start, end, replacement in edits:
        updated = updated[:start] + replacement + updated[end:]
    return updated


def apply_text_replacements(repo: Path, *, apply: bool) -> list[Path]:
    changed: list[Path] = []
    for rel_str, pairs in TEXT_REPLACEMENTS.items():
        path = repo / rel_str
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        updated = text
        for old, new in pairs:
            if old in updated:
                updated = updated.replace(old, new)
        if updated != text:
            changed.append(path)
            print(f"patch {rel_str}")
            if apply:
                path.write_text(updated, encoding="utf-8")
    tests_root = repo / "tests"
    for path in sorted(tests_root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        depth = len(path.relative_to(tests_root).parts) - 1
        if depth < 1:
            continue
        text = path.read_text(encoding="utf-8")
        updated = text.replace(
            'Path(__file__).with_name("fixtures")',
            f'Path(__file__).parents[{depth}] / "fixtures"',
        ).replace(
            'Path(__file__).resolve().with_name("fixtures")',
            f'Path(__file__).resolve().parents[{depth}] / "fixtures"',
        )
        if updated != text:
            if path not in changed:
                changed.append(path)
            print(f"patch {path.relative_to(repo).as_posix()}")
            if apply:
                path.write_text(updated, encoding="utf-8")
    return changed


def write_shims(repo: Path, layout: LayoutMap, *, apply: bool) -> list[Path]:
    written: list[Path] = []
    for name in sorted(layout.kept_shims):
        path = repo / "src/slimemold" / f"{name}.py"
        expected = shim_content(name)
        if not path.exists() or path.read_text(encoding="utf-8") != expected:
            written.append(path)
            print(f"shim  src/slimemold/{name}.py -> slimemold.{layout.kept_shims[name]}")
            if apply:
                path.write_text(expected, encoding="utf-8")
    return written


@dataclass(frozen=True)
class RunOptions:
    apply: bool = False
    use_git: bool = True
    fmt: bool = False
    rewrite_only: bool = False


def _discover_placed_modules(repo: Path, layout: LayoutMap) -> dict[str, str]:
    found = dict(layout.src_modules)
    src_root = repo / "src/slimemold"
    for folder in layout.folders:
        base = src_root / folder
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if path.name == "__init__.py" or "__pycache__" in path.parts:
                continue
            rel = path.relative_to(src_root).with_suffix("")
            found.setdefault(path.stem, ".".join(rel.parts))
    return found


def run_migration(repo: Path, layout: LayoutMap, options: RunOptions) -> None:
    if options.rewrite_only:
        src_moves: list[tuple[Path, Path]] = []
        test_moves: list[tuple[Path, Path]] = []
        src_map = _discover_placed_modules(repo, layout)
        test_mod_map = {
            Path(name).stem: rel_target[:-3].replace("/", ".")
            for name, rel_target in layout.test_files.items()
            if name.endswith(".py")
        }
    else:
        src_moves, src_map = discover_src_moves(repo, layout)
        test_moves, test_mod_map = discover_test_moves(repo, layout)
        ensure_packages(repo, layout, apply=options.apply)
        for src, dst in src_moves:
            move_file(repo, src, dst, use_git=options.use_git, apply=options.apply)
        for src, dst in test_moves:
            move_file(repo, src, dst, use_git=options.use_git, apply=options.apply)
        write_shims(repo, layout, apply=options.apply)

    if not options.apply:
        print(
            f"dry-run: {len(src_moves)} src moves, {len(test_moves)} test moves, "
            f"{len(layout.kept_shims)} kept shims"
        )
        return

    shim_paths = {repo / "src/slimemold" / f"{name}.py" for name in layout.kept_shims}
    rewritten = 0
    for base, in_tests in ((repo / "src/slimemold", False), (repo / "tests", True)):
        for path in sorted(base.rglob("*.py")):
            if path in shim_paths:
                continue
            rel_posix = path.relative_to(repo).as_posix()
            updated = rewrite_python_file(
                path, rel_posix, src_map=src_map, test_mod_map=test_mod_map, in_tests=in_tests
            )
            if updated != path.read_text(encoding="utf-8"):
                path.write_text(updated, encoding="utf-8")
                rewritten += 1

    patched = apply_text_replacements(repo, apply=True)
    print(
        f"applied: {len(src_moves)} src moves, {len(test_moves)} test moves, "
        f"{rewritten} python files rewritten, {len(patched)} path files patched"
    )
    if options.fmt:
        subprocess.run(
            ["uv", "run", "--locked", "ruff", "check", "--select", "I", "--fix", "src", "tests"],
            cwd=repo,
            check=True,
        )
        subprocess.run(
            ["uv", "run", "--locked", "ruff", "format", "src", "tests"],
            cwd=repo,
            check=True,
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Move flat slimemold modules/tests into workflow folders and rewrite imports."
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root to migrate (default: parent of scripts/).",
    )
    parser.add_argument(
        "--map",
        type=Path,
        default=MAP_PATH,
        help="Path to layout_map.json.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Perform moves and rewrites (default is dry-run).",
    )
    parser.add_argument(
        "--no-git",
        action="store_true",
        help="Use filesystem moves instead of git mv.",
    )
    parser.add_argument(
        "--format",
        action="store_true",
        help="Run ruff import sort and format after applying.",
    )
    parser.add_argument(
        "--rewrite-only",
        action="store_true",
        help="Only rewrite imports and path references without moving files.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    layout = load_layout_map(args.map)
    run_migration(
        args.repo.resolve(),
        layout,
        RunOptions(
            apply=args.apply,
            use_git=not args.no_git,
            fmt=args.format,
            rewrite_only=args.rewrite_only,
        ),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
