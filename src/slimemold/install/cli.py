import argparse
import json
import os
import signal
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from types import FrameType
from typing import NoReturn

from .model import (
    COMPLETE_MARKER,
    DEFAULT_GITHUB_API_URL,
    DEFAULT_GITHUB_URL,
    TOOL_NAME,
    CallerOperands,
    InstallError,
    InstallPaths,
    InstallSources,
    InterruptedAfterSwitch,
    UsageError,
    is_release_version,
    parse_caller_operands,
    validate_marker_name,
    validate_repo_slug,
)
from .ops import (
    InstallTarget,
    SwitchOptions,
    SwitchResult,
    activate_version,
    default_repo_slug,
    get_status,
    install_version,
    restore_version,
    rollback_version,
)


class _StrictArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise UsageError(message)


def build_fixed_parser(*, prog: str = "slimemold-install") -> argparse.ArgumentParser:
    parser = _StrictArgumentParser(
        prog=prog,
        allow_abbrev=False,
        description=(
            "Install, switch, restore, and roll back Slime Mold versions. "
            "Pass fixed site options before the command and caller operands after -- "
            "(install, restore, activate, and rollback also accept --keep=VERSION after -- "
            "to keep an installed version from being pruned)."
        ),
    )
    parser.add_argument(
        "--prefix",
        type=Path,
        help="installation prefix shorthand (--versions-dir PREFIX/tools/slimemold --bin-dir PREFIX/bin)",
    )
    parser.add_argument(
        "--versions-dir",
        type=Path,
        help="fixed directory holding version directories, current, previous, and deploy.log",
    )
    parser.add_argument(
        "--bin-dir",
        type=Path,
        help="fixed directory holding the slimemold command link",
    )
    parser.add_argument(
        "--python",
        type=Path,
        help="Python 3.13+ interpreter to create version virtualenvs",
    )
    parser.add_argument(
        "--build-requirements",
        type=Path,
        help="hash-pinned build requirements file for main-commit builds",
    )
    parser.add_argument(
        "--complete-marker",
        default=COMPLETE_MARKER,
        help=f"completion marker filename inside each version directory (default: {COMPLETE_MARKER})",
    )
    parser.add_argument(
        "--repo",
        help="GitHub owner/repo slug (default: from package metadata or pyproject.toml)",
    )
    parser.add_argument(
        "--github-url",
        default=DEFAULT_GITHUB_URL,
        help=f"GitHub web base URL (default: {DEFAULT_GITHUB_URL})",
    )
    parser.add_argument(
        "--github-api-url",
        default=DEFAULT_GITHUB_API_URL,
        help=f"GitHub API base URL (default: {DEFAULT_GITHUB_API_URL})",
    )
    parser.add_argument(
        "--git-url",
        help="git repository URL or absolute path for main commits (default: <github-url>/<repo>.git)",
    )
    parser.add_argument(
        "--build-find-links",
        type=Path,
        help="local wheel directory for offline main-commit builds (disables index)",
    )
    parser.add_argument(
        "--git",
        type=Path,
        help="explicit git executable (default: git in /usr/bin:/bin:/usr/sbin:/sbin)",
    )

    actions = parser.add_subparsers(dest="install_action", required=True)
    install = actions.add_parser(
        "install",
        allow_abbrev=False,
        help="install a release or verified main commit and switch current to it",
    )
    install.add_argument(
        "--main",
        action="store_true",
        help="treat the caller operand as a commit/ref on main (default: origin/main)",
    )

    restore = actions.add_parser(
        "restore",
        allow_abbrev=False,
        help="install a release or verified main commit without switching current",
    )
    restore.add_argument(
        "--main",
        action="store_true",
        help="treat the caller operand as a commit/ref on main (default: origin/main)",
    )

    actions.add_parser(
        "activate",
        allow_abbrev=False,
        help="switch offline to an already-installed version",
    )
    actions.add_parser(
        "rollback",
        allow_abbrev=False,
        help="switch offline back to the recorded previous version",
    )
    status = actions.add_parser(
        "status",
        allow_abbrev=False,
        help="show active, rollback, and installed versions",
    )
    status.add_argument(
        "--json",
        action="store_true",
        help="print machine-readable status JSON",
    )
    return parser


def _split_argv(argv: Sequence[str]) -> tuple[list[str], list[str], bool]:
    items = list(argv)
    if "--" in items:
        idx = items.index("--")
        return items[:idx], items[idx + 1 :], True
    return items, [], False


def _paths_from_args(args: argparse.Namespace) -> InstallPaths:
    marker = validate_marker_name(args.complete_marker)
    if args.prefix is not None:
        if args.versions_dir is not None or args.bin_dir is not None:
            raise UsageError("pass either --prefix or both --versions-dir and --bin-dir, not both")
        return InstallPaths.from_prefix(
            Path(args.prefix).expanduser().absolute(),
            complete_marker_name=marker,
        )
    if args.versions_dir is None or args.bin_dir is None:
        raise UsageError("pass --prefix or both --versions-dir and --bin-dir")
    return InstallPaths(
        versions_dir=Path(args.versions_dir).expanduser().absolute(),
        bin_dir=Path(args.bin_dir).expanduser().absolute(),
        complete_marker_name=marker,
    )


def _sources_from_args(args: argparse.Namespace, source_root: Path | None) -> InstallSources:
    repo = validate_repo_slug(args.repo) if args.repo else default_repo_slug(source_root)
    return InstallSources(
        repo=repo,
        github_url=args.github_url,
        github_api_url=args.github_api_url,
        git_url=args.git_url,
        build_requirements=args.build_requirements,
        build_find_links=args.build_find_links,
        python=args.python,
        git_binary=args.git,
    )


def _format_switch(result: SwitchResult) -> str:
    if not result.changed:
        return f"{TOOL_NAME} already at {result.version}"
    return f"{TOOL_NAME} now at {result.version} (was {result.previous or 'nothing'})"


def _resolve_install_target(operands: CallerOperands, *, force_main: bool) -> InstallTarget:
    if operands.target is None:
        return InstallTarget(main_ref="origin/main")
    if force_main:
        return InstallTarget(main_ref=operands.target)
    if is_release_version(operands.target):
        return InstallTarget(release_version=operands.target)
    return InstallTarget(main_ref=operands.target)


def _cmd_status(
    paths: InstallPaths,
    args: argparse.Namespace,
    _operands: CallerOperands,
    _root: Path | None,
) -> int:
    status = get_status(paths)
    if args.json:
        print(json.dumps(status.to_dict()))
    elif not status.current:
        print(f"{TOOL_NAME}: not deployed")
    else:
        suffix = f" (rollback to {status.previous})" if status.previous else ""
        print(f"{TOOL_NAME}: {status.current}{suffix}")
    return 0


def _cmd_install(
    paths: InstallPaths,
    args: argparse.Namespace,
    operands: CallerOperands,
    root: Path | None,
) -> int:
    target = _resolve_install_target(operands, force_main=bool(args.main))
    result = install_version(
        paths,
        target,
        _sources_from_args(args, root),
        SwitchOptions(pins=operands.pins, stderr=sys.stderr),
    )
    print(_format_switch(result))
    return 0


def _cmd_restore(
    paths: InstallPaths,
    args: argparse.Namespace,
    operands: CallerOperands,
    root: Path | None,
) -> int:
    target = _resolve_install_target(operands, force_main=bool(args.main))
    restored = restore_version(
        paths,
        target,
        _sources_from_args(args, root),
        SwitchOptions(pins=operands.pins, stderr=sys.stderr),
    )
    print(
        f"{TOOL_NAME} {restored.version} restored (current stays {restored.current or 'nothing'})"
    )
    return 0


def _cmd_activate(
    paths: InstallPaths,
    _args: argparse.Namespace,
    operands: CallerOperands,
    _root: Path | None,
) -> int:
    if operands.target is None:
        raise UsageError("activate requires an installed version name")
    result = activate_version(
        paths,
        operands.target,
        SwitchOptions(pins=operands.pins, stderr=sys.stderr),
    )
    print(_format_switch(result))
    return 0


def _cmd_rollback(
    paths: InstallPaths,
    _args: argparse.Namespace,
    operands: CallerOperands,
    _root: Path | None,
) -> int:
    result = rollback_version(
        paths,
        SwitchOptions(pins=operands.pins, stderr=sys.stderr),
    )
    print(_format_switch(result))
    return 0


_HANDLERS: dict[
    str, Callable[[InstallPaths, argparse.Namespace, CallerOperands, Path | None], int]
] = {
    "status": _cmd_status,
    "install": _cmd_install,
    "restore": _cmd_restore,
    "activate": _cmd_activate,
    "rollback": _cmd_rollback,
}


def _parse_cli(
    argv: Sequence[str], *, prog: str
) -> tuple[argparse.Namespace, CallerOperands] | int:
    fixed_argv, caller_argv, has_separator = _split_argv(argv)
    parser = build_fixed_parser(prog=prog)
    try:
        if has_separator:
            args = parser.parse_args(fixed_argv)
        else:
            args, caller_argv = parser.parse_known_args(fixed_argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 0
        return code
    force_main = bool(getattr(args, "main", False))
    operands = parse_caller_operands(args.install_action, caller_argv, force_main=force_main)
    return args, operands


def standalone_main(
    argv: Sequence[str] | None = None,
    *,
    source_root: Path | None = None,
    prog: str = "slimemold-install",
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    handled_signals = [signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        handled_signals.append(signal.SIGHUP)
    previous_handlers: dict[int, object] = {}
    previous_umask = os.umask(0o022)

    def _on_signal(_signum: int, _frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    try:
        for signum in handled_signals:
            previous_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, _on_signal)
    except ValueError:
        previous_handlers.clear()

    try:
        parsed = _parse_cli(raw_argv, prog=prog)
        if isinstance(parsed, int):
            return parsed
        args, operands = parsed
        paths = _paths_from_args(args)
        handler = _HANDLERS.get(args.install_action)
        if handler is None:
            raise UsageError(f"unknown action '{args.install_action}'")
        return handler(paths, args, operands, source_root)
    except UsageError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    except InstallError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 1
    except InterruptedAfterSwitch as exc:
        print(
            f"{prog}: interrupted after current was switched to {exc.active_version}",
            file=sys.stderr,
        )
        return 130
    except KeyboardInterrupt:
        print(f"{prog}: interrupted (current unchanged)", file=sys.stderr)
        return 130
    finally:
        os.umask(previous_umask)
        for sig, prev in previous_handlers.items():
            signal.signal(sig, prev)  # type: ignore[arg-type]
