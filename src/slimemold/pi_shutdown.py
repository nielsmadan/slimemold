import os
import sqlite3
import sys
from pathlib import Path
from uuid import UUID

from slimemold.attempt_shutdown import mark_accepted, pending, still_pending
from slimemold.dispatch import checked_id, transaction
from slimemold.launch_records import clock_directory, state_home
from slimemold.self_exit import processes


def check(
    directory: Path, agent: str, launch_id: str, session: str, accepted: str | None
) -> str | None:
    attempt = UUID(session)
    if session != str(attempt) or agent != f"spore-{attempt.hex}":
        return None
    checked_id(launch_id, "launch ID")
    owner = os.getppid()
    with transaction(directory, initialize=False, read_only=True, timeout=0) as db:
        waiting = pending(db, owner)
    if not waiting:
        return None
    table = processes()
    live = [request for request in waiting if request.owner.live(table)]
    if len(live) != 1:
        return None
    request = live[0]
    if (
        request.launch.key != (agent, "pi", launch_id)
        or request.session != session
        or (accepted is not None and accepted != request.receipt)
        or request.launch.process_mismatch(table, phase="shutdown")
        or os.getppid() != owner
    ):
        return None
    if accepted is not None:
        with transaction(directory, initialize=False, exclusive=True, timeout=0) as db:
            if os.getppid() != owner or not still_pending(db, request):
                return None
            mark_accepted(db, request.receipt)
    return request.receipt


def main() -> None:
    state = state_home(os.environ)
    if state is None or len(sys.argv) not in (4, 5):
        sys.exit("expected a Pi dispatch launch and native session")
    agent, launch_id, session, *ack = sys.argv[1:]
    try:
        receipt = check(clock_directory(state), agent, launch_id, session, ack[0] if ack else None)
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
            raise
        return
    if receipt is not None:
        print(receipt)


if __name__ == "__main__":
    main()
