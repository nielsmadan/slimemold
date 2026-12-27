import json
import os
import sys

from slimemold.runtime.bindings import binding_store
from slimemold.runtime.self_exit import SIDE_SESSION, SIDE_SESSION_REFUSED, caller, processes


def main() -> None:
    if os.environ.get(SIDE_SESSION):
        sys.exit(f"slimemold exit: refused: {SIDE_SESSION_REFUSED}")
    owner = caller(binding_store(os.environ), os.getpid(), processes())
    if owner.harness != "pi" or owner.pid != os.getppid():
        sys.exit("not invoked by the bound Pi runtime")
    print(
        json.dumps(
            {
                "pid": owner.pid,
                "session": owner.session,
                "agent": owner.agent,
                "start": owner.start.isoformat(),
            }
        )
    )


if __name__ == "__main__":
    main()
