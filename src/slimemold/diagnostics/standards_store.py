import contextlib
import json
import os
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from slimemold.diagnostics.standards_runner import (
    MAX_TEXT_LEN,
    CheckOutput,
    ProjectCheckOutput,
    StandardDef,
    require_printable,
)
from slimemold.runtime.files import acquire_lock, read_file, replace_file

STORE_NAME = "standards.json"
CHECK_LOCK_NAME = "standards-check.lock"
STORE_LOCK_NAME = "standards-store.lock"
STORE_LOCK_WAIT_SECONDS = 5.0
MAX_STORE_BYTES = 16 * 1024 * 1024
SCHEMA_VERSION = 1
STORE_VERSION = 1
DAY_SECONDS = 86400
RECORD_STATUSES = ("follows", "differs")


class StoreError(ValueError):
    pass


@dataclass(frozen=True)
class StoredResult:
    follows: bool
    checked_at: int
    detail: str | None


@dataclass(frozen=True)
class StoredProject:
    name: str
    repo: str
    owner: str
    kinds: tuple[str, ...]
    results: Mapping[str, StoredResult]
    judgements: Mapping[str, StoredResult]
    exceptions: Mapping[str, str]


@dataclass(frozen=True)
class StandardsState:
    checked_at: int | None
    standards: tuple[StandardDef, ...]
    projects: tuple[StoredProject, ...]
    command_problems: tuple[str, ...]
    run_problem: str | None


def applies(standard: StandardDef, project_kinds: Sequence[str]) -> bool:
    return bool(set(standard.kinds) & set(project_kinds))


def _reject_constant(value: str) -> object:
    raise ValueError(f"invalid JSON constant: {value}")


def _open_lock(path: Path, wait: float) -> Iterator[None]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        acquire_lock(fd, wait=wait)
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def check_lock(state_dir: Path) -> Iterator[None]:
    yield from _open_lock(state_dir / CHECK_LOCK_NAME, wait=0.0)


@contextlib.contextmanager
def store_lock(state_dir: Path, *, wait: float = STORE_LOCK_WAIT_SECONDS) -> Iterator[None]:
    yield from _open_lock(state_dir / STORE_LOCK_NAME, wait=wait)


@dataclass(frozen=True)
class _MergeContext:
    standards_by_id: Mapping[str, StandardDef]
    omitted_standard_ids: frozenset[str]
    is_complete: bool
    now: int


def _merge_project(
    proj: ProjectCheckOutput,
    prev: StoredProject | None,
    ctx: _MergeContext,
) -> StoredProject:
    results: dict[str, StoredResult] = {}
    preserved_ids: set[str] = set()
    for std in ctx.standards_by_id.values():
        if std.judged or not applies(std, proj.kinds):
            continue
        if std.id in proj.results:
            raw = proj.results[std.id]
            results[std.id] = StoredResult(
                follows=raw.follows,
                checked_at=ctx.now,
                detail=None if raw.follows else raw.detail,
            )
        elif not ctx.is_complete and prev is not None and std.id in prev.results:
            results[std.id] = prev.results[std.id]
            preserved_ids.add(std.id)

    judgements: dict[str, StoredResult] = {}
    if prev is not None:
        for std_id, judged_res in prev.judgements.items():
            matched = ctx.standards_by_id.get(std_id)
            if matched is not None and matched.judged and applies(matched, proj.kinds):
                judgements[std_id] = judged_res

    exceptions = {
        std_id: reason
        for std_id, reason in proj.exceptions.items()
        if std_id in ctx.standards_by_id
    }
    if not ctx.is_complete and prev is not None:
        for std_id in preserved_ids | ctx.omitted_standard_ids:
            if std_id not in exceptions and std_id in prev.exceptions:
                exceptions[std_id] = prev.exceptions[std_id]
    return StoredProject(
        name=proj.name,
        repo=proj.repo,
        owner=proj.owner,
        kinds=proj.kinds,
        results=results,
        judgements=judgements,
        exceptions=exceptions,
    )


def apply_check(state: StandardsState | None, output: CheckOutput, now: int) -> StandardsState:
    is_complete = not output.problems
    prior_projects = {p.name: p for p in state.projects} if state is not None else {}

    merged_standards = list(output.standards)
    standards_by_id = {s.id: s for s in merged_standards}
    omitted_ids: set[str] = set()
    if not is_complete and state is not None:
        for prev_std in state.standards:
            if prev_std.id not in standards_by_id:
                standards_by_id[prev_std.id] = prev_std
                merged_standards.append(prev_std)
                omitted_ids.add(prev_std.id)

    ctx = _MergeContext(
        standards_by_id=standards_by_id,
        omitted_standard_ids=frozenset(omitted_ids),
        is_complete=is_complete,
        now=now,
    )
    projects: list[StoredProject] = []
    seen_names: set[str] = set()
    for proj in output.projects:
        seen_names.add(proj.name)
        projects.append(_merge_project(proj, prior_projects.get(proj.name), ctx))

    if not is_complete and state is not None:
        for prev in state.projects:
            if prev.name in seen_names:
                continue
            kept_results = {
                std_id: res
                for std_id, res in prev.results.items()
                if (matched := standards_by_id.get(std_id)) is not None
                and not matched.judged
                and applies(matched, prev.kinds)
            }
            kept_judgements = {
                std_id: res
                for std_id, res in prev.judgements.items()
                if (matched := standards_by_id.get(std_id)) is not None
                and matched.judged
                and applies(matched, prev.kinds)
            }
            kept_exceptions = {
                std_id: reason
                for std_id, reason in prev.exceptions.items()
                if std_id in standards_by_id
            }
            projects.append(
                StoredProject(
                    name=prev.name,
                    repo=prev.repo,
                    owner=prev.owner,
                    kinds=prev.kinds,
                    results=kept_results,
                    judgements=kept_judgements,
                    exceptions=kept_exceptions,
                )
            )

    checked_at = now if is_complete else (state.checked_at if state is not None else None)
    return StandardsState(
        checked_at=checked_at,
        standards=tuple(merged_standards),
        projects=tuple(projects),
        command_problems=output.problems,
        run_problem=None,
    )


def apply_failure(state: StandardsState | None, problem: str) -> StandardsState:
    clean = "".join(ch if ch.isprintable() else "?" for ch in problem)[:MAX_TEXT_LEN]
    if state is None:
        return StandardsState(
            checked_at=None,
            standards=(),
            projects=(),
            command_problems=(),
            run_problem=clean,
        )
    return replace(state, run_problem=clean)


@dataclass(frozen=True)
class JudgementRecord:
    project: str
    standard: str
    status: str
    detail: str | None = None


def apply_record(
    state: StandardsState | None,
    record: JudgementRecord,
    now: int,
) -> StandardsState:
    if record.status not in RECORD_STATUSES:
        raise ValueError(f"status must be one of {', '.join(RECORD_STATUSES)}")
    if record.detail is not None:
        checked_detail = require_printable(
            record.detail, "detail", max_len=MAX_TEXT_LEN, allow_empty=True
        )
        normalized_detail: str | None = checked_detail if checked_detail.strip() else None
    else:
        normalized_detail = None
    if record.status == "follows":
        normalized_detail = None
    if state is None or (not state.standards and not state.projects):
        raise ValueError("no standards data stored yet; run 'slimemold standards check' first")
    standards_by_id = {s.id: s for s in state.standards}
    std = standards_by_id.get(record.standard)
    if std is None:
        raise ValueError(f"unknown standard: {record.standard}")
    if not std.judged:
        raise ValueError(f"standard {record.standard!r} is not judged")
    target = next((p for p in state.projects if p.name == record.project), None)
    if target is None:
        raise ValueError(f"unknown project: {record.project}")
    if not applies(std, target.kinds):
        raise ValueError(
            f"standard {record.standard!r} does not apply to project {record.project!r}"
        )

    recorded = StoredResult(
        follows=(record.status == "follows"), checked_at=now, detail=normalized_detail
    )
    updated_projects = tuple(
        replace(p, judgements={**p.judgements, record.standard: recorded})
        if p.name == record.project
        else p
        for p in state.projects
    )
    return replace(state, projects=updated_projects)


def is_stale_result(
    status: str,
    checked_at: int | None,
    stale_after_days: int,
    now: int,
) -> bool:
    if status == "not_applicable" or checked_at is None:
        return False
    return now - checked_at > stale_after_days * DAY_SECONDS


def project_totals(results: Sequence[Mapping[str, object]]) -> dict[str, int]:
    differs = 0
    follows = 0
    exception = 0
    not_applicable = 0
    unchecked = 0
    old = 0
    for result in results:
        status = result.get("status")
        if status is None or status == "unchecked":
            unchecked += 1
            continue
        if status == "differs":
            differs += 1
        elif status == "follows":
            follows += 1
        elif status == "exception":
            exception += 1
        elif status == "not_applicable":
            not_applicable += 1
        if result.get("stale") is True:
            old += 1
    return {
        "differs": differs,
        "follows": follows,
        "exception": exception,
        "not_applicable": not_applicable,
        "unchecked": unchecked,
        "old": old,
        "problems": differs + unchecked + old,
    }


def standards_totals(
    summaries: Sequence[Mapping[str, int]],
    *,
    complete: bool,
) -> dict[str, object]:
    differs = sum(s["differs"] for s in summaries)
    follows = sum(s["follows"] for s in summaries)
    exception = sum(s["exception"] for s in summaries)
    not_applicable = sum(s["not_applicable"] for s in summaries)
    unchecked = sum(s["unchecked"] for s in summaries)
    old = sum(s["old"] for s in summaries)
    affected_projects = sum(1 for s in summaries if s["differs"] > 0)
    return {
        "complete": complete,
        "differs": differs,
        "follows": follows,
        "exception": exception,
        "not_applicable": not_applicable,
        "unchecked": unchecked,
        "old": old,
        "problems": differs + unchecked + old,
        "affected_projects": affected_projects,
        "total_projects": len(summaries),
    }


def _project_result(
    std: StandardDef,
    proj: StoredProject,
    *,
    now: int,
    stale_after_days: int,
) -> dict[str, object]:
    if not applies(std, proj.kinds):
        return {
            "standard": std.id,
            "status": "not_applicable",
            "checked_at": None,
            "detail": None,
            "reason": None,
            "stale": False,
        }
    stored = proj.judgements.get(std.id) if std.judged else proj.results.get(std.id)
    if stored is None:
        return {
            "standard": std.id,
            "status": "unchecked",
            "checked_at": None,
            "detail": None,
            "reason": None,
            "stale": False,
        }
    if stored.follows:
        status = "follows"
        detail: str | None = None
        reason: str | None = None
    elif std.id in proj.exceptions:
        status = "exception"
        detail = stored.detail
        reason = proj.exceptions[std.id]
    else:
        status = "differs"
        detail = stored.detail
        reason = None
    return {
        "standard": std.id,
        "status": status,
        "checked_at": stored.checked_at,
        "detail": detail,
        "reason": reason,
        "stale": is_stale_result(status, stored.checked_at, stale_after_days, now),
    }


def project_document(
    state: StandardsState | None,
    *,
    now: int,
    stale_after_days: int,
    extra_problems: Sequence[str] = (),
) -> dict[str, object]:
    problems: list[str] = []
    for item in extra_problems:
        if item not in problems:
            problems.append(item)
    if state is not None:
        if state.run_problem is not None and state.run_problem not in problems:
            problems.append(state.run_problem)
        for item in state.command_problems:
            if item not in problems:
                problems.append(item)
    if state is None or (not state.standards and not state.projects):
        return {
            "schema_version": SCHEMA_VERSION,
            "generated_at": now,
            "stale_after_days": stale_after_days,
            "checked_at": None if state is None else state.checked_at,
            "standards": [],
            "projects": [],
            "problems": problems,
            "totals": None,
        }
    project_docs: list[dict[str, object]] = []
    summaries: list[dict[str, int]] = []
    for p in state.projects:
        results = [
            _project_result(s, p, now=now, stale_after_days=stale_after_days)
            for s in state.standards
        ]
        summary = project_totals(results)
        summaries.append(summary)
        project_docs.append(
            {
                "name": p.name,
                "repo": p.repo,
                "owner": p.owner,
                "kinds": list(p.kinds),
                "results": results,
                "totals": summary,
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now,
        "stale_after_days": stale_after_days,
        "checked_at": state.checked_at,
        "standards": [
            {
                "id": s.id,
                "title": s.title,
                "kinds": list(s.kinds),
                "description": s.description,
                "judged": s.judged,
            }
            for s in state.standards
        ],
        "projects": project_docs,
        "problems": problems,
        "totals": standards_totals(summaries, complete=not problems),
    }


def _serialize_result(res: StoredResult) -> dict[str, object]:
    return {"follows": res.follows, "checked_at": res.checked_at, "detail": res.detail}


def serialize_state(state: StandardsState) -> str:
    payload = {
        "store_version": STORE_VERSION,
        "checked_at": state.checked_at,
        "standards": [
            {
                "id": s.id,
                "title": s.title,
                "kinds": list(s.kinds),
                "description": s.description,
                "judged": s.judged,
            }
            for s in state.standards
        ],
        "projects": [
            {
                "name": p.name,
                "repo": p.repo,
                "owner": p.owner,
                "kinds": list(p.kinds),
                "results": {k: _serialize_result(v) for k, v in p.results.items()},
                "judgements": {k: _serialize_result(v) for k, v in p.judgements.items()},
                "exceptions": dict(p.exceptions),
            }
            for p in state.projects
        ],
        "command_problems": list(state.command_problems),
        "run_problem": state.run_problem,
    }
    return json.dumps(payload, allow_nan=False, indent=2) + "\n"


def _check_printable(value: object, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or not all(ch.isprintable() for ch in value):
        raise StoreError(f"invalid {label} in standards store")
    if not allow_empty and not value.strip():
        raise StoreError(f"empty {label} in standards store")
    return value


def _parse_stored_result(raw: object) -> StoredResult:
    if not isinstance(raw, dict) or raw.keys() != {"follows", "checked_at", "detail"}:
        raise StoreError("invalid stored result entry")
    follows, checked_at, detail = raw["follows"], raw["checked_at"], raw["detail"]
    if type(follows) is not bool or type(checked_at) is not int:
        raise StoreError("invalid stored result types")
    if detail is not None:
        detail = _check_printable(detail, "stored result detail", allow_empty=True)
    return StoredResult(follows=follows, checked_at=checked_at, detail=detail)


def _parse_stored_result_map(raw: object) -> dict[str, StoredResult]:
    if not isinstance(raw, dict):
        raise StoreError("invalid stored results mapping")
    parsed: dict[str, StoredResult] = {}
    for key, val in raw.items():
        parsed[_check_printable(key, "stored result key")] = _parse_stored_result(val)
    return parsed


def _parse_stored_standard(raw: object) -> StandardDef:
    if not isinstance(raw, dict) or raw.keys() != {"id", "title", "kinds", "description", "judged"}:
        raise StoreError("invalid stored standard")
    if type(raw["judged"]) is not bool or not isinstance(raw["kinds"], list):
        raise StoreError("invalid stored standard fields")
    kinds = tuple(_check_printable(k, "standard kind") for k in raw["kinds"])
    if len(set(kinds)) != len(kinds):
        raise StoreError("duplicate standard kind in standards store")
    return StandardDef(
        id=_check_printable(raw["id"], "standard id"),
        title=_check_printable(raw["title"], "standard title"),
        kinds=kinds,
        description=_check_printable(raw["description"], "standard description", allow_empty=True),
        judged=raw["judged"],
    )


def _parse_stored_project(raw: object) -> StoredProject:
    expected = {"name", "repo", "owner", "kinds", "results", "judgements", "exceptions"}
    if not isinstance(raw, dict) or raw.keys() != expected:
        raise StoreError("invalid stored project")
    if not isinstance(raw["kinds"], list) or not isinstance(raw["exceptions"], dict):
        raise StoreError("invalid stored project fields")
    kinds = tuple(_check_printable(k, "project kind") for k in raw["kinds"])
    if len(set(kinds)) != len(kinds):
        raise StoreError("duplicate project kind in standards store")
    exceptions = {
        _check_printable(k, "exception standard"): _check_printable(v, "exception reason")
        for k, v in raw["exceptions"].items()
    }
    return StoredProject(
        name=_check_printable(raw["name"], "project name"),
        repo=_check_printable(raw["repo"], "project repo"),
        owner=_check_printable(raw["owner"], "project owner"),
        kinds=kinds,
        results=_parse_stored_result_map(raw["results"]),
        judgements=_parse_stored_result_map(raw["judgements"]),
        exceptions=exceptions,
    )


def deserialize_state(raw: bytes) -> StandardsState:
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise StoreError(f"invalid standards store JSON: {exc}") from exc
    expected = {
        "store_version",
        "checked_at",
        "standards",
        "projects",
        "command_problems",
        "run_problem",
    }
    if not isinstance(data, dict) or data.keys() != expected:
        raise StoreError("invalid standards store structure")
    if type(data["store_version"]) is not int or data["store_version"] != STORE_VERSION:
        raise StoreError("unsupported standards store version")
    checked_at = data["checked_at"]
    if checked_at is not None and type(checked_at) is not int:
        raise StoreError("invalid checked_at in standards store")
    if not isinstance(data["standards"], list) or not isinstance(data["projects"], list):
        raise StoreError("invalid standards or projects list in standards store")
    command_problems = data["command_problems"]
    if not isinstance(command_problems, list):
        raise StoreError("invalid command_problems in standards store")
    parsed_problems = tuple(_check_printable(p, "command problem") for p in command_problems)
    run_problem = data["run_problem"]
    if run_problem is not None:
        run_problem = _check_printable(run_problem, "run problem")
    standards = tuple(_parse_stored_standard(s) for s in data["standards"])
    if len({s.id for s in standards}) != len(standards):
        raise StoreError("duplicate standard id in standards store")
    projects = tuple(_parse_stored_project(p) for p in data["projects"])
    if len({p.name for p in projects}) != len(projects):
        raise StoreError("duplicate project name in standards store")
    return StandardsState(
        checked_at=checked_at,
        standards=standards,
        projects=projects,
        command_problems=parsed_problems,
        run_problem=run_problem,
    )


def load_state(path: Path) -> StandardsState | None:
    try:
        raw = read_file(path, MAX_STORE_BYTES, private=True)
    except (OSError, ValueError) as exc:
        raise StoreError(str(exc)) from exc
    if raw is None:
        return None
    return deserialize_state(raw)


def save_state(path: Path, state: StandardsState) -> None:
    serialized = serialize_state(state)
    if len(serialized.encode("utf-8")) > MAX_STORE_BYTES:
        raise StoreError("standards state exceeds its size limit")
    replace_file(path, serialized, durable=True)
