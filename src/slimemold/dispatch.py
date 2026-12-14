import os
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from slimemold.layout import valid_name

NAME = "dispatch.sqlite3"
MAX_BRIEF_BYTES = 16 * 1024
SCHEMA = """
CREATE TABLE requests (
    project TEXT NOT NULL,
    task TEXT NOT NULL,
    lead TEXT NOT NULL,
    profile TEXT NOT NULL,
    brief TEXT NOT NULL,
    receipt TEXT NOT NULL UNIQUE,
    PRIMARY KEY (project, task)
) STRICT
"""


@dataclass(frozen=True)
class Request:
    project: str
    task: str
    lead: str
    profile: str
    brief: str


def check_brief_size(size: int) -> None:
    if size > MAX_BRIEF_BYTES:
        raise ValueError(f"brief exceeds {MAX_BRIEF_BYTES} UTF-8 bytes")


def read_brief(path: Path) -> str:
    with path.open("rb") as stream:
        raw = stream.read(MAX_BRIEF_BYTES + 1)
    check_brief_size(len(raw))
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def record_request(directory: Path, request: Request) -> str:
    for label in ("project", "task", "lead", "profile"):
        if not valid_name(getattr(request, label)):
            raise ValueError(f"{label} must be a lowercase fleet name")
    check_brief_size(len(request.brief.encode("utf-8")))
    if not request.brief.strip() or "\0" in request.brief:
        raise ValueError("the brief must contain text")

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / NAME
    os.close(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            db.execute(SCHEMA)
            db.execute("PRAGMA user_version = 1")
        elif version != 1:
            raise ValueError(f"unsupported dispatch schema {version}")
        key = (request.project, request.task)
        details = (request.lead, request.profile, request.brief)
        row = db.execute(
            "SELECT lead, profile, brief, receipt FROM requests WHERE project = ? AND task = ?", key
        ).fetchone()
        if row is not None:
            if row[:3] != details:
                raise ValueError("a different request already holds this project and task key")
            receipt = row[3]
            if not isinstance(receipt, str) or re.fullmatch(r"[0-9a-f]{32}", receipt) is None:
                raise ValueError("invalid dispatch receipt")
            return receipt
        receipt = uuid.uuid4().hex
        db.execute(
            "INSERT INTO requests(project, task, lead, profile, brief, receipt) VALUES (?,?,?,?,?,?)",
            (*key, *details, receipt),
        )
        return receipt
