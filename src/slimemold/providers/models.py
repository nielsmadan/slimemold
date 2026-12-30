import contextlib
import http.client
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, override

from slimemold.runtime.events import printable
from slimemold.runtime.files import acquire_lock, read_file, replace_file

NAME = "models.json"
LOCK = "models.lock"
API_URL = "https://artificialanalysis.ai/api/v2/language/models/free"
API_KEY_ENV = "ARTIFICIAL_ANALYSIS_KEY"
SOURCE_NAME = "Artificial Analysis"
SOURCE_URL = "https://artificialanalysis.ai"
COST_NOTE = "Costs are API prices of a benchmark task, not subscription costs."
SCHEMA_VERSION = 1
TIMEOUT = 30.0
TOTAL_TIMEOUT = 90.0
MAX_PAGES = 50
MAX_PAGE_BYTES = 16 * 1024 * 1024
CHUNK_BYTES = 65536
MAX_STORE_BYTES = 16 * 1024 * 1024
MAX_PROBLEM_LEN = 300
LOCK_WAIT_SECONDS = 5.0
RETRY_SECS = 7200
EFFORT_RE = re.compile(r"\b(minimal|low|medium|high|xhigh|max)\b", re.IGNORECASE)
LOCAL_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

type Number = int | float


class ModelsError(ValueError):
    pass


@dataclass(frozen=True)
class ModelRecord:
    name: str | None
    slug: str | None
    release_slug: str | None
    creator: str
    effort: str | None
    score: Number | None
    cost_per_task_usd: Number | None


@dataclass(frozen=True)
class ModelsState:
    fetched_at: int | None
    index_version: str | None
    problem: str | None
    models: tuple[ModelRecord, ...]


@dataclass(frozen=True)
class ProfileRow:
    profile: str
    level: str | None
    provider: str | None
    model: str
    effort: str


@dataclass(frozen=True)
class FetchResult:
    models: tuple[ModelRecord, ...]
    index_version: str | None


def norm(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def _clean_text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _finite_number(value: object) -> Number | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def _clean_version(value: object) -> str | None:
    text = _clean_text(value)
    if text is not None:
        return text
    number = _finite_number(value)
    return str(number) if number is not None else None


def _strip_effort_suffix(text: str, effort: str | None) -> str:
    if not effort:
        return text
    cleaned = re.sub(rf"[-_\s]+{re.escape(effort)}$", "", text, flags=re.IGNORECASE)
    return cleaned if cleaned else text


def _strip_paren(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s*\([^)]*\)\s*$", "", text).strip()


def _safe_message(text: str, *, secret: str | None = None) -> str:
    if secret:
        text = text.replace(secret, "[redacted]")
    return printable(text)


def _one_sentence(text: str, *, secret: str | None = None) -> str:
    collapsed = " ".join(text.split())
    cleaned = _safe_message(collapsed, secret=secret)[:MAX_PROBLEM_LEN].rstrip()
    if not cleaned:
        return "Models refresh failed."
    if cleaned[-1] not in ".!?":
        cleaned = f"{cleaned}."
    return cleaned


def effort_of(rec: Mapping[str, object]) -> str | None:
    effort = rec.get("effort")
    if isinstance(effort, dict):
        slug = _clean_text(effort.get("slug"))
        if slug is not None:
            return slug.lower()
    name = rec.get("name")
    if isinstance(name, str):
        paren = re.search(r"\(([^)]*)\)\s*$", name)
        hit = EFFORT_RE.search(paren.group(1)) if paren else None
        if hit is not None:
            return hit.group(1).lower()
    return None


def flatten_api(rec: Mapping[str, object]) -> ModelRecord:
    effort = effort_of(rec)
    slug = _clean_text(rec.get("slug"))
    creator_obj = rec.get("model_creator")
    creator_name = _clean_text(creator_obj.get("name")) if isinstance(creator_obj, dict) else None
    evals = rec.get("evaluations")
    score = (
        _finite_number(evals.get("artificial_analysis_intelligence_index"))
        if isinstance(evals, dict)
        else None
    )
    cost_obj = rec.get("artificial_analysis_intelligence_index_cost")
    per_task = cost_obj.get("cost_per_task") if isinstance(cost_obj, dict) else None
    cost = _finite_number(per_task.get("total_cost")) if isinstance(per_task, dict) else None
    return ModelRecord(
        name=_clean_text(rec.get("name")),
        slug=slug,
        release_slug=_strip_effort_suffix(slug, effort) if slug is not None else None,
        creator=norm(creator_name),
        effort=effort,
        score=score,
        cost_per_task_usd=cost,
    )


def _record_matches(
    record: ModelRecord, candidate_norms: set[str], target_norm: str, target_effort: str
) -> bool:
    if record.effort != target_effort:
        return False
    base = record.release_slug or _strip_paren(record.name)
    if base and norm(base) in candidate_norms:
        return True
    return bool(record.slug and norm(record.slug) == target_norm)


def match_model(model: str, effort: str, records: Sequence[ModelRecord]) -> ModelRecord | None:
    target_effort = effort.strip().lower()
    target_norm = norm(model)
    if not target_norm or not target_effort:
        return None
    stripped_norm = norm(_strip_effort_suffix(model.strip(), target_effort))
    candidate_norms = {n for n in (target_norm, stripped_norm) if n}
    matches = [
        record
        for record in records
        if _record_matches(record, candidate_norms, target_norm, target_effort)
    ]
    return matches[0] if len(matches) == 1 else None


def _beaten_sort_key(
    record: ModelRecord,
) -> tuple[float, float, str, str]:
    assert record.score is not None and record.cost_per_task_usd is not None  # noqa: S101
    return (
        -float(record.score),
        float(record.cost_per_task_usd),
        record.release_slug or record.name or "",
        record.effort or "",
    )


def beaten_by_for(
    creator: str | None,
    score: Number | None,
    cost_per_task_usd: Number | None,
    records: Sequence[ModelRecord],
) -> dict[str, object] | None:
    if not creator or score is None or cost_per_task_usd is None:
        return None
    target_creator = norm(creator)
    if not target_creator:
        return None
    better = [
        record
        for record in records
        if record.creator == target_creator
        and record.score is not None
        and record.cost_per_task_usd is not None
        and record.score > score
        and record.cost_per_task_usd < cost_per_task_usd
    ]
    if not better:
        return None
    best = min(better, key=_beaten_sort_key)
    return {
        "model": best.release_slug or _strip_paren(best.name) or best.name,
        "effort": best.effort,
        "score": best.score,
        "cost_per_task_usd": best.cost_per_task_usd,
    }


def join_profiles(
    profiles: Sequence[tuple[str, str, str]],
    levels: Mapping[str, Mapping[str, str]],
) -> list[ProfileRow]:
    rows: list[ProfileRow] = []
    for profile_name, bare_model, effort in profiles:
        assignments = [
            (level_name, subscription)
            for level_name, mapping in levels.items()
            for subscription, assigned in mapping.items()
            if assigned == profile_name
        ]
        if assignments:
            rows.extend(
                ProfileRow(profile_name, level_name, subscription, bare_model, effort)
                for level_name, subscription in assignments
            )
        else:
            rows.append(ProfileRow(profile_name, None, None, bare_model, effort))
    return rows


def project_document(
    state: ModelsState | None,
    profiles: Sequence[ProfileRow],
    *,
    now: int,
    problem_override: str | None = None,
) -> dict[str, object]:
    if problem_override is not None:
        status = "unread"
        problem: str | None = _one_sentence(problem_override)
        fetched_at: int | None = None
        index_version: str | None = None
        records: tuple[ModelRecord, ...] = ()
    elif state is None:
        status = "off"
        problem = None
        fetched_at = None
        index_version = None
        records = ()
    elif state.fetched_at is None:
        status = "unread"
        problem = state.problem
        fetched_at = None
        index_version = None
        records = ()
    else:
        status = "ok"
        problem = state.problem
        fetched_at = state.fetched_at
        index_version = state.index_version
        records = state.models

    projected_profiles: list[dict[str, object]] = []
    for row in profiles:
        matched = match_model(row.model, row.effort, records) if status == "ok" else None
        score = matched.score if matched is not None else None
        cost = matched.cost_per_task_usd if matched is not None else None
        beaten = (
            beaten_by_for(matched.creator, score, cost, records)
            if matched is not None and row.level is not None
            else None
        )
        projected_profiles.append(
            {
                "profile": row.profile,
                "level": row.level,
                "provider": row.provider,
                "model": row.model,
                "effort": row.effort,
                "score": score,
                "cost_per_task_usd": cost,
                "beaten_by": beaten,
            }
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now,
        "status": status,
        "problem": problem,
        "source": {"name": SOURCE_NAME, "url": SOURCE_URL},
        "fetched_at": fetched_at,
        "index_version": index_version,
        "profiles": projected_profiles,
    }


def apply_fetch_success(result: FetchResult, *, now: int) -> ModelsState:
    return ModelsState(
        fetched_at=now,
        index_version=result.index_version,
        problem=None,
        models=result.models,
    )


def apply_fetch_failure(
    previous: ModelsState | None, problem: str, *, secret: str | None = None
) -> ModelsState:
    message = _one_sentence(problem, secret=secret)
    if previous is None:
        return ModelsState(fetched_at=None, index_version=None, problem=message, models=())
    return replace(previous, problem=message)


def _reject_constant(value: str) -> object:
    raise ValueError(f"invalid JSON constant: {value}")


def _encode_record(record: ModelRecord) -> dict[str, object]:
    return {
        "name": record.name,
        "slug": record.slug,
        "release_slug": record.release_slug,
        "creator": record.creator,
        "effort": record.effort,
        "score": record.score,
        "cost_per_task_usd": record.cost_per_task_usd,
    }


def _decode_record(raw: object) -> ModelRecord:
    expected = {"name", "slug", "release_slug", "creator", "effort", "score", "cost_per_task_usd"}
    if not isinstance(raw, dict) or raw.keys() != expected:
        raise ModelsError("Stored models record has an unexpected shape.")
    creator = raw["creator"]
    if not isinstance(creator, str):
        raise ModelsError("Stored models record has an invalid creator.")
    for field_name in ("name", "slug", "release_slug", "effort"):
        val = raw[field_name]
        if val is not None and not isinstance(val, str):
            raise ModelsError(f"Stored models record has an invalid {field_name}.")
    score = raw["score"]
    cost = raw["cost_per_task_usd"]
    if score is not None and _finite_number(score) is None:
        raise ModelsError("Stored models record has an invalid score.")
    if cost is not None and _finite_number(cost) is None:
        raise ModelsError("Stored models record has an invalid cost.")
    return ModelRecord(
        name=raw["name"],
        slug=raw["slug"],
        release_slug=raw["release_slug"],
        creator=creator,
        effort=raw["effort"],
        score=score,
        cost_per_task_usd=cost,
    )


def serialize_state(state: ModelsState) -> str:
    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "attempted": True,
        "fetched_at": state.fetched_at,
        "index_version": state.index_version,
        "problem": state.problem,
        "models": [_encode_record(record) for record in state.models],
    }
    return json.dumps(payload, allow_nan=False) + "\n"


def deserialize_state(raw: bytes) -> ModelsState:
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ModelsError("Stored models data is not valid JSON.") from exc
    expected = {"schema_version", "attempted", "fetched_at", "index_version", "problem", "models"}
    if not isinstance(data, dict) or data.keys() != expected:
        raise ModelsError("Stored models data has an unexpected shape.")
    if type(data["schema_version"]) is not int or data["schema_version"] != SCHEMA_VERSION:
        raise ModelsError("Stored models data has an unsupported schema version.")
    if data["attempted"] is not True:
        raise ModelsError("Stored models data has an invalid attempted marker.")
    fetched_at = data["fetched_at"]
    if fetched_at is not None:
        if type(fetched_at) is not int:
            raise ModelsError("Stored models data has an invalid fetched_at timestamp.")
        try:
            datetime.fromtimestamp(fetched_at, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
        except (OverflowError, OSError, ValueError) as exc:
            raise ModelsError("Stored models data has an invalid fetched_at timestamp.") from exc
    index_version = data["index_version"]
    if index_version is not None and not isinstance(index_version, str):
        raise ModelsError("Stored models data has an invalid index_version.")
    problem = data["problem"]
    if problem is not None and not isinstance(problem, str):
        raise ModelsError("Stored models data has an invalid problem.")
    models_raw = data["models"]
    if not isinstance(models_raw, list):
        raise ModelsError("Stored models data has an invalid models list.")
    return ModelsState(
        fetched_at=fetched_at,
        index_version=index_version,
        problem=problem,
        models=tuple(_decode_record(item) for item in models_raw),
    )


def load_state(directory: Path) -> ModelsState | None:
    try:
        raw = read_file(directory / NAME, MAX_STORE_BYTES, private=True)
    except (OSError, ValueError) as exc:
        raise ModelsError("Stored models file could not be read.") from exc
    if raw is None:
        return None
    return deserialize_state(raw)


def save_state(directory: Path, state: ModelsState) -> None:
    serialized = serialize_state(state)
    if len(serialized.encode("utf-8")) > MAX_STORE_BYTES:
        raise ModelsError("Models data exceeds its size limit.")
    replace_file(directory / NAME, serialized, durable=True)


@contextlib.contextmanager
def state_lock(directory: Path, *, wait: float = LOCK_WAIT_SECONDS) -> Iterator[int]:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        acquire_lock(fd, wait=wait)
        yield fd
    finally:
        os.close(fd)


def record_attempt(lock_fd: int, now: float) -> None:
    # Older versions refuse unknown keys in models.json, so the lock file's mtime holds the time.
    os.utime(lock_fd, (now, now))


def last_attempt(directory: Path) -> float | None:
    try:
        return (directory / LOCK).lstat().st_mtime
    except OSError:
        return None


def seconds_until_due(
    fetched_at: float | None,
    attempted_at: float | None,
    *,
    now: float,
    interval_secs: float,
    retry_secs: float,
) -> float:
    waits = [
        since + span - now
        for since, span in ((fetched_at, interval_secs), (attempted_at, retry_secs))
        if since is not None and since <= now
    ]
    return max([0.0, *waits])


def refresh_due_in(
    directory: Path, *, now: float, interval_secs: float, retry_secs: float
) -> float:
    try:
        state = load_state(directory)
    except ModelsError:
        state = None
    return seconds_until_due(
        state.fetched_at if state is not None else None,
        last_attempt(directory),
        now=now,
        interval_secs=interval_secs,
        retry_secs=retry_secs,
    )


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        origin = urllib.parse.urlsplit(req.full_url)
        target = urllib.parse.urlsplit(newurl)
        if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
            raise ModelsError("Artificial Analysis redirected to another origin.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _validate_base_url(base_url: str, *, allow_insecure_local: bool) -> None:
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme == "https" and parsed.hostname:
        return
    if allow_insecure_local and parsed.scheme == "http" and parsed.hostname in LOCAL_HOSTS:
        return
    raise ModelsError("Artificial Analysis URL must use HTTPS.")


def _page_url(base_url: str, page: int) -> str:
    separator = "&" if "?" in base_url else "?"
    return f"{base_url}{separator}page={page}"


def _extract_versions(
    body: Mapping[str, object], raw_items: Sequence[Mapping[str, object]]
) -> set[str]:
    top = _clean_version(body.get("intelligence_index_version"))
    if top is not None:
        return {top}
    return {
        version
        for item in raw_items
        if (version := _clean_version(item.get("intelligence_index_version"))) is not None
    }


def _parse_page(raw: bytes) -> tuple[list[ModelRecord], bool, set[str]]:
    try:
        body = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ModelsError("Artificial Analysis returned invalid JSON.") from exc
    if not isinstance(body, dict):
        raise ModelsError("Artificial Analysis returned an unexpected response.")
    data = body.get("data")
    pagination = body.get("pagination")
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ModelsError("Artificial Analysis returned an unexpected response.")
    if not isinstance(pagination, dict) or type(pagination.get("has_more")) is not bool:
        raise ModelsError("Artificial Analysis returned an unexpected pagination object.")
    records = [flatten_api(item) for item in data]
    versions = _extract_versions(body, data)
    return records, pagination["has_more"], versions


def _fetch_page(
    opener: urllib.request.OpenerDirector,
    url: str,
    api_key: str,
    timeout: float,
    deadline: float,
) -> bytes:
    headers = {
        "x-api-key": api_key,
        "Accept": "application/json",
        "User-Agent": "slimemold",
    }
    try:
        request = urllib.request.Request(url, headers=headers)  # noqa: S310
        with opener.open(request, timeout=timeout) as response:
            reply = bytearray()
            while True:
                if time.monotonic() >= deadline:
                    raise ModelsError("Artificial Analysis refresh timed out.")
                chunk = response.read(min(CHUNK_BYTES, MAX_PAGE_BYTES + 1 - len(reply)))
                if not chunk:
                    break
                reply.extend(chunk)
                if len(reply) > MAX_PAGE_BYTES:
                    raise ModelsError("Artificial Analysis response exceeded the size limit.")
            if getattr(response, "length", None):
                raise ModelsError("Artificial Analysis response was incomplete.")
            return bytes(reply)
    except urllib.error.HTTPError as exc:
        with contextlib.suppress(Exception):
            exc.close()
        if exc.code == http.HTTPStatus.TOO_MANY_REQUESTS:
            raise ModelsError("Artificial Analysis rate limited the refresh (HTTP 429).") from None
        if exc.code in (http.HTTPStatus.UNAUTHORIZED, http.HTTPStatus.FORBIDDEN):
            raise ModelsError(
                f"Artificial Analysis rejected the API key (HTTP {exc.code})."
            ) from None
        raise ModelsError(f"Artificial Analysis returned HTTP {exc.code}.") from None
    except (OSError, http.client.HTTPException) as exc:
        raise ModelsError(
            f"Artificial Analysis could not be reached ({type(exc).__name__})."
        ) from None
    except ModelsError:
        raise
    except ValueError:
        raise ModelsError("Artificial Analysis request could not be built.") from None


def fetch_models(
    api_key: str,
    *,
    base_url: str = API_URL,
    total_timeout: float = TOTAL_TIMEOUT,
    max_pages: int = MAX_PAGES,
    allow_insecure_local: bool = False,
) -> FetchResult:
    _validate_base_url(base_url, allow_insecure_local=allow_insecure_local)
    handlers: list[urllib.request.BaseHandler] = [_SameOriginRedirectHandler()]
    if allow_insecure_local:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    deadline = time.monotonic() + total_timeout
    records: list[ModelRecord] = []
    versions: set[str] = set()
    page = 1
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ModelsError("Artificial Analysis refresh timed out.")
        reply = _fetch_page(
            opener, _page_url(base_url, page), api_key, min(TIMEOUT, remaining), deadline
        )
        page_records, has_more, page_versions = _parse_page(reply)
        if time.monotonic() >= deadline:
            raise ModelsError("Artificial Analysis refresh timed out.")
        records.extend(page_records)
        versions.update(page_versions)
        if not has_more:
            index_version = next(iter(versions)) if len(versions) == 1 else None
            return FetchResult(tuple(records), index_version)
        if page >= max_pages:
            raise ModelsError(f"Artificial Analysis pagination exceeded {max_pages} pages.")
        page += 1
