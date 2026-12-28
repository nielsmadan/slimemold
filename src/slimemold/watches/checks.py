import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from slimemold.reviews import claims, github
from slimemold.runtime import bounded_run
from slimemold.watches.config import (
    VERSION_RE,
    Settings,
    validate_pr_number,
    validate_release_tag,
    validate_repo_slug,
    validate_version_value,
)

MAX_VERSION_STDOUT_BYTES = 64 * 1024
MAX_STDERR_BYTES = 8 * 1024
COMMIT_OID_RE = re.compile(r"[a-f0-9]{40}")
VERSION_ENV_KEYS = ("PATH", "HOME", "LANG")

PR_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      url
      state
      mergedAt
      mergeCommit {
        oid
      }
    }
  }
}
"""

RELEASE_QUERY = """
query($owner: String!, $name: String!, $tag: String!) {
  repository(owner: $owner, name: $name) {
    release(tagName: $tag) {
      tagName
      isDraft
      publishedAt
      url
    }
  }
}
"""

type GraphQLPost = Callable[..., bytes]


class CheckError(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


class CheckTimeoutError(CheckError):
    def __init__(self) -> None:
        super().__init__("timeout", "check timed out")


@dataclass(frozen=True)
class CheckResult:
    outcome: Literal["passed", "pending", "error"]
    detail: str
    error_code: str | None = None


def _reject_constant(value: str) -> object:
    raise ValueError(f"invalid JSON constant: {value}")


def _run_bounded(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout_seconds: float,
    max_stdout_bytes: int,
) -> tuple[int, bytes, bytes]:
    try:
        result = bounded_run.run_bounded(
            argv,
            env=env,
            timeout_seconds=timeout_seconds,
            max_stdout_bytes=max_stdout_bytes,
            max_stderr_bytes=MAX_STDERR_BYTES,
        )
    except bounded_run.BoundedTimeoutError:
        raise CheckTimeoutError from None
    except bounded_run.BoundedOutputLimitError:
        raise CheckError("output_too_large", "check output exceeded size limit") from None
    except bounded_run.BoundedUnavailableError:
        raise CheckError("command_unavailable", "check command unavailable") from None
    except bounded_run.BoundedRunError:
        raise CheckError("command_unavailable", "check pipes unavailable") from None
    return result.returncode, result.stdout, result.stderr


def github_token_issue(repo: str, token_env: Mapping[str, str] | None) -> str | None:
    if token_env is None:
        return "missing_token"
    owner = "".join(c if c.isalnum() else "_" for c in repo.partition("/")[0]).upper()
    if not any(token_env.get(key) for key in (f"GH_TOKEN_{owner}", "GH_TOKEN")):
        return "missing_token"
    try:
        github.token_for(repo, token_env)
    except ValueError:
        return "invalid_token"
    return None


def github_token_issue_for_target(
    target: Mapping[str, object],
    settings: Settings,
    token_env: Mapping[str, str] | None,
) -> str | None:
    try:
        repo = validate_repo_slug(target.get("repo"))
        _check_allowed_repo(repo, settings)
    except (CheckError, ValueError):
        return None
    return github_token_issue(repo, token_env)


def _github_token(repo: str, token_env: Mapping[str, str] | None) -> str:
    if token_env is None:
        raise CheckError("missing_token", "no configured GitHub read token for repository")
    issue = github_token_issue(repo, token_env)
    if issue == "missing_token":
        raise CheckError("missing_token", "no configured GitHub read token for repository")
    if issue == "invalid_token":
        raise CheckError("invalid_token", "configured GitHub read token invalid")
    return github.token_for(repo, token_env)


def _post_github_graphql(  # noqa: PLR0913
    repo: str,
    query: str,
    variables: Mapping[str, object],
    *,
    token_env: Mapping[str, str] | None,
    timeout_seconds: float,
    post_fn: GraphQLPost | None = None,
) -> bytes:
    token = _github_token(repo, token_env)
    if timeout_seconds <= 0:
        raise CheckTimeoutError
    body = json.dumps({"query": query, "variables": dict(variables)}).encode("utf-8")
    sender = github.post if post_fn is None else post_fn
    try:
        return sender(body, token, timeout=timeout_seconds)
    except TimeoutError:
        raise CheckTimeoutError from None
    except github.Unreachable as exc:
        if "TimeoutError" in str(exc) or "timed out" in str(exc).lower():
            raise CheckTimeoutError from None
        raise CheckError("github_unreachable", "GitHub read failed") from None
    except ValueError:
        raise CheckError("github_refused", "GitHub read refused") from None


def _parse_json_object(raw: bytes) -> dict[str, object]:
    try:
        text = raw.decode("utf-8")
        data = json.loads(text, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise CheckError("malformed_output", "check returned malformed JSON") from None
    if not isinstance(data, dict):
        raise CheckError("malformed_output", "check output must be a JSON object")
    return data


def _parse_iso_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _check_allowed_repo(repo: str, settings: Settings) -> None:
    if repo.lower() not in settings.allowed_repos:
        raise CheckError("repo_not_allowed", f"repository {repo} is not allowed by watches config")


def validate_target(
    kind: str, target: Mapping[str, object], settings: Settings
) -> dict[str, object]:
    if kind == "pr-merged":
        if target.keys() != {"repo", "pr"}:
            raise ValueError("pr-merged requires repo and pr")
        repo = validate_repo_slug(target["repo"])
        pr = validate_pr_number(target["pr"])
        _check_allowed_repo(repo, settings)
        return {"repo": repo, "pr": pr}
    if kind == "release-published":
        if target.keys() != {"repo", "tag"}:
            raise ValueError("release-published requires repo and tag")
        repo = validate_repo_slug(target["repo"])
        tag = validate_release_tag(target["tag"])
        _check_allowed_repo(repo, settings)
        return {"repo": repo, "tag": tag}
    if kind == "installed-version":
        if target.keys() != {"source", "version"}:
            raise ValueError("installed-version requires source and version")
        source = target["source"]
        if not isinstance(source, str) or source not in settings.version_sources:
            raise ValueError(f"unknown configured version source: {source!r}")
        version = validate_version_value(target["version"])
        return {"source": source, "version": version}
    raise ValueError(f"unsupported watch kind: {kind!r}")


def describe_target(kind: str, target: Mapping[str, object]) -> str:
    if kind == "pr-merged":
        return f"{target['repo']}#{target['pr']}"
    if kind == "release-published":
        return f"{target['repo']}@{target['tag']}"
    if kind == "installed-version":
        return f"{target['source']}=={target['version']}"
    return kind


def _parse_pr_object(repo: str, pr: int, pr_data: object) -> CheckResult:
    if pr_data is None:
        raise CheckError("not_found", "GitHub pull request not found")
    if not isinstance(pr_data, dict):
        raise CheckError("malformed_output", "GitHub pull request payload malformed")
    observed_url = pr_data.get("url")
    if not isinstance(observed_url, str):
        raise CheckError("malformed_output", "GitHub pull request URL missing")
    try:
        observed_repo, observed_pr = claims.parse(observed_url)
    except ValueError:
        raise CheckError("malformed_output", "GitHub pull request URL malformed") from None
    if (observed_repo.lower(), observed_pr) != (repo.lower(), pr):
        raise CheckError("target_mismatch", "GitHub returned a different pull request")
    state = pr_data.get("state")
    if state in ("OPEN", "CLOSED"):
        return CheckResult("pending", f"PR {repo}#{pr} is not merged")
    if state != "MERGED":
        raise CheckError("malformed_output", "GitHub pull request state malformed")
    commit = pr_data.get("mergeCommit")
    oid = commit.get("oid") if isinstance(commit, dict) else None
    if (
        not isinstance(oid, str)
        or COMMIT_OID_RE.fullmatch(oid) is None
        or oid == "0" * 40
        or _parse_iso_timestamp(pr_data.get("mergedAt")) is None
    ):
        raise CheckError("malformed_output", "GitHub pull request merge proof malformed")
    return CheckResult("passed", f"PR {repo}#{pr} merged (commit {oid[:12]})")


def _parse_pr_reply(repo: str, pr: int, raw_out: bytes) -> CheckResult:
    reply = _parse_json_object(raw_out)
    if reply.get("errors") is not None:
        raise CheckError("malformed_output", "GitHub pull request query returned errors")
    data = reply.get("data")
    repo_data = data.get("repository") if isinstance(data, dict) else None
    if not isinstance(repo_data, dict) or "pullRequest" not in repo_data:
        raise CheckError("malformed_output", "GitHub repository pull request payload missing")
    return _parse_pr_object(repo, pr, repo_data["pullRequest"])


def evaluate_pr_merged(  # noqa: PLR0913
    repo: str,
    pr: int,
    settings: Settings,
    *,
    token_env: Mapping[str, str] | None,
    timeout_seconds: float,
    post_fn: GraphQLPost | None = None,
) -> CheckResult:
    _check_allowed_repo(repo, settings)
    owner, _, name = repo.partition("/")
    raw_out = _post_github_graphql(
        repo,
        PR_QUERY,
        {"owner": owner, "name": name, "number": pr},
        token_env=token_env,
        timeout_seconds=timeout_seconds,
        post_fn=post_fn,
    )
    return _parse_pr_reply(repo, pr, raw_out)


def _check_release_object(repo: str, tag: str, release: object) -> CheckResult | None:
    if release is None:
        return None
    if not isinstance(release, dict):
        raise CheckError("malformed_output", "GitHub release payload malformed")
    observed_tag = release.get("tagName")
    if not isinstance(observed_tag, str) or not observed_tag:
        raise CheckError("malformed_output", "GitHub release tag missing")
    if observed_tag != tag:
        raise CheckError("target_mismatch", "GitHub returned a different release tag")
    is_draft = release.get("isDraft")
    if type(is_draft) is not bool:
        raise CheckError("malformed_output", "GitHub release draft flag malformed")
    url = release.get("url")
    expected_prefix = f"https://github.com/{repo.lower()}/releases/"
    if is_draft:
        if url is not None and (
            not isinstance(url, str) or not url.lower().startswith(expected_prefix)
        ):
            raise CheckError("target_mismatch", "GitHub release URL belongs to another repository")
        return None
    if not isinstance(url, str) or not url:
        raise CheckError("malformed_output", "GitHub release URL missing")
    if not url.lower().startswith(expected_prefix):
        raise CheckError("target_mismatch", "GitHub release URL belongs to another repository")
    published = release.get("publishedAt")
    if _parse_iso_timestamp(published) is None:
        raise CheckError("malformed_output", "GitHub release publish timestamp malformed")
    return CheckResult("passed", f"Release {repo} tag {tag} published")


def _parse_release_reply(repo: str, tag: str, raw_out: bytes) -> CheckResult:
    reply = _parse_json_object(raw_out)
    if reply.get("errors") is not None:
        raise CheckError("malformed_output", "GitHub release query returned errors")
    data = reply.get("data")
    repo_data = data.get("repository") if isinstance(data, dict) else None
    if not isinstance(repo_data, dict) or "release" not in repo_data:
        raise CheckError("malformed_output", "GitHub repository release payload missing")
    published = _check_release_object(repo, tag, repo_data["release"])
    if published is not None:
        return published
    return CheckResult("pending", f"Release {repo} tag {tag} is not published")


def evaluate_release_published(  # noqa: PLR0913
    repo: str,
    tag: str,
    settings: Settings,
    *,
    token_env: Mapping[str, str] | None,
    timeout_seconds: float,
    post_fn: GraphQLPost | None = None,
) -> CheckResult:
    _check_allowed_repo(repo, settings)
    owner, _, name = repo.partition("/")
    raw_out = _post_github_graphql(
        repo,
        RELEASE_QUERY,
        {"owner": owner, "name": name, "tag": tag},
        token_env=token_env,
        timeout_seconds=timeout_seconds,
        post_fn=post_fn,
    )
    return _parse_release_reply(repo, tag, raw_out)


def evaluate_installed_version(
    source: str,
    version: str,
    settings: Settings,
    *,
    service_env: Mapping[str, str],
    timeout_seconds: float,
) -> CheckResult:
    configured = settings.version_sources.get(source)
    if configured is None:
        raise CheckError("unconfigured_source", f"version source {source} is not configured")
    env = {key: service_env[key] for key in VERSION_ENV_KEYS if key in service_env}
    status, raw_out, _raw_err = _run_bounded(
        configured.command,
        env=env,
        timeout_seconds=timeout_seconds,
        max_stdout_bytes=MAX_VERSION_STDOUT_BYTES,
    )
    if status != 0:
        raise CheckError("command_failed", f"version source {source} command failed")
    try:
        text = raw_out.decode("utf-8")
    except UnicodeDecodeError:
        raise CheckError(
            "malformed_output", f"version source {source} output is not UTF-8"
        ) from None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) != 1:
        raise CheckError("malformed_output", f"version source {source} output must be one line")
    line = lines[0]
    if configured.prefix is not None:
        if not line.startswith(configured.prefix):
            raise CheckError(
                "malformed_output", f"version source {source} output missing expected prefix"
            )
        observed = line.removeprefix(configured.prefix).strip()
    else:
        observed = line
    if VERSION_RE.fullmatch(observed) is None:
        raise CheckError("malformed_output", f"version source {source} output is not a version")
    if observed == version:
        return CheckResult("passed", f"Installed version {source} matched {version}")
    return CheckResult(
        "pending", f"Installed version {source} is {observed}, waiting for {version}"
    )


def evaluate_watch(  # noqa: PLR0913
    kind: str,
    target: Mapping[str, object],
    settings: Settings,
    *,
    service_env: Mapping[str, str],
    token_env: Mapping[str, str] | None = None,
    timeout_seconds: float,
    post_fn: GraphQLPost | None = None,
) -> CheckResult:
    try:
        if kind == "pr-merged":
            return evaluate_pr_merged(
                validate_repo_slug(target.get("repo")),
                validate_pr_number(target.get("pr")),
                settings,
                token_env=token_env,
                timeout_seconds=timeout_seconds,
                post_fn=post_fn,
            )
        if kind == "release-published":
            return evaluate_release_published(
                validate_repo_slug(target.get("repo")),
                validate_release_tag(target.get("tag")),
                settings,
                token_env=token_env,
                timeout_seconds=timeout_seconds,
                post_fn=post_fn,
            )
        if kind == "installed-version":
            source = target.get("source")
            if not isinstance(source, str):
                raise TypeError("source must be a string")
            return evaluate_installed_version(
                source,
                validate_version_value(target.get("version")),
                settings,
                service_env=service_env,
                timeout_seconds=timeout_seconds,
            )
        raise CheckError("unsupported_kind", f"unsupported watch kind: {kind}")
    except CheckTimeoutError:
        raise
    except CheckError as exc:
        return CheckResult("error", exc.detail, exc.code)
    except (TypeError, ValueError):
        return CheckResult("error", "stored watch target invalid", "invalid_target")
