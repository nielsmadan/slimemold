import ast
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "slimemold"
TESTS = ROOT / "tests"
MAP_PATH = ROOT / "scripts" / "layout_map.json"


def _load_map() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(MAP_PATH.read_text(encoding="utf-8"))
    return data


def _module_name(path: Path) -> str:
    rel = path.relative_to(SRC)
    parts = list(rel.parts)
    parts[-1] = rel.stem
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _is_package_or_module(dotted: str) -> bool:
    rel = dotted.replace(".", "/")
    return (SRC / f"{rel}.py").is_file() or (SRC / rel / "__init__.py").is_file()


def _expand_from_base(base: str, aliases: list[ast.alias]) -> set[str]:
    if not base:
        return {alias.name for alias in aliases}
    base_dir = SRC / base.replace(".", "/")
    if (base_dir / "__init__.py").is_file():
        return {
            f"{base}.{alias.name}" if _is_package_or_module(f"{base}.{alias.name}") else base
            for alias in aliases
        }
    return {base}


def _import_from_targets(node: ast.ImportFrom, pkg_parts: list[str]) -> set[str]:
    if node.level > 0:
        anchor = pkg_parts[: len(pkg_parts) - (node.level - 1)]
        base = ".".join([*anchor, node.module]) if node.module else ".".join(anchor)
        return _expand_from_base(base, node.names)
    if node.module == "slimemold":
        return {alias.name for alias in node.names}
    if not (node.module and node.module.startswith("slimemold.")):
        return set()
    return _expand_from_base(node.module.removeprefix("slimemold."), node.names)


def _internal_imports_from_source(source: str, current: str, *, is_init: bool = False) -> set[str]:
    tree = ast.parse(source)
    pkg_parts = current.split(".") if is_init else current.split(".")[:-1]
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.update(
                alias.name.removeprefix("slimemold.")
                for alias in node.names
                if alias.name.startswith("slimemold.")
            )
        elif isinstance(node, ast.ImportFrom):
            targets.update(_import_from_targets(node, pkg_parts))
    targets.discard(current)
    return targets


def _canonical_module(target: str) -> str | None:
    parts = target.split(".")
    for length in range(len(parts), 0, -1):
        prefix = ".".join(parts[:length])
        if _is_package_or_module(prefix):
            return prefix
    return None


def _harness_of(module: str, adapter_subs: set[str]) -> str | None:
    parts = module.split(".")
    if len(parts) >= 2 and parts[0] == "adapters" and parts[1] in adapter_subs:
        return parts[1]
    return None


def _check_module_edges(
    current: str,
    targets: set[str],
    layout: dict[str, Any],
    used_exceptions: set[tuple[str, str]],
) -> tuple[list[str], list[str], list[str]]:
    allowed_deps: dict[str, set[str]] = {k: set(v) for k, v in layout["allowed_deps"].items()}
    allowed_folders = set(layout["folders"])
    kept_shims = set(layout["kept_shims"])
    entry_points = set(layout["entry_points"])
    adapter_subs = set(layout["adapter_subfolders"])
    allowed_exceptions = {(a, b) for a, b in layout["allowed_exceptions"]}

    src_folder = current.split(".", maxsplit=1)[0]
    src_harness = _harness_of(current, adapter_subs)
    shim_imports: list[str] = []
    cross_harness: list[str] = []
    disallowed: list[str] = []

    for raw_target in sorted(targets):
        target = _canonical_module(raw_target)
        if target is None:
            continue
        if "." not in target:
            if target in kept_shims:
                shim_imports.append(f"{current} -> slimemold.{target}")
            elif target in allowed_folders:
                if target != src_folder and target not in allowed_deps[src_folder]:
                    disallowed.append(f"{current} -> {target} ({src_folder} -> {target})")
            elif target not in entry_points:
                disallowed.append(f"{current} -> slimemold.{target}")
            continue
        dst_folder = target.split(".", maxsplit=1)[0]
        if dst_folder == src_folder:
            dst_harness = _harness_of(target, adapter_subs)
            if src_harness and dst_harness and src_harness != dst_harness:
                cross_harness.append(f"{current} -> {target}")
            continue
        if dst_folder in allowed_deps[src_folder]:
            continue
        pair = (current, target)
        if pair in allowed_exceptions:
            used_exceptions.add(pair)
        else:
            disallowed.append(f"{current} -> {target} ({src_folder} -> {dst_folder})")
    return shim_imports, cross_harness, disallowed


def test_allowed_dependency_graph_is_acyclic() -> None:
    allowed: dict[str, list[str]] = _load_map()["allowed_deps"]
    state: dict[str, int] = {}

    def visit(node: str, trail: list[str]) -> None:
        if node in state:
            assert state[node] != 1, f"dependency cycle: {' -> '.join([*trail, node])}"
            return
        state[node] = 1
        for dep in allowed[node]:
            assert dep in allowed, f"unknown folder in allowed_deps: {dep}"
            visit(dep, [*trail, node])
        state[node] = 2

    for folder in allowed:
        visit(folder, [])


def test_src_modules_live_inside_workflow_folders() -> None:
    layout = _load_map()
    allowed_folders = set(layout["folders"])
    allowed_top_py = set(layout["entry_points"]) | set(layout["kept_shims"])
    allowed_adapter_subs = set(layout["adapter_subfolders"])

    stray_files = [
        p.name
        for p in sorted(SRC.iterdir())
        if p.is_file() and (p.suffix != ".py" or p.stem not in allowed_top_py)
    ]
    assert not stray_files, f"unexpected files directly in src/slimemold/: {stray_files}"

    stray_dirs = [
        p.name
        for p in sorted(SRC.iterdir())
        if p.is_dir() and p.name != "__pycache__" and p.name not in allowed_folders
    ]
    assert not stray_dirs, f"unexpected directories in src/slimemold/: {stray_dirs}"

    adapters_dir = SRC / "adapters"
    stray_adapter_dirs = [
        p.name
        for p in sorted(adapters_dir.iterdir())
        if p.is_dir() and p.name != "__pycache__" and p.name not in allowed_adapter_subs
    ]
    assert not stray_adapter_dirs, f"unexpected directories in adapters/: {stray_adapter_dirs}"


def test_tests_live_inside_matching_workflow_folders() -> None:
    layout = _load_map()
    allowed_dirs = set(layout["folders"]) | {"fixtures"}
    allowed_root = set(layout["root_tests"])

    stray_files = [
        p.name for p in sorted(TESTS.iterdir()) if p.is_file() and p.name not in allowed_root
    ]
    assert not stray_files, f"unexpected files directly in tests/: {stray_files}"

    stray_dirs = [
        p.name
        for p in sorted(TESTS.iterdir())
        if p.is_dir() and p.name != "__pycache__" and p.name not in allowed_dirs
    ]
    assert not stray_dirs, f"unexpected directories in tests/: {stray_dirs}"


def test_imports_follow_workflow_direction_rules() -> None:
    layout = _load_map()
    allowed_exceptions = {(a, b) for a, b in layout["allowed_exceptions"]}

    shim_imports: list[str] = []
    cross_harness: list[str] = []
    disallowed: list[str] = []
    used_exceptions: set[tuple[str, str]] = set()

    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        if path == SRC / "__init__.py":
            continue
        current = _module_name(path)
        if not current or ("." not in current and path.name != "__init__.py"):
            continue
        targets = _internal_imports_from_source(
            path.read_text(encoding="utf-8"), current, is_init=path.name == "__init__.py"
        )
        shims, harnesses, bad = _check_module_edges(current, targets, layout, used_exceptions)
        shim_imports.extend(shims)
        cross_harness.extend(harnesses)
        disallowed.extend(bad)

    assert not shim_imports, "internal modules must not import top-level shims:\n" + "\n".join(
        shim_imports
    )
    assert not cross_harness, "harness adapters must not import sibling harnesses:\n" + "\n".join(
        cross_harness
    )
    assert not disallowed, "disallowed cross-folder imports:\n" + "\n".join(disallowed)

    stale = sorted(allowed_exceptions - used_exceptions)
    assert not stale, "remove stale entries from allowed_exceptions:\n" + "\n".join(
        f"{a} -> {b}" for a, b in stale
    )


def test_boundary_checker_rejects_package_and_relative_violations() -> None:
    layout = _load_map()
    for current, snippet, is_init in (
        ("runtime.store", "from ..reviews import poll\n", False),
        ("runtime", "from ..reviews import poll\n", True),
        ("runtime.store", "from slimemold import reviews\n", False),
        ("runtime.store", "import slimemold.reviews\n", False),
    ):
        targets = _internal_imports_from_source(snippet, current, is_init=is_init)
        _, _, bad = _check_module_edges(current, targets, layout, set())
        assert bad, f"expected violation for {current}: {snippet.strip()}"

    for current, snippet, is_init in (
        ("adapters.claude.claude_host", "from ..codex import codex_host\n", False),
        ("adapters.claude", "from .. import codex\n", True),
        ("adapters.claude.claude_host", "from slimemold.adapters import codex\n", False),
    ):
        targets = _internal_imports_from_source(snippet, current, is_init=is_init)
        _, harnesses, _ = _check_module_edges(current, targets, layout, set())
        assert harnesses, f"expected cross-harness violation for {current}: {snippet.strip()}"
