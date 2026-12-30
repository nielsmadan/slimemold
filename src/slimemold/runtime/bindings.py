import os
import sqlite3
import tomllib
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path

BINDINGS_FILE = "bellhop/bellhop.sqlite"
# Schema 4 changes only the messages table.
BINDING_SCHEMAS = ("3", "4")


def binding_store(env: Mapping[str, str]) -> Path:
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    return Path(env.get("XDG_STATE_HOME") or home / ".local/state") / BINDINGS_FILE


def configured_runtime_path(config: Path, env: Mapping[str, str]) -> Path:
    value = env.get("BELLHOP_RUNTIME_DIR")
    if not value:
        try:
            configured = tomllib.loads(config.read_text(encoding="utf-8"))
        except FileNotFoundError:
            configured = {}
        value = configured.get("runtime_dir", f"/tmp/bellhop-{os.getuid()}")  # noqa: S108
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("expected an absolute Bellhop runtime directory")
    return Path(value)


def require_binding_schema(db: sqlite3.Connection) -> None:
    row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None or row[0] not in BINDING_SCHEMAS:
        raise ValueError("unsupported Bellhop binding schema")


@contextmanager
def binding_db(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        require_binding_schema(db)
        yield db
