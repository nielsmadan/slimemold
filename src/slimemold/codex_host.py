# thin compatibility shim; canonical module lives in a workflow package
import sys

from slimemold.adapters.codex.codex_host import HOOK_TRUST, IO_ERRORS, main

__all__ = ["HOOK_TRUST", "IO_ERRORS", "main"]

if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except IO_ERRORS as error:
        sys.exit(f"slimemold Codex adapter: {error}")
