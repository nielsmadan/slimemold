from datetime import time
from pathlib import Path

import pytest

from slimemold.diagnostics.cleanup_config import (
    ConfigError,
    ExactTarget,
    Settings,
    check_placement,
    load_settings,
    parse_settings,
)

HOME = Path("/home/me")
ROOTS = 'work_roots = ["/home/me/work"]\nclone_roots = ["/home/me/clones"]\n'
TARGET = '[[exact_targets]]\npath = "{}"\ndev = 1\nino = 2\nkind = "{}"\n'


def test_defaults_only_list() -> None:
    assert parse_settings(ROOTS, home=HOME) == Settings(
        mode="dry_run",
        work_roots=(Path("/home/me/work"),),
        clone_roots=(Path("/home/me/clones"),),
        worktree_min_age_hours=24,
        scratch_min_age_hours=48,
    )


def test_every_key_is_read() -> None:
    text = (
        'mode = "apply"\nat = "04:30"\nzone = "Europe/Berlin"\n'
        + ROOTS
        + 'scratch_roots = ["/home/me/scratch/"]\n'
        + "worktree_min_age_hours = 1\nscratch_min_age_hours = 2\n"
        + TARGET.format("/private/tmp/old", "cargo_target")
    )

    assert parse_settings(text, home=HOME) == Settings(
        mode="apply",
        at=time(4, 30),
        zone="Europe/Berlin",
        work_roots=(Path("/home/me/work"),),
        clone_roots=(Path("/home/me/clones"),),
        scratch_roots=(Path("/home/me/scratch"),),
        worktree_min_age_hours=1,
        scratch_min_age_hours=2,
        exact_targets=(ExactTarget(Path("/private/tmp/old"), 1, 2, "cargo_target"),),
    )


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param("", "names no work_roots", id="nothing-to-do"),
        pytest.param("mode = [", "invalid TOML", id="toml"),
        pytest.param(ROOTS + "force = true", "unknown keys", id="unknown-key"),
        pytest.param(ROOTS + 'mode = "delete"', "mode must be", id="mode"),
        pytest.param(ROOTS + 'at = "4:30"', "at must be HH:MM", id="time"),
        pytest.param(ROOTS + 'zone = "Mars/Base"', "unknown IANA", id="zone"),
        pytest.param(ROOTS + "worktree_min_age_hours = 0", "between 1 and", id="zero-hours"),
        pytest.param(ROOTS + "scratch_min_age_hours = true", "between 1 and", id="hours-type"),
        pytest.param('work_roots = ["/home/me/work"]', "need clone_roots", id="no-clones"),
        pytest.param('scratch_roots = "/x"', "must be a list", id="not-a-list"),
        pytest.param('scratch_roots = ["x"]', "absolute paths", id="relative"),
        pytest.param('scratch_roots = ["~/x"]', "absolute paths", id="tilde"),
        pytest.param('scratch_roots = ["/x/../y"]', "'..'", id="dots"),
        pytest.param('scratch_roots = ["/"]', "root directory", id="root"),
        pytest.param('scratch_roots = ["//"]', "root directory", id="double-slash"),
        pytest.param('scratch_roots = ["/home/me"]', "home directory", id="home"),
        pytest.param('scratch_roots = ["/home"]', "home directory", id="above-home"),
        pytest.param('scratch_roots = ["/x", "/x/y"]', "overlap each other", id="overlap"),
        pytest.param('scratch_roots = ["/private/tmp"]', "shared temporary", id="shared-tmp"),
        pytest.param('scratch_roots = ["/private"]', "shared temporary", id="above-shared-tmp"),
        pytest.param(
            'work_roots = ["/x/work"]\nclone_roots = ["/x"]', "overlap clone_roots", id="in-clones"
        ),
        pytest.param(
            'work_roots = ["/x"]\nclone_roots = ["/x/clones"]',
            "overlap clone_roots",
            id="above-clones",
        ),
        pytest.param(
            ROOTS + 'scratch_roots = ["/home/me/work/tmp"]', "overlap scratch_roots", id="mixed"
        ),
        pytest.param(TARGET.format("/x", "folder"), "kind must be", id="target-kind"),
        pytest.param('[[exact_targets]]\npath = "/x"', "exactly path, dev", id="target-keys"),
        pytest.param(
            TARGET.format("/x", "quarantine").replace("1", "-1"), "non-negative", id="target-dev"
        ),
        pytest.param(
            ROOTS + TARGET.format("/home/me/clones/a/target", "cargo_target"),
            "overlap clone_roots",
            id="target-in-clone",
        ),
        pytest.param(
            'scratch_roots = ["/x/y"]\n' + TARGET.format("/x", "quarantine"),
            "contain a configured root",
            id="target-above-root",
        ),
    ],
)
def test_unsafe_config_is_refused(text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_settings(text, home=HOME)


def test_this_machines_temporary_directory_is_no_scratch_root() -> None:
    settings = Settings(scratch_roots=(Path("/var/folders/a/T"),))

    with pytest.raises(ConfigError, match="shared temporary"):
        check_placement(settings, home=HOME, temporary=(Path("/var/folders/a/T"),))


def test_missing_config_is_unconfigured(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "cleanup.toml", home=HOME) is None


def test_dangling_config_link_is_refused(tmp_path: Path) -> None:
    link = tmp_path / "cleanup.toml"
    link.symlink_to(tmp_path / "gone")

    with pytest.raises(ConfigError, match="leads to no file"):
        load_settings(link, home=HOME)
