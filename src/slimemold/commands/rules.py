import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from slimemold.config import recipient_list, rule_source, service_policy
from slimemold.config.rule_store import STORE, installed_bytes, link_target, regular_bytes
from slimemold.config.sync import Settings, check_output_collisions
from slimemold.diagnostics import (
    alert_copies,
    cleanup_config,
    digest,
    leftover_alerts,
    leftover_coverage,
    resource_delivery,
    standards_config,
    usage_config,
)
from slimemold.diagnostics.alerts import load_room
from slimemold.providers import pace_config
from slimemold.reviews import (
    poll,
    poll_idle,
    poll_ready,
    poll_red_reminders,
    poll_releases,
    poll_stalled,
    reviewed_merges,
    stale_pulls,
    task_list,
    updates,
    waiting,
    work,
)
from slimemold.sessions import attached_idle

MANIFEST = "manifest.json"
OBJECT_ID = r"(?:[a-f0-9]{40}|[a-f0-9]{64})"


type RuleReader = Callable[[Path, Mapping[str, Path]], frozenset[str]]


def route_reader[T](
    load: Callable[[Path], T], recipients: Callable[[T], frozenset[str]] = lambda _: frozenset()
) -> RuleReader:
    def read(path: Path, _homes: Mapping[str, Path]) -> frozenset[str]:
        return recipients(load(path))

    return read


def usage_reader(path: Path, homes: Mapping[str, Path]) -> frozenset[str]:
    usage_config.load_settings(path, account_home=path.parent, homes=homes)
    return frozenset()


def poll_agents(settings: poll.Settings | None) -> frozenset[str]:
    if settings is None:
        return frozenset()
    reviewers = {name for allowed in settings.reviewers.values() for name in allowed}
    repos = {
        name for repo in settings.repos for name in (repo.lead, *repo.owners, *repo.merged) if name
    }
    return frozenset(settings.reviewers) | reviewers | repos


def task_agents(settings: task_list.Settings | None) -> frozenset[str]:
    if settings is None:
        return frozenset()
    return frozenset(settings.recipients.values()) | {settings.triage}


def monitor_agents(monitor: str | None) -> frozenset[str]:
    return frozenset([monitor] if monitor else [])


KINDS = {
    alert_copies.CONFIG: route_reader(alert_copies.load_agents, frozenset),
    "alerts.toml": route_reader(load_room),
    attached_idle.CONFIG: route_reader(attached_idle.load_settings),
    cleanup_config.CONFIG: route_reader(
        lambda path: cleanup_config.load_settings(path, home=service_policy.account_home())
    ),
    "digest.toml": route_reader(digest.load_settings_for_install),
    leftover_alerts.CONFIG: route_reader(leftover_alerts.enabled),
    leftover_coverage.CONFIG: route_reader(leftover_alerts.enabled),
    pace_config.CONFIG: route_reader(pace_config.load_settings),
    "poll.toml": route_reader(poll.load_settings, poll_agents),
    recipient_list.CONFIG: route_reader(recipient_list.load),
    "resources.toml": route_reader(resource_delivery.monitor_name, monitor_agents),
    poll_red_reminders.CONFIG: route_reader(poll_red_reminders.load_remind_days),
    poll_releases.CONFIG: route_reader(poll_releases.load_settings),
    reviewed_merges.CONFIG: route_reader(reviewed_merges.load_label),
    stale_pulls.CONFIG: route_reader(stale_pulls.load_quiet_days),
    standards_config.CONFIG: route_reader(standards_config.load_settings),
    poll_ready.CONFIG: route_reader(poll_ready.settings),
    poll_stalled.CONFIG: route_reader(poll_stalled.settings),
    task_list.CONFIG: route_reader(task_list.settings, task_agents),
    updates.NAME: route_reader(updates.load_settings),
    usage_config.CONFIG: usage_reader,
    waiting.CONFIG: route_reader(waiting.names),
    work.CONFIG: route_reader(work.settings),
    poll_idle.CONFIG: route_reader(poll_idle.settings),
}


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


def check_recipients(
    agents: frozenset[str], requested: frozenset[str], allowed: frozenset[str], *, source: str
) -> None:
    for where, recipients in (
        (source, requested),
        ("administrator allowlist", allowed),
    ):
        if missing := sorted(agents - recipients):
            raise ValueError(f"{', '.join(missing)} missing from {where}")


def validate(name: str, data: bytes, scratch: Path, homes: Mapping[str, Path]) -> frozenset[str]:
    path = scratch / name
    path.write_bytes(data)
    try:
        return KINDS[name](path, homes)
    except (OSError, ValueError) as exc:
        detail = (
            str(exc).replace(f"{path}: ", "").replace(str(path), name).removeprefix(f"{name}: ")
        )
        raise ValueError(f"{name}: {detail}") from exc


def routed_agents(
    contents: dict[str, bytes], homes: Mapping[str, Path]
) -> dict[str, frozenset[str]]:
    with TemporaryDirectory() as scratch:
        return {name: validate(name, data, Path(scratch), homes) for name, data in contents.items()}


def check_routes(
    routes: dict[str, frozenset[str]],
    requested: frozenset[str],
    allowed: frozenset[str],
    *,
    source: str,
) -> None:
    for name, agents in routes.items():
        try:
            check_recipients(agents, requested, allowed, source=source)
        except ValueError as exc:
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


def conflict(
    name: str,
    existing: bytes | None,
    entry: dict[str, str] | None,
    data: bytes | None,
    *,
    overwrite: bool,
) -> str | None:
    if entry is None:
        if data is None or existing in (None, data) or overwrite:
            return None
        return (
            f"{name}: unmanaged file differs; use --overwrite-rules to take the repository version"
        )
    digest = hashlib.sha256(existing).hexdigest() if existing is not None else None
    if digest == entry["sha256"] or (overwrite and data is not None):
        return None
    if data is None:
        return (
            f"{name}: installed bytes differ from manifest and the file is absent from the commit; "
            "restore its bytes, or delete it to forget it"
        )
    if existing is None:
        return (
            f"{name}: managed file was removed by hand; remove it from the repository too, "
            "or reinstate it with --overwrite-rules"
        )
    return (
        f"{name}: installed bytes differ from manifest; "
        "repository version required with --overwrite-rules"
    )


def install_status(
    data: bytes | None, existing: bytes | None, *, in_place: bool
) -> tuple[bytes, str] | None:
    if data is None:
        return None if existing is None else (existing, "kept (absent from commit)")
    if existing is None:
        return data, "installed, new"
    return data, "unchanged" if in_place and data == existing else "installed"


def prepare(
    config: Path,
    old: Manifest,
    revision: Revision,
    *,
    overwrite: bool,
) -> Install:
    incoming, commit = revision.contents, revision.commit
    before = {}
    after = {}
    files = old.files.copy()
    lines = []
    links = []
    conflicts = []
    for name in sorted(KINDS):
        path = config / name
        linked = path.is_symlink() and path.readlink() == link_target(name)
        entry, data = old.files.get(name), incoming.get(name)
        if entry is None and data is None and not linked:
            continue
        existing = installed_bytes(config, name)
        if existing is not None:
            before[name] = existing
        if entry is not None and data is None and existing is None:
            del files[name]
            lines.append(f"{name}: forgotten (removed by hand, absent from commit)")
            continue
        if problem := conflict(name, existing, entry, data, overwrite=overwrite):
            conflicts.append(problem)
            continue
        result = install_status(data, existing, in_place=entry is not None and linked)
        if result is None:
            continue
        content, status = result
        if data is not None:
            files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "commit": commit}
        if entry is not None or data is not None:
            lines.append(f"{name}: {status}")
            if not linked:
                links.append(name)
        after[name] = content
    if conflicts:
        raise ValueError("\n".join(conflicts))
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
        # A dangling recipient list or work config is damaged, not absent, so its first bytes go in early.
        early = {
            name: plan.after[name]
            for name in (
                recipient_list.CONFIG,
                cleanup_config.CONFIG,
                pace_config.CONFIG,
                standards_config.CONFIG,
                usage_config.CONFIG,
                work.CONFIG,
            )
            if name in plan.links
        }
        bridge = generation(store, {**early, **plan.before}, old)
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


def check_agents_listed(settings: Settings, config: Path, contents: dict[str, bytes]) -> None:
    routes = routed_agents(contents, settings.homes)
    name = recipient_list.CONFIG
    raw = contents.get(name)
    names = recipient_list.installed(config) if raw is None else recipient_list.parse(raw)
    if names is not None and (missing := recipient_list.missing_members(names, settings)):
        them = "it" if len(missing) == 1 else "them"
        raise ValueError(
            f"{name}: {', '.join(missing)} missing but in [nudge] members of the sync config; "
            f"take {them} out of members first"
        )
    if not any(routes.values()):
        return
    allowed = recipient_list.bound(names, service_policy.installed_policy())
    source = recipient_list.KEY if names is None else f"{recipient_list.KEY} in {name}"
    check_routes(routes, recipient_list.decided(names, settings), allowed, source=source)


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
        plan = prepare(directory, old, revision, overwrite=overwrite)
        check_agents_listed(settings, config, plan.after)
        publish(directory, old, plan)
    return plan.lines
