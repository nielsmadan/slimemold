import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

NAME = "slimemold-worker"
TEMPORARY = (Path("/private/tmp"), Path("/private/var/folders"))
CONTAINER_FOLDERS = {
    "home": (
        ".colima",
        ".docker",
        ".lima",
        ".orbstack",
        ".rd",
        "Library/Application Support/rancher-desktop",
        "Library/Containers/com.docker.docker",
    ),
    "config": ("colima",),
    "data": ("containers",),
}
CONTAINER_SOCKETS = (
    r"/(\.?colima|\.?lima|_lima|\.docker|\.orbstack|\.rd|com\.docker\.docker)/",
    r"/(docker|containerd|buildkitd|podman)[^/]*\.sock$",
)
# A browser daemon that listens there runs any program a caller names.
BROWSER_SOCKETS = r"/\.?agent-browser/"
TMUX_FOLDER = r"^/private/tmp/tmux-[0-9]+"
BELLHOP_FOLDER = r"^/private/tmp/bellhop-[0-9]+"
# <pid>.json and <pid>.<hash>.key, which appears as <pid>.<hash>.key.tmp.<hex> first.
REGISTERED = r"[0-9]+\.([^/]*\.)?(json|key)(\.tmp\.[0-9a-f]+)?$"
STATE_DIRS = ("launches", "spore-start-notes", "child-runs")
READONLY_STATE_DIRS = (
    "requests",
    "attempts",
    "checkouts",
    "spores",
    "spore-diagnostics",
    "attempt-checkout-locks",
)
STATE_FILES = (
    "dispatch.sqlite3",
    "dispatch.sqlite3-journal",
    "dispatch.sqlite3-wal",
    "dispatch.sqlite3-shm",
    "launch.lock",
    "claims.json",
    "claims.lock",
)
KEPT_STATE_FILES = ("dispatch.sqlite3", "launch.lock", "claims.lock")
_EXPANDED = frozenset('$*?"\\')


@dataclass(frozen=True)
class HarnessNeeds:
    env: Mapping[str, str] = field(default_factory=dict)
    locks: tuple[str, ...] = ()
    login: str | None = None
    # Each running session's own files, by which others find it.
    registry: str | None = None


HARNESSES = {
    # Undocumented: skips the folder trust prompt, whose answer read-only settings cannot keep.
    "claude": HarnessNeeds(env={"CLAUDE_CODE_SANDBOXED": "1"}, registry="sessions"),
    "codex": HarnessNeeds(),
    # Pi takes these locks also to read.
    "pi": HarnessNeeds(
        locks=(
            "auth.json.lock",
            "settings.json.lock",
            "trust.json.lock",
            "models-store.json.lock",
        ),
        login="auth.json",
    ),
}


@dataclass(frozen=True, kw_only=True)
class Folders:
    granted: tuple[Path, ...]
    runtime: Path
    tools: tuple[Path, ...] = ()
    tmpdir: Path | None = None
    unreadable: tuple[Path, ...] = ()
    denied: tuple[Path, ...] = ()
    denied_links: tuple[Path, ...] = ()
    read_protected: tuple[Path, ...] = ()
    browser: bool = False
    browsers: tuple[Path, ...] = ()
    codex_auth: Path | None = None

    @property
    def temporary(self) -> tuple[Path, ...]:
        return (*TEMPORARY, *((self.tmpdir,) if self.tmpdir else ()))

    @property
    def all_granted(self) -> tuple[Path, ...]:
        granted = tuple(dict.fromkeys((*self.granted, *self.tools)))
        if any(self.runtime.is_relative_to(folder) for folder in (*granted, *self.temporary)):
            return granted
        return (*granted, self.runtime)


@dataclass(frozen=True, kw_only=True)
class WorkerPaths:
    checkout: Path
    session: Path
    locks: tuple[Path, ...] = ()
    login: Path | None = None
    registry: Path | None = None
    clock: Path | None = None
    attempt: str | None = None
    harness: str | None = None
    private_home: Path | None = None
    archived_sessions: Path | None = None
    fixed: tuple[Path, ...] = ()

    @property
    def writable(self) -> tuple[Path, ...]:
        return tuple(
            path
            for path in (self.session, self.archived_sessions, self.private_home)
            if path is not None
        )


def worker_paths(  # noqa: PLR0913
    harness: str,
    home: Path,
    *,
    checkout: Path,
    session: Path,
    save_login: bool,
    clock: Path | None = None,
    attempt: str | None = None,
) -> WorkerPaths:
    needs = HARNESSES[harness]
    return WorkerPaths(
        checkout=checkout,
        session=session,
        locks=tuple(home / name for name in needs.locks),
        login=home / needs.login if save_login and needs.login else None,
        registry=home / needs.registry if needs.registry else None,
        clock=clock,
        attempt=attempt,
        harness=harness,
    )


def attempt_state_rules(clock: Path, attempt: str, harness: str) -> tuple[str, ...]:
    if re.fullmatch(r"[0-9a-f]{32}", attempt) is None:
        raise ValueError("invalid dispatch attempt ID for nono profile")
    base = re.escape(_plain(clock))
    shared = tuple(clock / name for name in STATE_FILES)
    kept = tuple(clock / name for name in KEPT_STATE_FILES)
    launch_id = r"[0-9a-f]+"
    patterns = [
        rf"^{base}/\.claims-[a-z0-9_]+$",
        rf"^{base}/launches/spore-{attempt}\.{launch_id}\.[a-z-]+\.[0-9a-f]+\.json$",
        rf"^{base}/launches/\.spore-{attempt}\.[a-z0-9_]+$",
        rf"^{base}/spore-start-notes/{attempt}\.txt$",
        rf"^{base}/spore-start-notes/\.{attempt}\.note-[0-9a-f]+$",
        rf"^{base}/child-runs/spore-{attempt}\.{launch_id}\.jsonl$",
    ]
    if harness == "codex":
        patterns.extend(
            (
                rf"^{base}/codex-start-failures/{attempt}\.json$",
                rf"^{base}/codex-start-failures/\.{attempt}-[a-z0-9_]+$",
            )
        )
    return (
        f"(allow file-write* {_literals(shared)})",
        *(
            f'(allow file-write* (require-all (vnode-type REGULAR-FILE) (regex #"{pattern}")))'
            for pattern in patterns
        ),
        f"(deny file-write-unlink {_literals(kept)})",
        f"(deny file-write-create (require-all (vnode-type SYMLINK) {_literals(shared)}))",
    )


def _state_fixed_paths(clock: Path | None, harness: str | None) -> tuple[Path, ...]:
    if clock is None:
        return ()
    codex = (clock / "codex-start-failures",) if harness == "codex" else ()
    return (
        clock.parent,
        clock,
        *(clock / name for name in (*STATE_DIRS, *READONLY_STATE_DIRS)),
        *codex,
    )


type Places = Iterable[tuple[str, Path]]


def conflict(folder: Path, places: Places, programs: Places = ()) -> str | None:
    for label, place in (*places, *programs):
        if place.is_relative_to(folder):
            return f"it contains {label} ({place})"
    for label, place in places:
        if folder.is_relative_to(place):
            return f"it lies in {label} ({place})"
    return None


def refusal(folders: Places, places: Places, programs: Places) -> str | None:
    kept, run = tuple(places), tuple(programs)
    return next(
        (
            f"{source}: a spore must not write to {folder}: {reason}"
            for source, folder in folders
            if (reason := conflict(folder, kept, run))
        ),
        None,
    )


def require_names(paths: Iterable[Path]) -> None:
    for path in paths:
        _plain(path)


def profile(folders: Folders, worker: WorkerPaths) -> dict[str, object]:
    granted = (*folders.all_granted, *worker.writable)
    read_protected = [_plain(path) for path in folders.read_protected]
    return {
        "meta": {"name": NAME, "description": "Written by Slime Mold for one spore"},
        # They only stop nono from starting such a command itself.
        "groups": {"exclude": ["dangerous_commands", "dangerous_commands_macos"]},
        "allow_parent_of_protected": True,
        "workdir": {"access": "readwrite"},
        "filesystem": {
            "read": ["/"],
            "allow": [_plain(path) for path in dict.fromkeys(granted)],
            "bypass_protection": read_protected,
            "read_file": read_protected,
        },
        "network": {"block": False},
        "security": {
            "signal_mode": "isolated",
            "process_info_mode": "allow_all",
            "ipc_mode": "full",
        },
        # Seatbelt takes the last rule that matches.
        "unsafe_macos_seatbelt_rules": [
            *_programs(),
            *(_browser() if folders.browser else ()),
            *_harness_files(worker),
            *_state_files(worker),
            *_links(folders, worker),
            *_sockets(folders.runtime, folders.browsers),
            *_container_keys(folders.unreadable),
            *_denied(folders.denied),
            _folder_clones(folders, worker),
        ],
    }


def _programs() -> Iterable[str]:
    # Temporary until external tools stop invoking /bin/ps inside the sandbox.
    yield '(allow process-exec (literal "/bin/ps") (with no-sandbox))'


# Headless Chrome, started with its own sandbox off.
def _browser() -> Iterable[str]:
    yield '(allow mach-register (global-name-prefix "org.chromium.crashpad."))'
    yield '(allow mach-register (global-name-prefix "com.google.chrome.for.testing."))'
    yield "(allow iokit-open)"
    yield (
        "(allow file-issue-extension (extension-class "
        '"com.apple.app-sandbox.read" "com.apple.app-sandbox.read-write"))'
    )


def _harness_files(worker: WorkerPaths) -> Iterable[str]:
    files = (*worker.locks, *((worker.login,) if worker.login else ()))
    if files:
        yield f"(allow file-write* {_literals(files)})"
    if worker.registry:
        # Claude Code sets the folder's mode before it writes there, and stops if it cannot.
        yield f'(allow file-write-mode (literal "{_plain(worker.registry)}"))'
        folder = re.escape(_plain(worker.registry))
        yield (
            "(allow file-write* (require-all (vnode-type REGULAR-FILE) "
            f'(regex #"^{folder}/{REGISTERED}")))'
        )
        # A swap would put a link there, and Claude Code outside writes through it.
        yield f'(deny file-write-unlink (regex #"^{folder}/[^/]*\\.(json|key)$"))'


def _state_files(worker: WorkerPaths) -> Iterable[str]:
    if worker.clock is None or worker.attempt is None or worker.harness is None:
        return ()
    return attempt_state_rules(worker.clock, worker.attempt, worker.harness)


# So that each start opens the folders that the launcher file names.
def _links(folders: Folders, worker: WorkerPaths) -> Iterable[str]:
    fixed = (
        *folders.all_granted,
        *folders.temporary,
        *folders.denied,
        *folders.denied_links,
        *folders.unreadable,
        folders.runtime,
        worker.checkout,
        *worker.writable,
        *worker.fixed,
        *_state_fixed_paths(worker.clock, worker.harness),
    )
    kept = dict.fromkeys(place for path in fixed for place in (path, *path.parents[:-1]))
    login = (worker.login,) if worker.login else ()
    yield (
        "(deny file-write-create (require-all (vnode-type SYMLINK) "
        f"{_literals((*kept, *worker.locks, *login))}))"
    )
    yield f"(deny file-write-unlink file-clone {_literals((*kept, *login))})"
    if worker.private_home is not None:
        for folder in (worker.session, worker.archived_sessions):
            if folder is not None:
                yield (
                    "(deny file-write-create (require-all (vnode-type SYMLINK) "
                    f'(subpath "{_plain(folder)}")))'
                )
    if folders.denied_links:
        yield f"(deny file-write* {_literals(folders.denied_links)})"


# What listens there runs outside, and so would a write done through it.
def _sockets(runtime: Path, browsers: Iterable[Path]) -> Iterable[str]:
    bellhop = "^" + re.escape(_plain(runtime))
    for pattern in (*CONTAINER_SOCKETS, BROWSER_SOCKETS, f"{TMUX_FOLDER}/"):
        yield f'(deny network-outbound (regex #"{pattern}"))'
    for place in browsers:
        yield f'(deny network-outbound (subpath "{_plain(place)}"))'
    # A socket under another name would get past the rules above.
    yield (
        "(deny file-write-unlink (require-all (vnode-type SOCKET) "
        f"(require-any {' '.join(f'(regex #"{pattern}")' for pattern in (*CONTAINER_SOCKETS, BROWSER_SOCKETS))})))"
    )
    yield f'(deny file-write* (regex #"{TMUX_FOLDER}(/|$)"))'
    for folder in (BELLHOP_FOLDER, bellhop):
        yield f'(deny network-outbound (regex #"{folder}/[^/]*\\.tmux$"))'
        yield f'(deny file-write* (regex #"{folder}(/[^/]*\\.tmux)?$"))'


# The keys there open a shell in the virtual machine, which can write to the disk outside.
def _container_keys(folders: Iterable[Path]) -> Iterable[str]:
    for folder in folders:
        yield f'(deny file-read-data (subpath "{_plain(folder)}"))'


def _denied(paths: Iterable[Path]) -> Iterable[str]:
    for path in paths:
        yield (
            "(deny file-read-data file-read-xattr file-write* file-clone network-outbound "
            f'(subpath "{_plain(path)}"))'
        )


# A worker clones whole folders only within the places it may write to.
def _folder_clones(folders: Folders, worker: WorkerPaths) -> str:
    writable = (*folders.all_granted, *folders.temporary, worker.checkout, *worker.writable)
    places = " ".join(f'(subpath "{_plain(path)}")' for path in dict.fromkeys(writable))
    return (
        "(deny file-clone (require-all (vnode-type DIRECTORY) "
        f"(require-not (require-any {places}))))"
    )


def _literals(paths: Iterable[Path]) -> str:
    return f"(require-any {' '.join(f'(literal "{_plain(path)}")' for path in paths)})"


def _plain(path: Path) -> str:
    text = str(path)
    if not text.isprintable() or _EXPANDED & set(text):
        raise ValueError(
            f'the nono sandbox cannot name a path with $, *, ?, ", \\ or an unprintable character: {path}'
        )
    return text
