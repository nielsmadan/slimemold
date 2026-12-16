import json
import os
import sqlite3
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path

from slimemold.attempt_accept import prior_acceptance, ready_task, save_acceptance
from slimemold.attempt_drop import lead_writer
from slimemold.attempt_finish import Task
from slimemold.attempt_merges import observe_merged
from slimemold.attempt_pulls import claimed_pulls, closed
from slimemold.claims import parse
from slimemold.dispatch import checked_id, transaction
from slimemold.poll import Settings, parse_settings


def canonical_pull(url: str) -> str:
    slug, number = parse(url)
    return f"https://github.com/{slug.lower()}/pull/{number}"


def candidate(
    db: sqlite3.Connection, attempt: str, lead: str, required: frozenset[str]
) -> Task | int:
    task = ready_task(db, attempt, lead)
    prior = prior_acceptance(db, task)
    if prior is not None:
        outcome, encoded, when = prior
        if outcome != "merged":
            raise ValueError("attempt already has a different acceptance")
        evidence = json.loads(encoded)
        if not isinstance(evidence, dict) or evidence.keys() != required:
            raise ValueError("attempt already has a different acceptance")
        return when
    if reason := closed(db, task):
        raise ValueError(f"this attempt {reason}")
    if claimed_pulls(db, task) != required:
        raise ValueError("the accepted PR set must match all pull requests claimed by this attempt")
    return task


def revision(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_dev, info.st_ino, info.st_ctime_ns


def scoped_settings(path: Path) -> tuple[Settings, tuple[int, int, int]]:
    try:
        with path.open("rb") as source:
            stamp = revision(os.fstat(source.fileno()))
            return parse_settings(tomllib.load(source)), stamp
    except FileNotFoundError:
        raise ValueError("the poll is off, so no repository is known") from None


def accept_merges(
    directory: Path, attempt: str, urls: Sequence[str], caller: Callable[[], str], config: Path
) -> int:
    checked_id(attempt, "attempt ID")
    required = frozenset(canonical_pull(url) for url in urls)
    if not required or len(required) != len(urls):
        raise ValueError("supply a nonempty set of distinct pull requests")
    lead = caller()
    with transaction(directory, initialize=False, read_only=True) as db:
        initial = candidate(db, attempt, lead, required)
    if caller() != lead:
        raise ValueError("the calling lead changed while reading the attempt")
    if isinstance(initial, int):
        return initial

    settings, stamp = scoped_settings(config)
    observed = observe_merged(initial, required, settings)
    evidence = json.dumps(dict(observed.merge_commits), sort_keys=True)
    with lead_writer(directory, caller) as (db, current_lead):
        if current_lead != lead:
            raise ValueError("the calling lead changed during merge observation")
        current = candidate(db, attempt, current_lead, required)
        if isinstance(current, int):
            return current
        if current != initial:
            raise ValueError("the dispatch task changed during merge observation")
        try:
            latest = revision(config.stat())
        except FileNotFoundError:
            latest = None
        if latest != stamp:
            raise ValueError(
                "the poll configuration changed during merge observation; retry acceptance"
            )
        return save_acceptance(db, current, "merged", evidence)
