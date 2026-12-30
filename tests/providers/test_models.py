import time
import urllib.request
from dataclasses import replace
from typing import Any, Self

import pytest

from slimemold.providers import models

BASE_RECORD = models.ModelRecord(
    name="Acme Alpha (High)",
    slug="acme-alpha-high",
    release_slug="acme-alpha",
    creator="acme",
    effort="high",
    score=50.0,
    cost_per_task_usd=0.5,
)


def _record(**changes: Any) -> models.ModelRecord:
    if "cost" in changes:
        changes["cost_per_task_usd"] = changes.pop("cost")
    return replace(BASE_RECORD, **changes)


def test_norm_strips_punctuation_and_lowercases() -> None:
    assert models.norm("Acme-Alpha 2.1_Pro") == "acmealpha21pro"
    assert models.norm(None) == ""


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"effort": {"slug": "XHigh"}, "name": "Acme Alpha (low)"}, "xhigh"),
        ({"name": "Acme Alpha (Adaptive Reasoning, Max Effort)"}, "max"),
        ({"name": "Acme Alpha (medium)"}, "medium"),
        ({"name": "Acme Alpha"}, None),
        ({"effort": "high", "name": "Acme Alpha"}, None),
    ],
)
def test_effort_of_prefers_slug_then_trailing_parentheses(
    raw: dict[str, object], expected: str | None
) -> None:
    assert models.effort_of(raw) == expected


def test_flatten_api_reads_fields_and_preserves_missing_as_none() -> None:
    rec = models.flatten_api(
        {
            "name": "Acme Alpha (High)",
            "slug": "acme-alpha-high",
            "model_creator": {"name": "Acme Labs"},
            "effort": {"slug": "high"},
            "evaluations": {"artificial_analysis_intelligence_index": 64.2},
            "artificial_analysis_intelligence_index_cost": {"cost_per_task": {"total_cost": 0.42}},
        }
    )
    assert rec == models.ModelRecord(
        name="Acme Alpha (High)",
        slug="acme-alpha-high",
        release_slug="acme-alpha",
        creator="acmelabs",
        effort="high",
        score=64.2,
        cost_per_task_usd=0.42,
    )

    missing = models.flatten_api(
        {
            "name": "Acme Sparse",
            "slug": "acme-sparse",
            "evaluations": {"artificial_analysis_intelligence_index": float("nan")},
            "artificial_analysis_intelligence_index_cost": {"cost_per_task": {"total_cost": True}},
        }
    )
    assert missing.score is None
    assert missing.cost_per_task_usd is None
    assert missing.creator == ""
    assert missing.effort is None


def test_flatten_api_preserves_explicit_zero() -> None:
    rec = models.flatten_api(
        {
            "slug": "acme-free-low",
            "effort": {"slug": "low"},
            "evaluations": {"artificial_analysis_intelligence_index": 0},
            "artificial_analysis_intelligence_index_cost": {"cost_per_task": {"total_cost": 0.0}},
        }
    )
    assert rec.score == 0
    assert rec.cost_per_task_usd == 0.0


@pytest.mark.parametrize(
    ("model", "effort", "records", "expected_slug"),
    [
        (
            "acme-alpha-2.1",
            "high",
            [_record(slug="acme-alpha-2-1-high", release_slug="acme-alpha-2-1", effort="high")],
            "acme-alpha-2-1-high",
        ),
        (
            "acme-alpha-high",
            "high",
            [_record(slug="acme-alpha-high", release_slug="acme-alpha", effort="high")],
            "acme-alpha-high",
        ),
        (
            "acme-alpha-high",
            "high",
            [_record(slug="acme-alpha", release_slug="acme-alpha", effort="high")],
            "acme-alpha",
        ),
        (
            "acme-alpha",
            "high",
            [
                _record(slug="acme-alpha-high", release_slug="acme-alpha", effort="high"),
                _record(slug="acme.alpha-high", release_slug="acme.alpha", effort="high"),
            ],
            None,
        ),
        (
            "acme-alpha",
            "high",
            [_record(slug="acme-alpha-low", release_slug="acme-alpha", effort="low")],
            None,
        ),
        (
            "acme-alpha-high",
            "low",
            [_record(slug="acme-alpha-low", release_slug="acme-alpha", effort="low")],
            None,
        ),
        (
            "acme-alpha-high",
            "high",
            [_record(slug="acme-alpha-high", release_slug="acme-alpha", effort=None)],
            None,
        ),
    ],
)
def test_match_model_exact_normalized_and_ambiguous(
    model: str,
    effort: str,
    records: list[models.ModelRecord],
    expected_slug: str | None,
) -> None:
    matched = models.match_model(model, effort, records)
    assert (matched.slug if matched is not None else None) == expected_slug


def test_match_model_falls_back_to_name_when_slug_missing() -> None:
    rec = _record(name="Acme Alpha (medium)", slug=None, release_slug=None, effort="medium")
    assert models.match_model("acme-alpha", "medium", [rec]) == rec


def test_beaten_by_picks_best_same_provider_strictly_better_and_cheaper() -> None:
    records = [
        _record(slug="acme-slow-high", release_slug="acme-slow", effort="high", score=50, cost=0.5),
        _record(
            slug="other-best-high",
            release_slug="other-best",
            creator="other",
            effort="high",
            score=90,
            cost=0.1,
        ),
        _record(
            slug="acme-same-score",
            release_slug="acme-same-score",
            effort="high",
            score=50,
            cost=0.2,
        ),
        _record(
            slug="acme-same-cost",
            release_slug="acme-same-cost",
            effort="high",
            score=70,
            cost=0.5,
        ),
        _record(
            slug="acme-better-mid",
            release_slug="acme-better",
            effort="medium",
            score=62,
            cost=0.4,
        ),
        _record(
            slug="acme-best-low",
            release_slug="acme-best",
            effort="low",
            score=65,
            cost=0.35,
        ),
        _record(
            slug="acme-best-tie-cheaper",
            release_slug="acme-best-tie",
            effort="low",
            score=65,
            cost=0.25,
        ),
    ]
    assert models.beaten_by_for("Acme", 50, 0.5, records) == {
        "model": "acme-best-tie",
        "effort": "low",
        "score": 65,
        "cost_per_task_usd": 0.25,
    }
    assert models.beaten_by_for(None, 50, 0.5, records) is None
    assert models.beaten_by_for("", 50, 0.5, records) is None
    assert models.beaten_by_for("acme", None, 0.5, records) is None
    assert models.beaten_by_for("acme", 50, None, records) is None


def test_beaten_by_strips_parenthesized_effort_from_name_fallback() -> None:
    records = [
        _record(name="Acme Better (high)", slug=None, release_slug=None, score=80, cost=0.2),
    ]
    assert models.beaten_by_for("acme", 50, 0.5, records) == {
        "model": "Acme Better",
        "effort": "high",
        "score": 80,
        "cost_per_task_usd": 0.2,
    }


def test_join_profiles_preserves_order_expands_levels_and_marks_unassigned() -> None:
    profiles = [
        ("alpha", "acme-a", "low"),
        ("beta", "acme-b", "high"),
        ("gamma", "acme-g", "medium"),
    ]
    levels = {
        "mid": {"acme": "beta"},
        "low": {"acme": "beta"},
    }
    assert models.join_profiles(profiles, levels) == [
        models.ProfileRow("alpha", None, None, "acme-a", "low"),
        models.ProfileRow("beta", "mid", "acme", "acme-b", "high"),
        models.ProfileRow("beta", "low", "acme", "acme-b", "high"),
        models.ProfileRow("gamma", None, None, "acme-g", "medium"),
    ]


def test_project_document_states_and_failure_retention() -> None:
    rows = [
        models.ProfileRow("assigned", "high", "acme", "acme-a", "high"),
        models.ProfileRow("unassigned", None, None, "acme-a", "high"),
        models.ProfileRow("unknown", "low", "acme", "missing-model", "low"),
    ]
    off = models.project_document(None, rows, now=100)
    assert off == {
        "schema_version": 1,
        "generated_at": 100,
        "status": "off",
        "problem": None,
        "source": {"name": "Artificial Analysis", "url": "https://artificialanalysis.ai"},
        "fetched_at": None,
        "index_version": None,
        "profiles": [
            {
                "profile": "assigned",
                "level": "high",
                "provider": "acme",
                "model": "acme-a",
                "effort": "high",
                "score": None,
                "cost_per_task_usd": None,
                "beaten_by": None,
            },
            {
                "profile": "unassigned",
                "level": None,
                "provider": None,
                "model": "acme-a",
                "effort": "high",
                "score": None,
                "cost_per_task_usd": None,
                "beaten_by": None,
            },
            {
                "profile": "unknown",
                "level": "low",
                "provider": "acme",
                "model": "missing-model",
                "effort": "low",
                "score": None,
                "cost_per_task_usd": None,
                "beaten_by": None,
            },
        ],
    }

    placeholder = "placeholder-value"
    unread_state = models.apply_fetch_failure(
        None, f"{placeholder} failed\nline two", secret=placeholder
    )
    unread = models.project_document(unread_state, rows, now=110)
    assert unread["status"] == "unread"
    assert unread["fetched_at"] is None
    assert unread["problem"] == "[redacted] failed line two."
    assert placeholder not in str(unread["problem"])

    result = models.FetchResult(
        models=(
            _record(slug="acme-a-high", release_slug="acme-a", effort="high", score=40, cost=0.8),
            _record(slug="acme-b-mid", release_slug="acme-b", effort="medium", score=55, cost=0.3),
        ),
        index_version="v1.2",
    )
    ok_state = models.apply_fetch_success(result, now=120)
    ok = models.project_document(ok_state, rows, now=130)
    assert ok["status"] == "ok"
    assert ok["fetched_at"] == 120
    assert ok["index_version"] == "v1.2"
    assert ok["problem"] is None
    profiles = ok["profiles"]
    assert isinstance(profiles, list)
    assert profiles[0]["score"] == 40
    assert profiles[0]["cost_per_task_usd"] == 0.8
    assert profiles[0]["beaten_by"] == {
        "model": "acme-b",
        "effort": "medium",
        "score": 55,
        "cost_per_task_usd": 0.3,
    }
    assert profiles[1]["level"] is None
    assert profiles[1]["provider"] is None
    assert profiles[1]["score"] == 40
    assert profiles[1]["beaten_by"] is None
    assert profiles[2]["score"] is None
    assert profiles[2]["cost_per_task_usd"] is None

    degraded_state = models.apply_fetch_failure(ok_state, "HTTP 429 rate limited")
    degraded = models.project_document(degraded_state, rows, now=140)
    assert degraded["status"] == "ok"
    assert degraded["fetched_at"] == 120
    assert degraded["index_version"] == "v1.2"
    assert degraded["problem"] == "HTTP 429 rate limited."
    assert degraded["profiles"] == ok["profiles"]


def test_project_document_matches_beaten_by_on_source_creator_not_subscription() -> None:
    rows = [
        models.ProfileRow("routed-high", "high", "aggregator", "acme-a", "high"),
        models.ProfileRow("unassigned", None, None, "acme-a", "high"),
    ]
    state = models.apply_fetch_success(
        models.FetchResult(
            models=(
                _record(
                    slug="acme-a-high",
                    release_slug="acme-a",
                    creator="acme",
                    effort="high",
                    score=40,
                    cost=0.8,
                ),
                _record(
                    slug="acme-b-mid",
                    release_slug="acme-b",
                    creator="acme",
                    effort="medium",
                    score=55,
                    cost=0.3,
                ),
                _record(
                    slug="other-c-high",
                    release_slug="other-c",
                    creator="other",
                    effort="high",
                    score=90,
                    cost=0.1,
                ),
            ),
            index_version="v1.2",
        ),
        now=120,
    )
    doc = models.project_document(state, rows, now=130)
    profiles = doc["profiles"]
    assert isinstance(profiles, list)
    assert profiles[0]["beaten_by"] == {
        "model": "acme-b",
        "effort": "medium",
        "score": 55,
        "cost_per_task_usd": 0.3,
    }
    assert profiles[1]["beaten_by"] is None


def test_serialize_round_trip_and_rejects_bad_state() -> None:
    state = models.apply_fetch_success(
        models.FetchResult(
            models=(_record(slug="acme-a-high", release_slug="acme-a", effort="high"),),
            index_version="v2.0",
        ),
        now=1700000000,
    )
    raw = models.serialize_state(state).encode("utf-8")
    assert models.deserialize_state(raw) == state

    for bad in (
        b"not json",
        b"{}",
        b'{"schema_version": 2, "attempted": true, "fetched_at": null, "index_version": null, "problem": null, "models": []}',
        b'{"schema_version": 1, "attempted": false, "fetched_at": null, "index_version": null, "problem": null, "models": []}',
        b'{"schema_version": 1, "attempted": true, "fetched_at": true, "index_version": null, "problem": null, "models": []}',
        b'{"schema_version": 1, "attempted": true, "fetched_at": 1800000000000, "index_version": null, "problem": null, "models": []}',
        (
            b'{"schema_version": 1, "attempted": true, "fetched_at": 1700000000, '
            b'"index_version": null, "problem": null, "models": ['
            b'{"name": "Acme", "slug": "acme", "release_slug": "acme", "creator": "acme", '
            b'"effort": "high", "score": '
            + str(10**330).encode()
            + b', "cost_per_task_usd": 0.5}]}'
        ),
        (
            b'{"schema_version": 1, "attempted": true, "fetched_at": 1700000000, '
            b'"index_version": null, "problem": null, "models": ['
            b'{"name": "Acme", "slug": "acme", "release_slug": "acme", "creator": "acme", '
            b'"effort": "high", "score": 50.0, "cost_per_task_usd": '
            + str(10**330).encode()
            + b"}]}"
        ),
    ):
        with pytest.raises(models.ModelsError):
            models.deserialize_state(bad)


def test_flatten_api_and_version_treat_huge_int_as_none() -> None:
    huge = 10**330
    rec = models.flatten_api(
        {
            "slug": "acme-huge-high",
            "effort": {"slug": "high"},
            "evaluations": {"artificial_analysis_intelligence_index": huge},
            "artificial_analysis_intelligence_index_cost": {"cost_per_task": {"total_cost": huge}},
        }
    )
    assert rec.score is None
    assert rec.cost_per_task_usd is None
    _, _, versions = models._parse_page(
        b'{"intelligence_index_version": '
        + str(huge).encode()
        + b', "data": [], "pagination": {"has_more": false}}'
    )
    assert versions == set()


def test_parse_page_extracts_per_record_version_and_rejects_bad_pagination() -> None:
    records, has_more, versions = models._parse_page(
        b'{"data": [{"slug": "acme-a-high", "effort": {"slug": "high"}, '
        b'"intelligence_index_version": "v4.0"}], "pagination": {"has_more": false}}'
    )
    assert len(records) == 1
    assert has_more is False
    assert versions == {"v4.0"}

    _, _, numeric_versions = models._parse_page(
        b'{"intelligence_index_version": 4.2, "data": [], "pagination": {"has_more": false}}'
    )
    assert numeric_versions == {"4.2"}

    _, _, bool_versions = models._parse_page(
        b'{"intelligence_index_version": true, "data": [], "pagination": {"has_more": false}}'
    )
    assert bool_versions == set()

    for bad_page in (
        b"[]",
        b'{"data": "oops", "pagination": {"has_more": false}}',
        b'{"data": [], "pagination": {"has_more": "yes"}}',
        b"not-json",
    ):
        with pytest.raises(models.ModelsError):
            models._parse_page(bad_page)


def test_fetch_models_enforces_total_timeout_and_max_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeResponse:
        def __init__(self, payload: bytes, length: int | None = None) -> None:
            self._payload = payload
            self._pos = 0
            self.length = length

        def read(self, limit: int) -> bytes:
            if self._pos >= len(self._payload):
                return b""
            chunk = self._payload[self._pos : self._pos + limit]
            self._pos += len(chunk)
            return chunk

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class _FakeOpener:
        def __init__(self, payload: bytes, length: int | None = None) -> None:
            self._payload = payload
            self._length = length

        def open(self, _req: object, timeout: float) -> _FakeResponse:
            return _FakeResponse(self._payload, self._length)

    more = b'{"intelligence_index_version": "v1", "data": [], "pagination": {"has_more": true}}'
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_handlers: _FakeOpener(more))
    with pytest.raises(models.ModelsError, match="exceeded 2 pages"):
        models.fetch_models(
            "placeholder",
            base_url="http://127.0.0.1:9/api",
            max_pages=2,
            allow_insecure_local=True,
        )

    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *_handlers: _FakeOpener(b"{}", length=10),
    )
    with pytest.raises(models.ModelsError, match="incomplete"):
        models.fetch_models(
            "placeholder",
            base_url="http://127.0.0.1:9/api",
            allow_insecure_local=True,
        )

    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *_handlers: _FakeOpener(b"x" * (models.MAX_PAGE_BYTES + 1)),
    )
    with pytest.raises(models.ModelsError, match="size limit"):
        models.fetch_models(
            "placeholder",
            base_url="http://127.0.0.1:9/api",
            allow_insecure_local=True,
        )

    with pytest.raises(models.ModelsError, match="timed out"):
        models.fetch_models(
            "placeholder",
            base_url="http://127.0.0.1:9/api",
            total_timeout=0.0,
            allow_insecure_local=True,
        )

    def _raise_bad_header(_self: object, _req: object, timeout: float) -> _FakeResponse:
        raise ValueError("invalid header")

    monkeypatch.setattr(_FakeOpener, "open", _raise_bad_header)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_handlers: _FakeOpener(b""))
    with pytest.raises(models.ModelsError, match="could not be built"):
        models.fetch_models(
            "bad\r\nkey",
            base_url="http://127.0.0.1:9/api",
            allow_insecure_local=True,
        )


def test_fetch_models_rejects_late_last_page(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0, 0.5, 0.6, 0.7, 1.5]
    calls = 0

    def fake_monotonic() -> float:
        nonlocal calls
        value = clock[min(calls, len(clock) - 1)]
        calls += 1
        return value

    monkeypatch.setattr(time, "monotonic", fake_monotonic)

    class _LastPageResponse:
        length = None

        def __init__(self) -> None:
            self._done = False

        def read(self, _limit: int) -> bytes:
            if self._done:
                return b""
            self._done = True
            return (
                b'{"intelligence_index_version": "v1", "data": [], '
                b'"pagination": {"has_more": false}}'
            )

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class _Opener:
        def open(self, _req: object, timeout: float) -> _LastPageResponse:
            return _LastPageResponse()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_handlers: _Opener())
    with pytest.raises(models.ModelsError, match="timed out"):
        models.fetch_models(
            "placeholder",
            base_url="http://127.0.0.1:9/api",
            total_timeout=1.0,
            allow_insecure_local=True,
        )


def test_fetch_models_stops_slow_chunked_read(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0, 0.5, 0.6, 1.5]
    calls = 0
    reads = 0

    def fake_monotonic() -> float:
        nonlocal calls
        value = clock[min(calls, len(clock) - 1)]
        calls += 1
        return value

    monkeypatch.setattr(time, "monotonic", fake_monotonic)

    class _ChunkedResponse:
        length = None

        def read(self, _limit: int) -> bytes:
            nonlocal reads
            reads += 1
            return b'{"data": ['

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class _Opener:
        def open(self, _req: object, timeout: float) -> _ChunkedResponse:
            return _ChunkedResponse()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_handlers: _Opener())
    with pytest.raises(models.ModelsError, match="timed out"):
        models.fetch_models(
            "placeholder",
            base_url="http://127.0.0.1:9/api",
            total_timeout=1.0,
            allow_insecure_local=True,
        )
    assert reads == 1


def test_validate_base_url_enforces_https_unless_local_test() -> None:
    models._validate_base_url(models.API_URL, allow_insecure_local=False)
    models._validate_base_url("http://127.0.0.1:8080/api", allow_insecure_local=True)
    for bad_url in (
        "http://artificialanalysis.ai/api",
        "http://example.invalid/api",
        "file:///etc/passwd",
    ):
        with pytest.raises(models.ModelsError):
            models._validate_base_url(bad_url, allow_insecure_local=True)


@pytest.mark.parametrize(
    ("fetched_at", "attempted_at", "expected"),
    [
        pytest.param(None, None, 0, id="never-fetched"),
        pytest.param(9_000, 9_000, 9_000, id="fresh-fetch"),
        pytest.param(0, 0, 0, id="fetch-as-old-as-the-interval"),
        pytest.param(None, 9_900, 900, id="first-fetch-just-failed"),
        pytest.param(0, 9_900, 900, id="old-fetch-and-just-failed"),
        pytest.param(0, 9_000, 0, id="retry-wait-over"),
        pytest.param(5_000, 9_900, 5_000, id="failed-by-hand-while-fresh"),
        pytest.param(20_000, 20_000, 0, id="times-in-the-future"),
    ],
)
def test_seconds_until_due(fetched_at: int | None, attempted_at: int | None, expected: int) -> None:
    assert (
        models.seconds_until_due(
            fetched_at, attempted_at, now=10_000, interval_secs=10_000, retry_secs=1_000
        )
        == expected
    )
