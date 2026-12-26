# thin compatibility shim; canonical module lives in a workflow package
import sys

from slimemold.adapters.claude.claude_host import IO_ERRORS, launch

__all__ = ["IO_ERRORS", "launch"]

if __name__ == "__main__":
    try:
        sys.exit(launch(sys.argv[1:]))
    except IO_ERRORS as error:
        sys.exit(f"slimemold Claude adapter: {error}")
