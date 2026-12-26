import os
import sqlite3
import sys
from pathlib import Path
from uuid import UUID

from slimemold.runtime.launch_records import clock_directory, state_home
from slimemold.runtime.leftover_sessions import LaunchKey
from slimemold.runtime.self_exit import processes
from slimemold.spores.attempt_shutdown import pending, record_queued, still_pending
from slimemold.spores.dispatch import checked_id, transaction


def check(
    directory: Path,
    launch: LaunchKey,
    session: str,
    accepted: str | None,
    *,
    include_retirements: bool,
) -> str | None:
    attempt = UUID(session)
    if session != str(attempt) or launch[0] != f"spore-{attempt.hex}":
        return None
    checked_id(launch[2], "launch ID")
    owner = os.getppid()
    with transaction(directory, initialize=False, read_only=True, timeout=0) as db:
        waiting = pending(db, owner, include_retirements=include_retirements)
    if not waiting:
        return None
    table = processes()
    live = [request for request in waiting if request.owner.live(table)]
    if len(live) != 1:
        return None
    request = live[0]
    if (
        request.launch.key != launch
        or request.session != session
        or (accepted is not None and accepted != request.receipt)
        or request.launch.process_mismatch(table, phase="shutdown")
        or os.getppid() != owner
    ):
        return None
    if accepted is not None:
        with transaction(directory, initialize=False, exclusive=True, timeout=0) as db:
            if os.getppid() != owner or not still_pending(
                db, request, include_retirements=include_retirements
            ):
                return None
            record_queued(db, request)
    return request.receipt


def main() -> None:
    state = state_home(os.environ)
    if state is None or len(sys.argv) not in (4, 5):
        sys.exit("expected a Pi dispatch launch and native session")
    agent, launch_id, session, *ack = sys.argv[1:]
    try:
        receipt = check(
            clock_directory(state),
            (agent, "pi", launch_id),
            session,
            ack[0] if ack else None,
            include_retirements=os.environ.get("SLIMEMOLD_PI_RETIRE") == "1",
        )
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
            raise
        return
    if receipt is not None:
        print(receipt)


if __name__ == "__main__":
    main()
