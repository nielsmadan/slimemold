# thin compatibility shim; canonical module lives in a workflow package
import os
import sqlite3
import subprocess
import sys

from slimemold.config.service_policy import service_home
from slimemold.sessions.launch import main

__all__ = ["main"]

if __name__ == "__main__":
    try:
        main(sys.argv[1:], os.environ, service_home())
    except (ValueError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f"slimemold launch: {error}")
