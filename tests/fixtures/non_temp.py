import contextlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path


def _is_temp_dir(path: Path) -> bool:
    resolved = path.resolve()
    roots = [Path("/tmp").resolve(), Path(tempfile.gettempdir()).resolve()]  # noqa: S108
    if env_tmpdir := os.environ.get("TMPDIR"):
        roots.append(Path(env_tmpdir).resolve())
    return any(resolved.is_relative_to(root) for root in roots)


NON_TEMP_ROOT = "/var/tmp"  # noqa: S108


@contextlib.contextmanager
def non_temp_dir(prefix: str) -> Iterator[Path]:
    try:
        storage = tempfile.TemporaryDirectory(prefix=prefix, dir=NON_TEMP_ROOT)
    except PermissionError:
        cwd = Path.cwd().resolve()
        if _is_temp_dir(cwd):
            raise
        storage = tempfile.TemporaryDirectory(prefix=f".{prefix}", dir=cwd)
    with storage as path:
        yield Path(path).resolve()
