import re
from dataclasses import dataclass

ARCHIVED = "$Format:%H$"


def commit_of(archived: str) -> str | None:
    return archived if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", archived) else None


@dataclass(frozen=True)
class Build:
    version: str
    commit: str | None


def build_of(release: str, archived: str) -> Build:
    commit = commit_of(archived)
    return Build(f"{release}+{commit[:12]}" if commit else release, commit)
