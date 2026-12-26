# thin compatibility shim; canonical module lives in a workflow package
import os
import sys
from pathlib import Path

from slimemold.sessions.fork_pane import main

__all__ = ["main"]

if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]), os.environ)
    except (IndexError, ValueError, OSError, RecursionError) as error:
        sys.exit(f"slimemold fork: {error}")
