import errno
import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from slimemold import rule_source, service_policy
from slimemold.alerts import load_room
from slimemold.sync import Settings, SyncPlan, plan_outputs, synchronize

STORE = ".slimemold-rules"
MANIFEST = "manifest.json"
OBJECT_ID = r"(?:[a-f0-9]{40}|[a-f0-9]{64})"


def route_reader[T](
    load: Callable[[Path], T], recipients: Callable[[T], frozenset[str]] = lambda _: frozenset()
) -> Callable[[Path], frozenset[str]]:
    def read(path: Path) -> frozenset[str]:
        return recipients(load(path))

    return read


KINDS = {"alerts.toml": route_reader(load_room)}


@contextmanager
def install_lock(config: Path, *, shared: bool = False, legacy: bool = False) -> Iterator[None]:
    fd = None
    try:
        try:
            fd = os.open(config, os.O_RDONLY | os.O_DIRECTORY)
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("another sync is installing rules or writing agent outputs") from exc
        except OSError as exc:
            # On filesystems where a rule writer cannot lock, legacy rendering can still run.
            if not legacy or exc.errno not in {
                errno.EACCES,
                errno.EPERM,
                errno.ENOTSUP,
                errno.ENOSYS,
            }:
                raise
        yield
    finally:
        if fd is not None:
            os.close(fd)


def regular_bytes(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{path}: expected a regular file")
        return stream.read()


type Files = dict[str, dict[str, str]]


@dataclass(frozen=True)
class Manifest:
    commit: str | None
    files: Files


def require_private(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"{path}: expected a private directory owned by the sync account")


def current_manifest(store: Path) -> Manifest:
    if store.exists(follow_symlinks=False):
        require_private(store)
    current = store / "current"
    try:
        target = os.readlink(current)
    except FileNotFoundError:
        return Manifest(None, {})
    if not re.fullmatch(r"generation-[a-f0-9]{32}", target):
        raise ValueError(f"{current}: invalid generation")
    require_private(store / target)
    raw = regular_bytes(current / MANIFEST)
    if raw is None:
        raise ValueError(f"{current}: missing manifest")
    data = json.loads(raw)
    if not isinstance(data, dict) or set(data) != {"commit", "files"}:
        raise ValueError(f"{current}: invalid manifest")
    commit, files = data["commit"], data["files"]
    if not isinstance(files, dict) or files.keys() - KINDS.keys():
        raise ValueError(f"{current}: unknown managed files in manifest")
    if not (
        (commit is None and not files)
        or (isinstance(commit, str) and re.fullmatch(OBJECT_ID, commit))
    ):
        raise ValueError(f"{current}: invalid manifest commit")
    for name, entry in files.items():
        if not (
            isinstance(entry, dict)
            and set(entry) == {"sha256", "commit"}
            and isinstance(entry["sha256"], str)
            and re.fullmatch("[a-f0-9]{64}", entry["sha256"])
            and isinstance(entry["commit"], str)
            and re.fullmatch(OBJECT_ID, entry["commit"])
        ):
            raise ValueError(f"{name}: invalid manifest entry")
    return Manifest(commit, files)


def link_target(name: str) -> Path:
    return Path(STORE, "current", name)


def installed(config: Path, name: str) -> bytes | None:
    path = config / name
    if path.is_symlink():
        target = link_target(name)
        if path.readlink() != target:
            raise ValueError(f"{name}: refusing unrelated symlink")
        path = config / target
    return regular_bytes(path)


def check_recipients(
    agents: frozenset[str], requested: frozenset[str], allowed: frozenset[str]
) -> None:
    for source, recipients in (
        ("clock_recipients", requested),
        ("administrator allowlist", allowed),
    ):
        if missing := sorted(agents - recipients):
            raise ValueError(f"{', '.join(missing)} missing from {source}")


def validate(name: str, data: bytes, scratch: Path, requested: frozenset[str]) -> None:
    path = scratch / name
    path.write_bytes(data)
    try:
        agents = KINDS[name](path)
        if agents:
            check_recipients(agents, requested, service_policy.installed_policy().recipients)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{name}: {exc}") from exc


@dataclass(frozen=True)
class Install:
    before: dict[str, bytes]
    after: dict[str, bytes]
    manifest: Manifest
    links: list[str]
    lines: list[str]


@dataclass(frozen=True)
class Revision:
    commit: str
    contents: dict[str, bytes]


def prepare(
    config: Path,
    old: Manifest,
    revision: Revision,
    requested: frozenset[str],
    *,
    overwrite: bool,
) -> Install:
    incoming, commit = revision.contents, revision.commit
    before = {}
    after = {}
    files = old.files.copy()
    lines = []
    links = []
    with TemporaryDirectory() as scratch:
        for name in sorted(KINDS):
            path = config / name
            linked = path.is_symlink() and path.readlink() == link_target(name)
            if name not in files and name not in incoming and not linked:
                continue
            existing = installed(config, name)
            if existing is not None:
                before[name] = existing
            digest = hashlib.sha256(existing).hexdigest() if existing is not None else None
            if (
                name in files
                and digest != files[name]["sha256"]
                and not (overwrite and name in incoming)
            ):
                if name not in incoming:
                    raise ValueError(
                        f"{name}: installed bytes differ from manifest and the file is absent from the commit"
                    )
                raise ValueError(
                    f"{name}: installed bytes differ from manifest; repository version required with --overwrite-rules"
                )
            if name in incoming:
                data = incoming[name]
                if name not in files and existing not in (None, data) and not overwrite:
                    raise ValueError(
                        f"{name}: unmanaged file differs; use --overwrite-rules to take repository version"
                    )
                status = (
                    "unchanged" if name in files and data == existing and linked else "installed"
                )
                files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "commit": commit}
            elif existing is not None:
                data = existing
                status = "kept (absent from commit)"
            else:
                continue
            validate(name, data, Path(scratch), requested)
            if name in files:
                lines.append(f"{name}: {status}")
                if not linked:
                    links.append(name)
            after[name] = data
    return Install(before, after, Manifest(commit, files), links, lines)


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def generation(store: Path, contents: dict[str, bytes], manifest: Manifest) -> Path:
    path = store / f"generation-{uuid4().hex}"
    path.mkdir(mode=0o700)
    document = json.dumps({"commit": manifest.commit, "files": manifest.files}, sort_keys=True)
    for name, data in {**contents, MANIFEST: (document + "\n").encode()}.items():
        fd = os.open(path / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(fd)
    sync_directory(path)
    sync_directory(store)
    return path


@contextmanager
def staged_link(path: Path, target: Path) -> Iterator[Path]:
    temp = path.parent / f".link-{uuid4().hex}"
    temp.symlink_to(target)
    try:
        yield temp
    finally:
        temp.unlink(missing_ok=True)


def switch_link(source: Path, destination: Path) -> None:
    os.replace(source, destination)
    sync_directory(destination.parent)


def publish(config: Path, old: Manifest, plan: Install, agents: SyncPlan) -> None:
    with ExitStack() as stack:
        outputs = agents.stage(stack)
        current = config / STORE / "current"
        switch = None
        if plan.manifest.files and (
            plan.manifest != old or plan.links or plan.before != plan.after
        ):
            store = current.parent
            store.mkdir(mode=0o700, exist_ok=True)
            new = generation(store, plan.after, plan.manifest)
            switch = stack.enter_context(staged_link(current, Path(new.name)))
            if plan.links:
                # The bridge keeps old bytes visible while ordinary paths become stable links.
                bridge = generation(store, plan.before, old)
                with staged_link(current, Path(bridge.name)) as pointer:
                    switch_link(pointer, current)
                for name in plan.links:
                    with staged_link(config / name, link_target(name)) as link:
                        switch_link(link, config / name)
        for temp, destination in outputs:
            os.replace(temp, destination)
        if switch is not None:
            switch_link(switch, current)


def synchronize_rules(
    settings: Settings, config: Path, commit: str | None, *, overwrite: bool
) -> tuple[list[str], list[str]]:
    config = config.absolute()
    if overwrite and commit is None:
        raise ValueError("--overwrite-rules requires --rules-commit")
    directory = config.parent
    commit = commit.lower() if commit is not None else None
    incoming = (
        rule_source.read_rules(settings.agents_dir, commit, set(KINDS))
        if commit is not None
        else {}
    )
    store = directory / STORE
    lines = []
    if commit is None:
        try:
            if rule_source.has_rules(settings.agents_dir):
                lines.append("Rules skipped: supply --rules-commit to install rules")
        except OSError as exc:
            lines.append(f"Rules skipped: cannot inspect definitions directory ({exc})")
    legacy = not incoming and not store.exists(follow_symlinks=False)
    with install_lock(directory, shared=commit is None, legacy=legacy):
        if not incoming and not store.exists(follow_symlinks=False):
            return synchronize(settings), lines
        extra = (
            ("rules directory", store),
            ("sync config", config),
            *((name, directory / name) for name in KINDS),
        )
        agents = plan_outputs(settings, extra)
        if commit is None:
            agents.write()
            return agents.names, lines
        old = current_manifest(store)
        revision = Revision(commit, incoming)
        plan = prepare(directory, old, revision, settings.clock_recipients, overwrite=overwrite)
        publish(directory, old, plan, agents)
    return agents.names, plan.lines
