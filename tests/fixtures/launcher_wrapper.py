import json
import os
import sys
from pathlib import Path

from slimemold.launcher import StartHeld, prepare_launch

CREDENTIALS = ("FIXTURE_PROVIDER_TOKEN", "FIXTURE_GIT_TOKEN")


def event(root: Path, label: str) -> None:
    with (root / "events").open("a") as stream:
        print(label, file=stream)


def inject(root: Path, encoded_plan: str) -> None:
    plan = json.loads(encoded_plan)
    role, argv = plan["role"], plan["argv"]
    runtime, handle = plan["runtime"], plan["handle"]
    event(root, f"inject:{role}")
    if (root / "rotate").is_file():
        replacement = root / "next"
        replacement.symlink_to(root / "v2")
        replacement.replace(root / "current")
    if (root / "move-endpoint-alias").is_file():
        replacement = root / "next-alias"
        replacement.symlink_to(root / "wrong-runtime")
        replacement.replace(root / "endpoint-alias")
    if runtime is not None and role in ("codex-server", "codex-ui"):
        uri = argv[-1] if role == "codex-server" else argv[-2]
        if Path(uri.removeprefix("unix://")).parent.resolve() != Path(runtime):
            sys.exit("Codex endpoint parent changed after preparation")
    env = {
        "HOME": str(root / "home"),
        "PATH": f"{root / 'bin'}:/usr/bin:/bin",
        "CLAUDE_CONFIG_DIR": str(root / "homes/claude"),
        "CODEX_HOME": str(root / "homes/codex"),
        "PI_CODING_AGENT_DIR": str(root / "homes/pi/agent"),
        "GIT_CONFIG_GLOBAL": str(root / "gitconfig"),
        **plan["identity"],
    }
    if role == "opencode":
        home = root / "homes/opencode"
        env.update({"OPENCODE_CONFIG_DIR": str(home), "OPENCODE_DB": str(home / "opencode.db")})
    if plan["state"] is not None:
        env["XDG_STATE_HOME"] = plan["state"]
    if runtime is not None:
        env["BELLHOP_RUNTIME_DIR"] = runtime
    if role != "codex-ui":
        env.update({key: os.environ[key] for key in CREDENTIALS})
    if handle is not None and role == "codex-server":
        env["AC_CODEX_SPORE_STARTUP"] = "1"
    if handle is not None and role == "pi":
        assert Path(plan["prompt"]).stem == handle and plan["native"] is not None
        env.update({"AC_PI_SPORE_HANDLE": handle, "AC_PI_SPORE_SESSION": plan["native"]})
    os.execvpe(argv[0], argv, env)  # noqa: S606


def prepare(root: Path, harness: str, args: list[str]) -> int:
    configured = os.environ.get("BELLHOP_RUNTIME_DIR")
    state = os.environ.get("XDG_STATE_HOME")
    try:
        plan = prepare_launch(
            harness, args, home=root / "home", runtime_dir=Path(configured) if configured else None
        )
    except StartHeld as held:
        print(held, file=sys.stderr)
        return held.exit_code
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    payload = json.dumps(
        {
            "role": plan.role,
            "argv": plan.argv,
            "identity": dict(plan.identity_env),
            "prompt": str(plan.prompt_file),
            "native": str(plan.native_session_id) if plan.native_session_id else None,
            "handle": plan.dispatch_handle,
            "runtime": str(plan.runtime_dir) if plan.runtime_dir is not None else None,
            "state": state,
        }
    )
    os.execve(  # noqa: S606
        sys.executable,
        [sys.executable, "-I", __file__, str(root), "--fixture-inject", payload],
        {
            "PATH": "/usr/bin:/bin",
            "HOME": str(root / "home"),
            "BELLHOP_RUNTIME_DIR": str(root / "wrong-runtime"),
            "XDG_STATE_HOME": str(root / "wrong-state"),
            "SLIMEMOLD_PYTHON": str(root / "wrong-python"),
            "SLIMEMOLD_LAUNCH_ID": "injected-id",
            "SLIMEMOLD_LAUNCH_AGENT": "injected-agent",
            **dict.fromkeys(CREDENTIALS, "synthetic-only"),
        },
    )


if __name__ == "__main__":
    root = Path(sys.argv[1])
    if not (root / ".launcher-fixture").is_file():
        sys.exit("this wrapper requires an isolated launcher fixture")
    if sys.argv[2] == "--fixture-inject":
        inject(root, sys.argv[3])
    else:
        sys.exit(prepare(root, sys.argv[2], sys.argv[3:]))
