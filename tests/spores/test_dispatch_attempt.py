import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold.spores.dispatch import NAME, Attempt, Request, begin_attempt, record_request

REQUEST = Request("widgets", "fix-title", "widgets-lead", "routine", "Fix the title.")


def test_one_attempt_per_waiting_receipt_across_retries(tmp_path: Path) -> None:
    receipt = record_request(tmp_path, REQUEST)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: begin_attempt(tmp_path, receipt), range(16)))
    (first,) = [attempt for attempt in results if attempt.created]
    assert uuid.UUID(first.id).hex == first.id
    assert first.id != receipt
    assert all(attempt.id == first.id for attempt in results)
    assert record_request(tmp_path, REQUEST) == receipt
    assert begin_attempt(tmp_path, receipt) == Attempt(first.id, created=False)
    another = record_request(tmp_path, replace(REQUEST, task="fix-label"))
    other_attempt = begin_attempt(tmp_path, another)
    assert other_attempt.created and other_attempt.id != first.id


def test_unknown_receipt_leaves_the_store_unchanged(tmp_path: Path) -> None:
    unknown = uuid.uuid4().hex
    with pytest.raises(FileNotFoundError):
        begin_attempt(tmp_path, unknown)
    assert not (tmp_path / NAME).exists()
    record_request(tmp_path, REQUEST)
    before = (tmp_path / NAME).read_bytes()
    with pytest.raises(ValueError, match="unknown dispatch receipt"):
        begin_attempt(tmp_path, unknown)
    assert (tmp_path / NAME).read_bytes() == before


def test_uncertain_attempt_is_not_replaced(tmp_path: Path) -> None:
    receipt = record_request(tmp_path, REQUEST)
    begin_attempt(tmp_path, receipt)
    with closing(sqlite3.connect(tmp_path / NAME)) as db, db:
        db.execute("UPDATE attempts SET attempt_id = 'damaged'")
    with pytest.raises(ValueError, match="invalid dispatch attempt ID"):
        begin_attempt(tmp_path, receipt)
    with closing(sqlite3.connect(tmp_path / NAME)) as db:
        assert db.execute("SELECT attempt_id FROM attempts").fetchall() == [("damaged",)]
