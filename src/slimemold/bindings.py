import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path

BINDINGS_FILE = "bellhop/bellhop.sqlite"


def binding_store(env: Mapping[str, str]) -> Path:
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    return Path(env.get("XDG_STATE_HOME") or home / ".local/state") / BINDINGS_FILE


@contextmanager
def binding_db(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        version = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        # Bellhop schema 4 changes message receipts, not bindings.
        if version not in (("3",), ("4",)):
            raise ValueError("unsupported Bellhop binding schema")
        yield db
