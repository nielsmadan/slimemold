import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from slimemold import rule_source, service_policy
from slimemold.alerts import load_room
from slimemold.sync import Settings, check_output_collisions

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
def install_lock(config: Path) -> Iterator[None]:
    fd = os.open(config, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("another sync is installing rules") from exc
        yield
    finally:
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


def switch_link(path: Path, target: Path) -> None:
    temp = path.parent / f".link-{uuid4().hex}"
    temp.symlink_to(target)
    try:
        os.replace(temp, path)
        sync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def publish(config: Path, old: Manifest, plan: Install) -> None:
    if plan.manifest == old and not plan.links and plan.before == plan.after:
        return
    store = config / STORE
    store.mkdir(mode=0o700, exist_ok=True)
    new = generation(store, plan.after, plan.manifest)
    if plan.links:
        # Keep prior contents visible while converting ordinary paths into stable links.
        bridge = generation(store, plan.before, old)
        switch_link(store / "current", Path(bridge.name))
        for name in plan.links:
            switch_link(config / name, link_target(name))
    switch_link(store / "current", Path(new.name))


def check_rule_destinations(settings: Settings, config: Path, *, installing: bool) -> None:
    directory = config.absolute().parent.resolve()
    reserved = [directory / name for name in (*KINDS, STORE)]
    if not installing:
        reserved = [p for p in reserved if p.exists(follow_symlinks=False)]
        if not reserved:
            return
    files = [config.absolute(), settings.bellhop_config, settings.prompt_dir]
    if settings.schedule_file is not None:
        files.append(settings.schedule_file)
    paths = {path.parent.resolve() / path.name for path in files} | {
        path.resolve() for path in files
    }
    for path in paths:
        for entry in (path, *path.parents):
            if entry.parent == directory or (
                entry.parent.is_dir() and entry.parent.samefile(directory)
            ):
                for target in reserved:
                    if installing:
                        check_output_collisions([("rule path", target), ("configured path", entry)])
                    elif entry.exists(follow_symlinks=False) and os.path.samestat(
                        entry.lstat(), target.lstat()
                    ):
                        raise ValueError(
                            f"output collision: rule path {target} and configured path {entry}"
                        )
                break


def skipped_rules(settings: Settings, config: Path) -> str | None:
    check_rule_destinations(settings, config, installing=False)
    try:
        if rule_source.has_rules(settings.agents_dir):
            return "Rules skipped: supply --rules-commit to install rules"
    except OSError as exc:
        return f"Rules skipped: cannot inspect definitions directory ({exc})"
    return None


def synchronize_rules(
    settings: Settings, config: Path, commit: str, *, overwrite: bool
) -> list[str]:
    directory = config.absolute().parent
    commit = commit.lower()
    incoming = rule_source.read_rules(settings.agents_dir, commit, set(KINDS))
    with install_lock(directory):
        old = current_manifest(directory / STORE)
        if not incoming and not old.files:
            return []
        check_rule_destinations(settings, config, installing=True)
        revision = Revision(commit, incoming)
        plan = prepare(directory, old, revision, settings.clock_recipients, overwrite=overwrite)
        publish(directory, old, plan)
    return plan.lines
