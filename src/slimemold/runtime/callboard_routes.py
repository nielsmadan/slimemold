import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.layout import valid_name
from slimemold.runtime.leftover_sessions import (
    StoreChangedError,
    StoreVersion,
    readable_store,
    retry_store_read,
    store_files,
)

WAL_COPY_LIMIT = 256 * 1024 * 1024


class SnapshotTooLarge(ValueError):
    pass


def roster_version(path: Path) -> StoreVersion:
    source = store_files(path)
    database, wal, _ = source
    if wal is not None and wal.size and database.size + wal.size > WAL_COPY_LIMIT:
        raise SnapshotTooLarge(
            f"Callboard handles unavailable: database and WAL exceed {WAL_COPY_LIMIT} bytes"
        )
    return source


@dataclass(frozen=True)
class Roster:
    path: Path
    routes: Mapping[str, str]

    def sole_route(self, handle: str) -> str | None:
        route = self.routes.get(handle)
        return route if sum(other == route for other in self.routes.values()) == 1 else None

    def still_routes(self, handle: str) -> bool:
        route = self.sole_route(handle)
        try:
            return route is not None and read_roster(self.path).sole_route(handle) == route
        except ValueError:
            return False


def _store_path(env: Mapping[str, str]) -> Path | None:
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    data = Path(env.get("XDG_DATA_HOME") or home / ".local/share")
    if not data.is_absolute():
        raise ValueError("XDG_DATA_HOME must be absolute to read Callboard handles")
    path = data / "callboard/callboard.sqlite"
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    return path


def snapshot(env: Mapping[str, str]) -> Roster | None:
    path = _store_path(env)
    return None if path is None else read_roster(path)


def known_handles(env: Mapping[str, str]) -> frozenset[str] | None:
    path = _store_path(env)
    return None if path is None else read_known_handles(path)


def read_known_handles(path: Path) -> frozenset[str]:
    try:
        found = retry_store_read(lambda: _all_local_handles(path))
    except SnapshotTooLarge:
        raise
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ValueError("Callboard handles unavailable") from exc
    handles: set[str] = set()
    for (handle,) in found:
        if not isinstance(handle, str) or not handle:
            raise ValueError("unexpected Callboard participant")
        handles.add(handle)
    return frozenset(handles)


def _all_local_handles(path: Path) -> list[tuple[object]]:
    with readable_store(path, probe=roster_version) as (version, readable, immutable):
        uri = readable.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.execute("PRAGMA query_only = ON")
            db.execute("PRAGMA trusted_schema = OFF")
            found = db.execute("SELECT handle FROM participants WHERE peer IS NULL").fetchall()
    if roster_version(path) != version:
        raise StoreChangedError("store changed during read")
    return found


def read_roster(path: Path) -> Roster:
    try:
        found = retry_store_read(lambda: participants(path))
    except SnapshotTooLarge:
        raise
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ValueError("Callboard handles unavailable") from exc
    routes: dict[str, str] = {}
    for handle, route in found:
        if (
            not isinstance(handle, str)
            or not valid_name(handle)
            or handle in routes
            or not isinstance(route, str)
            or not route
        ):
            raise ValueError("unexpected Callboard participant")
        routes[handle] = route
    return Roster(path, routes)


def participants(path: Path) -> list[tuple[object, object]]:
    with readable_store(path, probe=roster_version) as (version, readable, immutable):
        uri = readable.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.execute("PRAGMA query_only = ON")
            db.execute("PRAGMA trusted_schema = OFF")
            found = db.execute(
                "SELECT handle, route FROM participants WHERE kind = 'agent' "
                "AND peer IS NULL AND pruned_at IS NULL AND route IS NOT NULL"
            ).fetchall()
    if roster_version(path) != version:
        raise StoreChangedError("store changed during read")
    return found
