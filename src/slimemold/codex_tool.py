# thin compatibility shim; canonical module lives in a workflow package
from slimemold.adapters.codex.codex_tool import main

__all__ = ["main"]

if __name__ == "__main__":
    main()
