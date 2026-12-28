import http.client
import json
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from http import HTTPStatus
from pathlib import Path

from slimemold.config.launcher_file import SporeSandbox
from slimemold.config.sync import Settings
from slimemold.runtime.layout import read_source, valid_name
from slimemold.spores import spore_checkout, spore_sandbox

PROJECTS = Path("spores/projects.toml")
CLASSES = {"open_source", "own_private", "client"}
GITHUB = re.compile(
    r"(?:(?:https://|ssh://git@|git://)github\.com/|git@github\.com:)"
    r"([a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+?)(?:\.git)?/?"
)


@dataclass(frozen=True)
class Projects:
    classes: Mapping[str, str]
    allow_own_private: bool


def load_projects(root: Path) -> Projects | None:
    path = root / PROJECTS
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    try:
        data = tomllib.loads(read_source(path))
        if unknown := data.keys() - {"projects", "allow_own_private"}:
            raise ValueError(f"unknown keys: {', '.join(sorted(unknown))}")
        allow = data.get("allow_own_private", False)
        if not isinstance(allow, bool):
            raise ValueError("allow_own_private must be true or false")  # noqa: TRY004
        classes = data.get("projects", {})
        if not isinstance(classes, dict):
            raise ValueError("expected a [projects] table")  # noqa: TRY004
        for name, kind in classes.items():
            if not valid_name(name):
                raise ValueError(f"invalid project name: {name!r}")
            if not isinstance(kind, str) or kind not in CLASSES:
                raise ValueError(f"{name}: expected open_source, own_private or client")
        return Projects(classes, allow)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


def validate_projects(settings: Settings, account: Path, projects: Projects) -> None:
    if not projects.classes:
        return
    _, launcher = spore_sandbox.config_file(settings.launcher_file, account)
    sandbox = launcher.spore_sandbox if launcher else None
    if sandbox is None or not sandbox.has_repository_table:
        return
    if unknown := projects.classes.keys() - sandbox.repositories.keys():
        raise ValueError(f"{PROJECTS}: unknown projects: {', '.join(sorted(unknown))}")


def refusal(
    kind: str, trains_on_requests: bool, allow_own_private: bool, public_error: str | None
) -> str | None:
    if not trains_on_requests:
        return None
    if kind == "open_source":
        return public_error
    if kind == "own_private":
        return None if allow_own_private else "own private code requires allow_own_private = true"
    return "client code is never allowed"


def github_public(repository: str) -> str | None:
    match = GITHUB.fullmatch(repository)
    if match is None or match[1].split("/")[1] in {".", ".."}:
        return "unsupported repository address or host, expected a GitHub repository"
    name = match[1]
    connection = http.client.HTTPSConnection("api.github.com", timeout=3)
    try:
        connection.request("GET", f"/repos/{name}", headers={"User-Agent": "slimemold"})
        response = connection.getresponse()
        if response.status == HTTPStatus.NOT_FOUND:
            return "repository is private or missing on GitHub"
        if response.status != HTTPStatus.OK:
            return f"GitHub could not confirm public access (HTTP {response.status})"
        return public_response(name, response.read(1024 * 1024))
    except TimeoutError:
        return "GitHub public access check timed out"
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return "could not verify public access on GitHub"
    finally:
        connection.close()


def public_response(name: str, raw: bytes) -> str | None:
    data = json.loads(raw)
    if not isinstance(data, dict) or str(data.get("full_name")).lower() != name.lower():
        return "GitHub did not confirm the requested repository"
    if data.get("private") is not False or data.get("visibility") != "public":
        return "repository is not confirmed public on GitHub"
    return None


@dataclass(frozen=True)
class Project:
    name: str | None
    kind: str
    allow_own_private: bool
    source: str | None
    env: Mapping[str, str]

    @cached_property
    def public_check(self) -> tuple[str | None, str | None]:
        if self.source is None:
            return None, "unknown repository, set spore_sandbox.repositories for this project"
        try:
            origin, _ = spore_checkout.repository_source(self.source, self.env, single_origin=True)
        except (OSError, ValueError):
            return None, "could not resolve the configured repository or its origin"
        return origin, github_public(origin)

    def reason(self, profile: str, trains: bool) -> str | None:
        public_error = self.public_check[1] if trains and self.kind == "open_source" else None
        why = refusal(self.kind, trains, self.allow_own_private, public_error)
        if why is None:
            return None
        project = f"project {self.name}" if self.name else "no project"
        return f"{profile} trains on requests and cannot run for {project}: {why}"


def project_for(
    root: Path, name: str | None, sandbox: SporeSandbox | None, env: Mapping[str, str]
) -> Project | None:
    projects = load_projects(root)
    if projects is None:
        return None
    kind = projects.classes.get(name, "client") if name else "client"
    source = sandbox.repositories.get(name) if sandbox and name else None
    return Project(name, kind, projects.allow_own_private, source, env)
