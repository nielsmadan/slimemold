import json
import os
import sys

from slimemold.bindings import binding_store
from slimemold.self_exit import caller, processes


def main() -> None:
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
