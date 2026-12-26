import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path

BINDINGS_FILE = "bellhop/bellhop.sqlite"
# Schema 4 changes only the messages table.
BINDING_SCHEMAS = ("3", "4")


def binding_store(env: Mapping[str, str]) -> Path:
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    return Path(env.get("XDG_STATE_HOME") or home / ".local/state") / BINDINGS_FILE


def require_binding_schema(db: sqlite3.Connection) -> None:
    row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None or row[0] not in BINDING_SCHEMAS:
        raise ValueError("unsupported Bellhop binding schema")


@contextmanager
def binding_db(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        require_binding_schema(db)
        yield db
