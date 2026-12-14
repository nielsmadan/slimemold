from collections.abc import Mapping

MAINTAINER = "maintainer"
EARLIER = "niels"
STORED = {
    "maintainer_head": "niels_head",
    "maintainer_rounds": "niels_rounds",
    "maintainer_involved": "niels",
    "maintainer_asked": "niels_asked",
    "maintainer_renewed": "niels_renewed",
}
CURRENT = {earlier: name for name, earlier in STORED.items()}


def renamed(data: Mapping[str, object], names: Mapping[str, str]) -> dict[str, object]:
    if twice := [key for key in data if key in names and names[key] in data]:
        raise ValueError(f"{twice[0]} and {names[twice[0]]} name the same thing")
    return {names.get(key, key): value for key, value in data.items()}


def current_review(repo: object) -> object:
    if isinstance(repo, dict) and repo.get("review") == EARLIER:
        return {**repo, "review": MAINTAINER}
    return repo


def current_settings(data: Mapping[str, object]) -> dict[str, object]:
    settings = renamed(data, {EARLIER: MAINTAINER})
    repos = settings.get("repo")
    if isinstance(repos, dict):
        settings["repo"] = {name: current_review(repo) for name, repo in repos.items()}
    return settings


def current_seen(data: Mapping[str, object]) -> dict[str, object]:
    return renamed(data, CURRENT)


def stored_seen(data: Mapping[str, object]) -> dict[str, object]:
    return renamed(data, STORED)


def current_kind(kind: object) -> object:
    return MAINTAINER if kind == EARLIER else kind


def current_notice(data: Mapping[str, object]) -> dict[str, object]:
    return {key: current_kind(value) if key == "kind" else value for key, value in data.items()}


def stored_kind(kind: str) -> str:
    return EARLIER if kind == MAINTAINER else kind
