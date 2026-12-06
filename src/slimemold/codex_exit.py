import os
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path


def server_gone(env: Mapping[str, str], agent: str, sid: str) -> bool:
    # Bellhop 0.1.1 omits the tracked app-server PID from its public binding JSON.
    state = Path(env.get("XDG_STATE_HOME") or Path(env["HOME"]) / ".local/state")
    db = (state / "bellhop/bellhop.sqlite").absolute().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(db, uri=True, timeout=1)) as conn:
            version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if not version or str(version[0]) != "3":
                return False
            row = conn.execute(
                "SELECT app_server_pid FROM bindings WHERE agent=? AND session_id=? AND harness='codex' AND state='failed' AND detail='thread no longer listed'",
                (agent, sid),
            ).fetchone()
    except sqlite3.Error:
        return False
    if row is None or type(row[0]) is not int or row[0] <= 0:
        return False
    try:
        os.kill(row[0], 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        return False
    return False
