import argparse
import json
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from slimemold.config import service_policy
from slimemold.config.sync import load_settings
from slimemold.providers import models
from slimemold.runtime.events import printable
from slimemold.spores import spore_levels, spore_start

NO_VALUE = "no value"


def add_parsers(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]", config_home: Path
) -> None:
    parser = commands.add_parser(
        "models", help="show worker profile intelligence scores and task costs"
    )
    parser.add_argument(
        "--json", action="store_true", help="print one JSON document (not accepted by refresh)"
    )
    parser.add_argument("--config", type=Path, help="config.toml to read (not accepted by refresh)")
    parser.add_argument("--state-dir", type=Path, help="clock state directory")
    actions = parser.add_subparsers(dest="models_action")
    refresh = actions.add_parser("refresh", help="fetch model scores and task costs")
    refresh.add_argument(
        "--state-dir", type=Path, default=argparse.SUPPRESS, help="clock state directory"
    )
    refresh.add_argument(
        "--scheduled",
        action="store_true",
        help="for the clock: exit 0 when a failed fetch is recorded, and say nothing without a key",
    )
    parser.set_defaults(default_config=config_home / "slimemold" / "config.toml")


def validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.command == "models" and args.models_action == "refresh":
        if args.json:
            parser.error("models refresh does not accept --json")
        if args.config is not None:
            parser.error("models refresh does not accept --config")


def _format_utc(timestamp: int | None) -> str:
    if timestamp is None:
        return "never"
    return datetime.fromtimestamp(timestamp, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")


def _format_score(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return NO_VALUE
    return f"{value:.1f}"


def _format_cost(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return NO_VALUE
    return f"${value:.3f}"


def _format_beaten(value: object) -> str:
    if not isinstance(value, dict):
        return "-"
    model = printable(value.get("model") or "")
    effort = value.get("effort")
    label = f"{model} ({printable(effort)})" if isinstance(effort, str) and effort else model
    return f"{label}: {_format_score(value.get('score'))}, {_format_cost(value.get('cost_per_task_usd'))}"


def format_table(doc: Mapping[str, object]) -> str:
    status = printable(doc.get("status") or "off")
    raw_fetched = doc.get("fetched_at")
    fetched_at = raw_fetched if type(raw_fetched) is int else None
    index_version = doc.get("index_version")
    problem = doc.get("problem")
    source = doc.get("source")
    source_name = (
        printable(source.get("name"))
        if isinstance(source, dict) and isinstance(source.get("name"), str)
        else models.SOURCE_NAME
    )
    source_url = (
        printable(source.get("url"))
        if isinstance(source, dict) and isinstance(source.get("url"), str)
        else models.SOURCE_URL
    )

    header = f"Status: {status}  Fetched: {_format_utc(fetched_at)}"
    if isinstance(index_version, str) and index_version:
        header = f"{header}  Index: {printable(index_version)}"
    lines = [header]
    if isinstance(problem, str) and problem:
        lines.append(f"Problem: {printable(problem)}")

    profiles = doc.get("profiles")
    if isinstance(profiles, list) and profiles:
        headers = [
            "PROFILE",
            "LEVEL",
            "PROVIDER",
            "MODEL",
            "EFFORT",
            "SCORE",
            "$/TASK",
            "BEATEN BY",
        ]
        rows = [
            [
                printable(row.get("profile") or ""),
                printable(row["level"]) if isinstance(row.get("level"), str) else "-",
                printable(row["provider"]) if isinstance(row.get("provider"), str) else "-",
                printable(row.get("model") or ""),
                printable(row.get("effort") or ""),
                _format_score(row.get("score")),
                _format_cost(row.get("cost_per_task_usd")),
                _format_beaten(row.get("beaten_by")),
            ]
            for row in profiles
            if isinstance(row, dict)
        ]
        widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))]
        lines.extend(
            [
                "",
                "  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))).rstrip(),
                *("  ".join(r[i].ljust(widths[i]) for i in range(len(r))).rstrip() for r in rows),
            ]
        )
    else:
        lines.append("No profiles configured.")

    lines.extend(
        [
            "",
            f"Source: {source_name} ({source_url})",
            models.COST_NOTE,
        ]
    )
    return "\n".join(lines)


def _load_profile_rows(config_path: Path, env: Mapping[str, str]) -> list[models.ProfileRow]:
    settings = load_settings(config_path, account_home=service_policy.account_home(env))
    entries = spore_start.profile_entries(settings.agents_dir)
    parsed = [(name, spore_start.parse_profile(entries, name).engine) for name in entries]
    levels = spore_levels.load_levels(settings.agents_dir, entries)
    return models.join_profiles(
        [(name, engine.bare_model, engine.effort) for name, engine in parsed],
        levels,
    )


def _run_show(args: argparse.Namespace, state_dir: Path, env: Mapping[str, str], now: float) -> int:
    try:
        profile_rows = _load_profile_rows(args.config or args.default_config, env)
    except (ValueError, OSError) as exc:
        print(f"slimemold models: {printable(exc)}", file=sys.stderr)
        return 1

    problem_override: str | None = None
    state: models.ModelsState | None = None
    try:
        state = models.load_state(state_dir)
    except models.ModelsError as exc:
        problem_override = str(exc)

    doc = models.project_document(
        state,
        profile_rows,
        now=int(now),
        problem_override=problem_override,
    )
    print(json.dumps(doc, allow_nan=False) if args.json else format_table(doc))
    return 0


def _run_refresh(  # noqa: PLR0913
    state_dir: Path,
    env: Mapping[str, str],
    now: Callable[[], float],
    *,
    api_url: str = models.API_URL,
    allow_insecure_local: bool = False,
    scheduled: bool = False,
) -> int:
    api_key = env.get(models.API_KEY_ENV, "").strip()
    if not api_key:
        if not scheduled:
            print(f"Models refresh is off: {models.API_KEY_ENV} is not set.")
        return 0

    try:
        with models.state_lock(state_dir) as lock_fd:
            models.record_attempt(lock_fd, now())
            load_error: models.ModelsError | None = None
            previous: models.ModelsState | None = None
            try:
                previous = models.load_state(state_dir)
            except models.ModelsError as exc:
                load_error = exc
            try:
                result = models.fetch_models(
                    api_key,
                    base_url=api_url,
                    allow_insecure_local=allow_insecure_local,
                )
            except models.ModelsError as exc:
                problem = str(exc).replace(api_key, "[redacted]")
                if load_error is None:
                    models.save_state(
                        state_dir,
                        models.apply_fetch_failure(previous, problem, secret=api_key),
                    )
                print(f"slimemold models refresh: {printable(problem)}", file=sys.stderr)
                return 0 if scheduled and load_error is None else 1
            models.save_state(state_dir, models.apply_fetch_success(result, now=int(now())))
    except BlockingIOError:
        if scheduled:
            return 0
        print(
            "slimemold models refresh: another models refresh is already running", file=sys.stderr
        )
        return 1
    except (models.ModelsError, OSError, ValueError) as exc:
        message = str(exc).replace(api_key, "[redacted]")
        print(f"slimemold models refresh: {printable(message)}", file=sys.stderr)
        return 1

    print(f"Fetched {len(result.models)} models from {models.SOURCE_NAME}.")
    return 0


def run(
    args: argparse.Namespace,
    state_dir: Path,
    env: Mapping[str, str],
    now: Callable[[], float] = time.time,
) -> int:
    if args.models_action == "refresh":
        return _run_refresh(state_dir, env, now, scheduled=args.scheduled)
    return _run_show(args, state_dir, env, now())


__all__ = ["NO_VALUE", "add_parsers", "format_table", "run", "validate_args"]
