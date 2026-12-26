import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from slimemold.providers.provider_record import Record, waits
from slimemold.scheduler.clock_io import child_environment

TEXT = "slimemold-probe"
PROBE = f'[agents.probe]\nharness = "claude"\nunavailable = "{TEXT}"\n'
WITHIN = 10


def supported() -> bool:
    # An older Bellhop refuses its whole config because of the key, so ask with a config of its own.
    with TemporaryDirectory(prefix="slimemold-") as name:
        root = Path(name)
        (root / "bellhop").mkdir()
        (root / "bellhop/config.toml").write_text(PROBE)
        homes = ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME")
        env = {
            **child_environment(os.environ),
            **dict.fromkeys(homes, name),
            "BELLHOP_RUNTIME_DIR": str(root / "run"),
        }
        try:
            answer = subprocess.run(
                ["bellhop", "launch", "probe", "--json"],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=WITHIN,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return False
    return f"cannot launch 'probe': {TEXT}" in answer.stdout


def reasons(record: Record) -> dict[str, str]:
    if not record.waiting or not supported():
        return {}
    return {name: waits(providers, record.out) for name, providers in record.waiting.items()}
