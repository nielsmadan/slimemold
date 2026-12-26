# thin compatibility shim; canonical module lives in a workflow package
from slimemold.runtime.launch_records import main

__all__ = ["main"]

if __name__ == "__main__":
    main()
