# thin compatibility shim; canonical module lives in a workflow package
import json
import sys
import time
from pathlib import Path

from slimemold.sessions.leftover_inventory import inspect

__all__ = ["inspect"]

if __name__ == "__main__":
    directory, store, scratch_dir = map(Path, sys.argv[1:])
    print(json.dumps(inspect(directory, store, int(time.time()), scratch_dir=scratch_dir)))
