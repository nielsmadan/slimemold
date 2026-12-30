import http.server
import json
import stat
import threading
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from slimemold import cli
from slimemold.commands import models_cli
from slimemold.config import clock_service
from slimemold.providers import models

FAKE_KEY = "test-only-placeholder-key-do-not-leak"


def _write_installation(tmp_path: Path) -> tuple[Path, Path]:
    agents = tmp_path / "agents"
    spores = agents / "spores"
    spores.mkdir(parents=True)
    (spores / "profiles.toml").write_text(
        """
[acme-high]
harness = "pi"
model = "acme/acme-alpha"
effort = "high"

[acme-trial]
harness = "pi"
model = "acme/acme-alpha-high"
effort = "high"

[acme-unknown]
harness = "pi"
model = "acme/missing-model"
effort = "low"
""".lstrip(),
        encoding="utf-8",
    )
    (spores / "levels.toml").write_text(
        """
[high]
acme = "acme-high"

[mid]
acme = "acme-high"

[low]
acme = "acme-unknown"
""".lstrip(),
        encoding="utf-8",
    )
    config = tmp_path / "config.toml"
    config.write_text(
        f"""
agents_dir = "{agents}"
prompt_dir = "{tmp_path / "prompts"}"
wrapper_dir = "{tmp_path / "bin"}"
bellhop_config = "{tmp_path / "bellhop.toml"}"
default_cwd = "{tmp_path / "work"}"

[homes]
pi = "{tmp_path / "pi"}"
""".lstrip(),
        encoding="utf-8",
    )
    return config, tmp_path / "state"


@contextmanager
def _fake_api(
    handler_fn: Any,
) -> Iterator[tuple[str, list[tuple[str, str | None]]]]:
    seen: list[tuple[str, str | None]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append((self.path, self.headers.get("x-api-key")))
            status, body, extra_headers = handler_fn(self.path)
            self.send_response(status)
            for key, value in extra_headers.items():
                self.send_header(key, value)
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        host_text = host.decode("ascii") if isinstance(host, bytes) else host
        yield f"http://{host_text}:{port}/api/v2/language/models/free", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_models_show_off_and_refresh_without_key_leaves_disk_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config, state_dir = _write_installation(tmp_path)
    monkeypatch.delenv(models.API_KEY_ENV, raising=False)

    assert (
        cli.main(["models", "--json", "--config", str(config), "--state-dir", str(state_dir)]) == 0
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "off"
    assert doc["problem"] is None
    assert doc["fetched_at"] is None
    assert doc["index_version"] is None
    assert doc["source"] == {"name": "Artificial Analysis", "url": "https://artificialanalysis.ai"}
    assert [row["profile"] for row in doc["profiles"]] == [
        "acme-high",
        "acme-high",
        "acme-trial",
        "acme-unknown",
    ]
    assert doc["profiles"][0]["model"] == "acme-alpha"
    assert doc["profiles"][0]["level"] == "high"
    assert doc["profiles"][1]["level"] == "mid"
    assert doc["profiles"][2]["level"] is None
    assert doc["profiles"][2]["provider"] is None

    assert cli.main(["models", "refresh", "--state-dir", str(state_dir)]) == 0
    assert not (state_dir / models.NAME).exists()
    assert "off" in capsys.readouterr().out.lower()

    monkeypatch.setenv(models.API_KEY_ENV, "   ")
    assert cli.main(["models", "refresh", "--state-dir", str(state_dir)]) == 0
    assert not (state_dir / models.NAME).exists()
    assert "off" in capsys.readouterr().out.lower()


def test_models_refresh_ok_and_failed_refresh_preserves_old_data(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _write_installation(tmp_path)
    parser = cli.build_parser()
    show_args = parser.parse_args(
        ["models", "--config", str(config), "--state-dir", str(state_dir)]
    )
    json_args = parser.parse_args(
        ["models", "--json", "--config", str(config), "--state-dir", str(state_dir)]
    )
    env = {models.API_KEY_ENV: FAKE_KEY}

    def page_response(path: str) -> tuple[int, dict[str, object], dict[str, str]]:
        if path.endswith("page=1"):
            return (
                200,
                {
                    "intelligence_index_version": "v3.1",
                    "data": [
                        {
                            "name": "Acme Alpha (high)",
                            "slug": "acme-alpha-high",
                            "model_creator": {"name": "Acme"},
                            "effort": {"slug": "high"},
                            "evaluations": {"artificial_analysis_intelligence_index": 50.0},
                            "artificial_analysis_intelligence_index_cost": {
                                "cost_per_task": {"total_cost": 0.6}
                            },
                        }
                    ],
                    "pagination": {"has_more": True},
                },
                {},
            )
        return (
            200,
            {
                "intelligence_index_version": "v3.1",
                "data": [
                    {
                        "name": "Acme Beta (medium)",
                        "slug": "acme-beta-medium",
                        "model_creator": {"name": "Acme"},
                        "effort": {"slug": "medium"},
                        "evaluations": {"artificial_analysis_intelligence_index": 62.5},
                        "artificial_analysis_intelligence_index_cost": {
                            "cost_per_task": {"total_cost": 0.35}
                        },
                    }
                ],
                "pagination": {"has_more": False},
            },
            {},
        )

    with _fake_api(page_response) as (url, seen):
        assert (
            models_cli._run_refresh(
                state_dir,
                env,
                lambda: 1700001000.0,
                api_url=url,
                allow_insecure_local=True,
            )
            == 0
        )
        assert seen == [
            ("/api/v2/language/models/free?page=1", FAKE_KEY),
            ("/api/v2/language/models/free?page=2", FAKE_KEY),
        ]
    capsys.readouterr()

    assert models_cli.run(json_args, state_dir, {}, lambda: 1700001200.0) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "ok"
    assert doc["fetched_at"] == 1700001000
    assert doc["index_version"] == "v3.1"
    assert doc["problem"] is None
    assert doc["profiles"][0]["score"] == 50.0
    assert doc["profiles"][0]["cost_per_task_usd"] == 0.6
    assert doc["profiles"][0]["beaten_by"] == {
        "model": "acme-beta",
        "effort": "medium",
        "score": 62.5,
        "cost_per_task_usd": 0.35,
    }
    assert doc["profiles"][2]["level"] is None
    assert doc["profiles"][2]["provider"] is None
    assert doc["profiles"][2]["score"] == 50.0
    assert doc["profiles"][2]["beaten_by"] is None
    assert doc["profiles"][3]["score"] is None
    assert doc["profiles"][3]["cost_per_task_usd"] is None

    assert models_cli.run(show_args, state_dir, {}, lambda: 1700001200.0) == 0
    table = capsys.readouterr().out
    assert "no value" in table
    assert "Artificial Analysis (https://artificialanalysis.ai)" in table
    assert "benchmark task" in table
    assert "subscription costs" in table
    assert "acme-beta (medium)" in table

    def fail_on_page_2(path: str) -> tuple[int, dict[str, object] | None, dict[str, str]]:
        if path.endswith("page=1"):
            return (
                200,
                {
                    "intelligence_index_version": "v9.9",
                    "data": [
                        {
                            "name": "Acme Alpha (high)",
                            "slug": "acme-alpha-high",
                            "model_creator": {"name": "Acme"},
                            "effort": {"slug": "high"},
                            "evaluations": {"artificial_analysis_intelligence_index": 99.0},
                            "artificial_analysis_intelligence_index_cost": {
                                "cost_per_task": {"total_cost": 0.1}
                            },
                        }
                    ],
                    "pagination": {"has_more": True},
                },
                {},
            )
        return 500, None, {}

    with _fake_api(fail_on_page_2) as (url, _seen):
        assert (
            models_cli._run_refresh(
                state_dir,
                env,
                lambda: 1700002000.0,
                api_url=url,
                allow_insecure_local=True,
            )
            == 1
        )
    err = capsys.readouterr().err
    assert "HTTP 500" in err
    assert FAKE_KEY not in err

    assert models_cli.run(json_args, state_dir, {}, lambda: 1700002100.0) == 0
    degraded = json.loads(capsys.readouterr().out)
    assert degraded["status"] == "ok"
    assert degraded["fetched_at"] == 1700001000
    assert degraded["index_version"] == "v3.1"
    assert degraded["problem"] == "Artificial Analysis returned HTTP 500."
    assert degraded["profiles"] == doc["profiles"]
    assert FAKE_KEY not in (state_dir / models.NAME).read_text(encoding="utf-8")
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((state_dir / models.NAME).stat().st_mode) == 0o600


def test_models_refresh_429_stops_without_retry_and_sets_unread(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _write_installation(tmp_path)
    parser = cli.build_parser()
    json_args = parser.parse_args(
        ["models", "--json", "--config", str(config), "--state-dir", str(state_dir)]
    )

    def rate_limit(_path: str) -> tuple[int, dict[str, object] | None, dict[str, str]]:
        return 429, None, {}

    with _fake_api(rate_limit) as (url, seen):
        assert (
            models_cli._run_refresh(
                state_dir,
                {models.API_KEY_ENV: FAKE_KEY},
                lambda: 1700000000.0,
                api_url=url,
                allow_insecure_local=True,
            )
            == 1
        )
        assert len(seen) == 1
    assert "429" in capsys.readouterr().err

    assert models_cli.run(json_args, state_dir, {}, lambda: 1700000010.0) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "unread"
    assert doc["fetched_at"] is None
    assert doc["problem"] == "Artificial Analysis rate limited the refresh (HTTP 429)."
    assert FAKE_KEY not in (state_dir / models.NAME).read_text(encoding="utf-8")


def test_models_refresh_refuses_cross_origin_redirect_and_hides_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _config, state_dir = _write_installation(tmp_path)

    def redirect(_path: str) -> tuple[int, None, dict[str, str]]:
        return 302, None, {"Location": "http://example.invalid/steal"}

    with _fake_api(redirect) as (url, seen):
        assert (
            models_cli._run_refresh(
                state_dir,
                {models.API_KEY_ENV: FAKE_KEY},
                lambda: 1700000000.0,
                api_url=url,
                allow_insecure_local=True,
            )
            == 1
        )
        assert len(seen) == 1
    err = capsys.readouterr().err
    assert "another origin" in err
    assert FAKE_KEY not in err


def test_models_show_handles_corrupt_store_gracefully(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _write_installation(tmp_path)
    state_dir.mkdir(mode=0o700, parents=True)
    bad = state_dir / models.NAME
    bad.write_text("{broken", encoding="utf-8")
    bad.chmod(0o600)

    assert (
        cli.main(["models", "--json", "--config", str(config), "--state-dir", str(state_dir)]) == 0
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "unread"
    assert doc["fetched_at"] is None
    assert doc["problem"] is not None


def test_models_refresh_401_and_corrupt_store_and_lock_contention(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _config, state_dir = _write_installation(tmp_path)
    state_dir.mkdir(mode=0o700, parents=True)
    store = state_dir / models.NAME
    store.write_text("{broken", encoding="utf-8")
    store.chmod(0o600)

    def unauthorized(_path: str) -> tuple[int, None, dict[str, str]]:
        return 401, None, {}

    with _fake_api(unauthorized) as (url, _seen):
        assert (
            models_cli._run_refresh(
                state_dir,
                {models.API_KEY_ENV: FAKE_KEY},
                lambda: 1700000000.0,
                api_url=url,
                allow_insecure_local=True,
            )
            == 1
        )
    err = capsys.readouterr().err
    assert "HTTP 401" in err
    assert FAKE_KEY not in err
    assert store.read_text(encoding="utf-8") == "{broken"

    def ok_page(_path: str) -> tuple[int, dict[str, object], dict[str, str]]:
        return (
            200,
            {"intelligence_index_version": "v1.0", "data": [], "pagination": {"has_more": False}},
            {},
        )

    with _fake_api(ok_page) as (url, _seen):
        assert (
            models_cli._run_refresh(
                state_dir,
                {models.API_KEY_ENV: FAKE_KEY},
                lambda: 1700000010.0,
                api_url=url,
                allow_insecure_local=True,
            )
            == 0
        )
    assert models.load_state(state_dir) == models.ModelsState(
        fetched_at=1700000010, index_version="v1.0", problem=None, models=()
    )

    def raise_busy() -> None:
        raise BlockingIOError("busy")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(models, "acquire_lock", lambda *_a, **_kw: raise_busy())
        assert (
            models_cli._run_refresh(
                state_dir,
                {models.API_KEY_ENV: FAKE_KEY},
                lambda: 1700000020.0,
            )
            == 1
        )
    assert "already running" in capsys.readouterr().err


def test_models_cli_rejects_invalid_flags_and_missing_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.toml"
    state_dir = tmp_path / "state"
    assert cli.main(["models", "--config", str(missing), "--state-dir", str(state_dir)]) == 1
    assert "slimemold models:" in capsys.readouterr().err

    with pytest.raises(SystemExit) as json_err:
        cli.main(["models", "--json", "refresh", "--state-dir", str(state_dir)])
    assert json_err.value.code == 2

    with pytest.raises(SystemExit) as cfg_err:
        cli.main(["models", "refresh", "--config", str(missing), "--state-dir", str(state_dir)])
    assert cfg_err.value.code == 2

    with pytest.raises(SystemExit) as parent_cfg_err:
        cli.main(["models", "--config", str(missing), "refresh", "--state-dir", str(state_dir)])
    assert parent_cfg_err.value.code == 2


def test_models_show_rejects_non_private_store_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _write_installation(tmp_path)
    state_dir.mkdir(mode=0o700, parents=True)
    shared = state_dir / models.NAME
    shared.write_text(
        models.serialize_state(models.ModelsState(1700000000, "v1.0", None, ())),
        encoding="utf-8",
    )
    shared.chmod(0o644)

    assert (
        cli.main(["models", "--json", "--config", str(config), "--state-dir", str(state_dir)]) == 0
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "unread"
    assert doc["fetched_at"] is None
    assert doc["problem"] is not None


@pytest.mark.parametrize(
    "payload",
    [
        json.dumps(
            {
                "schema_version": 1,
                "attempted": True,
                "fetched_at": 1800000000000,
                "index_version": "v1.0",
                "problem": None,
                "models": [],
            }
        ),
        (
            '{"schema_version": 1, "attempted": true, "fetched_at": 1700000000, '
            '"index_version": "v1.0", "problem": null, "models": ['
            '{"name": "Acme", "slug": "acme-alpha-high", "release_slug": "acme-alpha", '
            '"creator": "acme", "effort": "high", "score": '
            + str(10**330)
            + ', "cost_per_task_usd": 0.5}]}'
        ),
    ],
)
def test_models_show_treats_out_of_range_store_values_as_unread(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], payload: str
) -> None:
    config, state_dir = _write_installation(tmp_path)
    state_dir.mkdir(mode=0o700, parents=True)
    store = state_dir / models.NAME
    store.write_text(payload, encoding="utf-8")
    store.chmod(0o600)

    assert (
        cli.main(["models", "--json", "--config", str(config), "--state-dir", str(state_dir)]) == 0
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "unread"
    assert doc["fetched_at"] is None
    assert doc["problem"] is not None
    assert all(row["score"] is None for row in doc["profiles"])

    assert cli.main(["models", "--config", str(config), "--state-dir", str(state_dir)]) == 0
    table = capsys.readouterr().out
    assert "Status: unread" in table
    assert "no value" in table


def test_clock_service_example_names_the_models_key(tmp_path: Path) -> None:
    example = Path(__file__).resolve().parents[2] / "docs" / "clock-service.example.toml"
    parsed = tomllib.loads(example.read_text(encoding="utf-8"))
    cfg = clock_service.parse_clock_service_config(parsed, tmp_path, "0" * 64)
    assert cfg.models is not None
    assert models.API_KEY_ENV in cfg.models.secrets.optional


def test_scheduled_refresh_records_a_failed_fetch_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "state"
    with _fake_api(lambda _path: (500, None, {})) as (url, _seen):
        code = models_cli._run_refresh(
            state_dir,
            {models.API_KEY_ENV: FAKE_KEY},
            lambda: 1700000000.0,
            api_url=url,
            allow_insecure_local=True,
            scheduled=True,
        )
    assert code == 0
    state = models.load_state(state_dir)
    assert state is not None
    assert state.problem == "Artificial Analysis returned HTTP 500."
    assert models.last_attempt(state_dir) == 1700000000.0
    assert "HTTP 500" in capsys.readouterr().err


def test_scheduled_refresh_fails_when_the_problem_cannot_be_recorded(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    store = state_dir / models.NAME
    store.write_text("{broken", encoding="utf-8")
    store.chmod(0o600)
    with _fake_api(lambda _path: (500, None, {})) as (url, _seen):
        code = models_cli._run_refresh(
            state_dir,
            {models.API_KEY_ENV: FAKE_KEY},
            lambda: 1700000000.0,
            api_url=url,
            allow_insecure_local=True,
            scheduled=True,
        )
    assert code == 1


def test_scheduled_refresh_without_key_is_silent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(models.API_KEY_ENV, raising=False)
    state_dir = tmp_path / "state"
    assert cli.main(["models", "refresh", "--scheduled", "--state-dir", str(state_dir)]) == 0
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")
    assert not state_dir.exists()
