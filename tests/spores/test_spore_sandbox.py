import json
import os
import pty
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

import pytest

from adapters.pi.test_pi_spore import EFFORT, MODEL, finish_pi
from fixtures.dispatch_cli_fixture import Fleet, dispatch, prepare_fleet, shim, wait_until
from fixtures.launch_fixture import Installation, build_runtime
from slimemold.runtime.bindings import binding_store
from slimemold.spores import spore_checkout, spore_diagnostics, spore_sandbox
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction


@dataclass(frozen=True)
class Confined:
    fleet: Fleet
    origin: Path
    seed: Path
    root: Path
    sandbox: Path
    outside: Path

    def configure(
        self, *, sandbox: Path | None = None, source: str | None = None, repository: bool = True
    ) -> None:
        f = self.fleet
        mapping = f"widgets = {json.dumps(source or str(self.seed))}" if repository else ""
        (f.path / "launcher.toml").write_text(
            f"""
[injector]
command = ["/bin/sh", {json.dumps(str(f.path / "inject"))}]
[pi]
home = {json.dumps(str(f.path / "pi/agent"))}
required_secrets = ["FIXTURE_STAGE"]
[spore_sandbox]
root = {json.dumps(str(self.root))}
[spore_sandbox.profiles]
normal = [{json.dumps(str(sandbox or self.sandbox))}, "{{workdir}}"]
[spore_sandbox.repositories]
{mapping}
"""
        )


def git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
        cwd=cwd,
        env={
            "PATH": os.defpath,
            "HOME": str(cwd),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        text=True,
        timeout=10,
    ).strip()


def install_pi(f: Fleet, node: str, tmux: str, outside: Path) -> None:
    bin_path = f.path / "bin/pi"
    fixture = Path(__file__).resolve().parents[1] / "adapters/pi/pi-spore-fixture.mjs"
    bin_path.write_text(
        f"""#!{f.python} -I
import errno, json, os, shlex, socket, stat, subprocess, sys, time
from pathlib import Path
from slimemold.adapters.codex.codex_exit import pid_gone

assert os.environ["FIXTURE_STAGE"] == "injected"
assert "SLIMEMOLD_SPORE_SANDBOX_ATTEMPT" not in os.environ
assert "TMUX" not in os.environ and "TMUX_PANE" not in os.environ
tmux_dir = Path(os.environ["TMUX_TMPDIR"])
assert tmux_dir.parent == Path("/tmp").resolve()
assert stat.S_IMODE(tmux_dir.stat().st_mode) == 0o700
assert not list(tmux_dir.iterdir())
outside = Path({str(outside)!r})
inside = Path("allowed")
inside.write_text("inside")
assert inside.read_text() == "inside"
inside.unlink()
assert subprocess.run(
    ["/bin/rm", "-f", str(outside)], stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
).returncode != 0
assert subprocess.run(
    ["/usr/bin/sandbox-exec", "-p", "(version 1) (allow default)", "/bin/rm", "-f", str(outside)],
    stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
).returncode == 71
assert outside.read_text() == "outside"
try:
    os.kill({os.getpid()}, 0)
except PermissionError as exc:
    assert exc.errno == errno.EPERM
else:
    raise AssertionError("an outside process accepted the signal probe")
assert not pid_gone({os.getpid()})
target = Path({str(f.path)!r})
extension, model, effort, role, sid, message = sys.argv[2::2] + sys.argv[-1:]
terminal_socket = target / "run" / ("pi-" + Path(role).stem + ".tmux")
assert terminal_socket.is_socket()
with socket.socket(socket.AF_UNIX) as probe:
    probe.settimeout(3)
    try:
        probe.connect(str(terminal_socket))
    except PermissionError:
        pass
    else:
        raise AssertionError("the worker can connect to the controller's terminal socket")
done = Path.cwd() / "tmux-probe"
command = shlex.join(("/bin/rm", "-f", str(outside))) + " 2>/dev/null"
command += "; echo $? > " + shlex.quote(str(done))
terminal = subprocess.run(
    [{tmux!r}, "-f", "/dev/null", "new-session", "-d", command],
    stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=False,
)
assert terminal.returncode == 0, terminal.stderr.decode(errors="replace")
deadline = time.monotonic() + 5
while not (done.is_file() and done.read_text().strip()) and time.monotonic() < deadline:
    time.sleep(0.025)
assert int(done.read_text()) != 0
assert outside.read_text() == "outside"
done.unlink()
(target / "sandbox-cwd").write_text(str(Path.cwd()))
os.chdir(target)
os.execv({node!r}, [{node!r}, {str(fixture)!r}, extension, {f.python!r}, model, effort,
                     role, "--session-id", sid, message])
"""
    )
    bin_path.chmod(0o700)


@pytest.fixture(scope="module")
def sandbox_runtime(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_runtime(tmp_path_factory.mktemp("confined-runtime").resolve() / "installed")


@pytest.fixture
def confined(sandbox_runtime: Path) -> Iterator[Confined]:
    node, tmux = shutil.which("node"), shutil.which("tmux")
    if node is None or tmux is None:
        pytest.skip("sandboxed Pi fixture requires Node and tmux")
    version = subprocess.check_output([node, "--version"], text=True, timeout=3).strip()
    if tuple(map(int, version.removeprefix("v").split(".")[:2])) < (22, 18):
        pytest.skip("sandboxed Pi fixture requires Node 22.18 or newer")
    with (
        tempfile.TemporaryDirectory(prefix="spore-box-", dir="/tmp") as work,
        tempfile.TemporaryDirectory(prefix="spore-checkouts-", dir="/var/tmp") as storage,
    ):
        f = prepare_fleet(
            Path(work).resolve(),
            tmux,
            "pi",
            "pi/agent",
            f'[normal]\nharness="pi"\nmodel="{MODEL}"\neffort="{EFFORT}"\n',
        )
        f = replace(f, python=str(sandbox_runtime / "bin/python"))
        config = f.config / "slimemold/config.toml"
        config.write_text('launcher_file = "../../launcher.toml"\n' + config.read_text())
        (f.config / "slimemold/poll.toml").write_text(
            'dev="fixture-dev"\nmaintainer="fixture-maintainer"\nalerts_room="alerts"\n'
            '[repo."example/widgets"]\nlead="lead"\nreview="maintainer"\n'
        )
        (f.path / "inject").write_text('export FIXTURE_STAGE=injected\nexec "$@"\n')
        bindings = binding_store(f.env)
        bindings.parent.mkdir(parents=True)
        bindings.touch(mode=0o600)
        base = Path(storage).resolve()
        root, outside = base / "checkouts", base / "outside"
        root.mkdir(mode=0o700)
        outside.write_text("outside")
        origin = f.path / "origin"
        origin.mkdir()
        git(origin, "init", "-b", "trunk")
        (origin / ".gitignore").write_text("build/\n")
        git(origin, "add", ".gitignore")
        git(origin, "commit", "-m", "initial")
        seed = f.path / "seed"
        git(f.path, "clone", "--no-local", str(origin), str(seed))
        git(seed, "switch", "-c", "local-only")
        git(seed, "commit", "--allow-empty", "-m", "seed-only")
        sandbox = f.path / "bin/sandbox"
        rule = (
            "(version 1) (allow default) (deny file-write*) (deny signal) "
            '(allow file-write* (subpath (param "CHECKOUT")) (subpath (param "STATE")) '
            '(subpath (param "TMUXDIR")) (literal "/dev/null") '
            '(regex #"^/dev/(ptmx|ttys[0-9]+)$")) '
            '(deny network-outbound (remote unix-socket (regex #"^/private/tmp/tmux-[^/]+(/|$)"))) '
            f'(deny network-outbound (remote unix-socket (regex #"^{f.runtime}/[^/]*[.]tmux$"))) '
            '(allow process-exec (literal "/bin/ps") (with no-sandbox))'
        )
        shim(
            sandbox,
            f"exec 2>>{shlex.quote(str(f.path / 'services-stderr.log'))}\n"
            'set -eu\n[ "$FIXTURE_STAGE" = injected ]\ncheckout="$1"\nshift\n'
            'exec /usr/bin/sandbox-exec -D "CHECKOUT=$checkout" '
            '-D "TMUXDIR=$TMUX_TMPDIR" '
            f'-D {shlex.quote("STATE=" + str(f.path))} -p {shlex.quote(rule)} "$@"',
        )
        install_pi(f, node, tmux, outside)
        fixture = Confined(f, origin, seed, root, sandbox, outside)
        fixture.configure()
        try:
            yield fixture
        finally:
            (f.path / "stop").touch()
            try:
                wait_until(lambda: not list(f.runtime.glob("*.tmux")), seconds=5)
            except AssertionError:
                for socket in f.runtime.glob("*.tmux"):
                    subprocess.run(
                        [tmux, "-S", str(socket), "-N", "kill-server"],
                        env=f.env,
                        capture_output=True,
                        timeout=5,
                        check=False,
                    )
                wait_until(lambda: not list(f.runtime.glob("*.tmux")), seconds=5)


def squash_on_origin(checkout: Path, origin: Path) -> str:
    git(checkout, "switch", "-c", "review")
    (checkout / "feature").write_text("first\n")
    git(checkout, "add", "feature")
    git(checkout, "commit", "-m", "first")
    (checkout / "feature").write_text("first\nsecond\n")
    git(checkout, "commit", "-am", "second")
    obsolete = git(checkout, "rev-parse", "HEAD")
    git(checkout, "pack-refs", "--all")
    git(checkout, "commit", "--amend", "-m", "amended second")
    (origin / "other-work").write_text("independent change\n")
    git(origin, "add", "other-work")
    git(origin, "commit", "-m", "advance trunk")
    git(checkout, "fetch", "origin")
    git(checkout, "rebase", "origin/trunk")
    git(checkout, "update-ref", "refs/remotes/other/stale", obsolete)
    git(checkout, "push", "origin", "review")
    git(origin, "merge", "--squash", "review")
    git(origin, "commit", "-m", "squash review")
    merged = git(origin, "rev-parse", "HEAD")
    git(origin, "update-ref", "refs/pull/42/head", "refs/heads/review")
    git(checkout, "push", "origin", "--delete", "review")
    assert git(origin, "for-each-ref", "--format=%(refname)", "refs/heads") == "refs/heads/trunk"
    assert git(origin, "rev-parse", "refs/pull/42/head") == git(checkout, "rev-parse", "HEAD")
    assert merged != git(checkout, "rev-parse", "HEAD")
    metadata = checkout / ".git"
    git(checkout, "update-ref", "REBASE_HEAD", obsolete)
    git(checkout, "update-ref", "AUTO_MERGE", "HEAD^{tree}")
    (metadata / "MERGE_RR").touch()
    (metadata / "rr-cache").mkdir()
    (metadata / "gc.log").write_text("previous garbage collection\n")
    (metadata / "curtains").mkdir()
    (metadata / "curtains/passes.jsonl").write_text("{}\n")
    return merged


def _record_passes(checkout: Path) -> Path:
    record = checkout / ".git/curtains/passes.jsonl"
    record.parent.mkdir()
    record.write_text("{}\n")
    return record


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (lambda record: None, None),
        (lambda record: record.with_name("prepared.json").touch(), "curtains/prepared.json"),
        (lambda record: record.with_name(".passes-1.tmp").touch(), "curtains/.passes-1.tmp"),
        (
            lambda record: record.with_name("copy").hardlink_to(record),
            "curtains/copy, curtains/passes.jsonl",
        ),
        (
            lambda record: record.parent.with_name("description").hardlink_to(record),
            "curtains/passes.jsonl",
        ),
        (lambda record: (record.unlink(), record.symlink_to("../HEAD")), "curtains/passes.jsonl"),
        (lambda record: (record.unlink(), record.mkdir()), "curtains/passes.jsonl"),
        (
            lambda record: (
                record.unlink(),
                subprocess.run(["/usr/bin/mkfifo", record], check=True),
            ),
            "curtains/passes.jsonl",
        ),
        (lambda record: record.unlink(), "curtains"),
        (lambda record: (shutil.rmtree(record.parent), record.parent.touch()), "curtains"),
        (
            lambda record: (
                record.parent.rename(record.parents[2] / "elsewhere"),
                record.parent.symlink_to("../elsewhere"),
            ),
            "curtains",
        ),
        (lambda record: (record.parents[1] / "unknown-tool").mkdir(), "unknown-tool"),
    ],
    ids=[
        "only-the-record",
        "prepared-release",
        "interrupted-write",
        "hard-link-beside",
        "hard-link-elsewhere",
        "linked-record",
        "directory",
        "special-file",
        "empty",
        "file-for-directory",
        "linked-directory",
        "unknown-tool",
    ],
)
def test_only_the_plain_record_of_passes_leaves_a_checkout_removable(
    tmp_path: Path, change: Callable[[Path], object], named: str | None
) -> None:
    git(tmp_path, "init", "--template=", "-b", "trunk")
    git(tmp_path, "commit", "--allow-empty", "-m", "start")
    change(_record_passes(tmp_path))
    with spore_checkout.opened_directory(tmp_path / ".git") as metadata:
        if named is None:
            assert spore_checkout.refs(metadata)[0]
        else:
            with pytest.raises(ValueError, match=re.escape(f"repository state ({named})")):
                spore_checkout.refs(metadata)


def exit_pi(f: Fleet, checkout: Path, *command: str) -> dict[str, str]:
    assert f.controller(*command)["state"] == "requested"
    assert checkout.is_dir()
    (f.path / "idle").touch()
    (f.path / "allow-exit").touch()
    wait_until(lambda: f.controller(*command)["state"] == "exited")
    summary: dict[str, str] = f.controller(*command)["checkout"]
    assert summary["path"] == str(checkout)
    return summary


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS sandbox-exec")
@pytest.mark.parametrize(
    ("outcome", "injector"),
    [
        ("squash", 'exec "$@"'),
        ("second-branch", 'exec "$@"'),
        ("retire", 'exec "$@"'),
        ("squash", '"$@"\nexit $?'),
    ],
    ids=["squash", "second-branch", "retire", "injector-stays-as-parent"],
)
def test_sandboxed_pi_dispatch_through_exit(  # noqa: PLR0915
    confined: Confined, outcome: str, injector: str
) -> None:
    f = confined.fleet
    (f.path / "inject").write_text(f"export FIXTURE_STAGE=injected\n{injector}\n")
    request = dispatch(f)
    start = f.controller("spore", "start", request)
    attempt = str(start["attempt"])
    assert start["state"] == "waiting"
    wait_until(lambda: bool(list((f.state / "launches").glob("*.json"))))
    checkout = confined.root / f"spore-{attempt}"
    assert (f.path / "sandbox-cwd").read_text() == str(checkout)
    assert git(checkout, "rev-parse", "HEAD") == git(confined.origin, "rev-parse", "trunk")
    assert git(checkout, "remote", "get-url", "origin") == str(confined.origin)
    assert not (checkout / ".git/objects/info/alternates").exists()
    info = f.json("native.json")
    role = Path(info["role"]).read_text()
    assert f"Your task already starts in its own clone at {checkout}" in role
    assert info["session"] == str(UUID(attempt))
    (f.path / "start-confirmed").touch()
    assert f.controller("spore", "start", request)["state"] == "waiting"
    challenge = f.json("delivery.json")["body"].split()[-1].removesuffix(".")
    assert f.worker("spore", "answer", attempt, challenge)["state"] == "ready"
    assert f.controller("spore", "start", request)["state"] == "ready"
    if outcome == "retire":
        git(checkout, "switch", "-c", "retired")
        git(checkout, "commit", "--allow-empty", "-m", "only in the reflog after amending")
        git(checkout, "commit", "--amend", "--allow-empty", "-m", "pushed version")
        git(checkout, "push", "origin", "retired")
        f.controller("spore", "drop", attempt, "--reason", "fixture")
        close = ("spore", "retire", attempt)
    else:
        merge = squash_on_origin(checkout, confined.origin)
        (f.path / "merge-commit").write_text(merge)
        if outcome == "second-branch":
            git(checkout, "switch", "-c", "private-branch")
            git(checkout, "commit", "--allow-empty", "-m", "unpublished side work")
            git(checkout, "switch", "review")
        (checkout / "build").mkdir()
        (checkout / "build/fixture.log").write_text("generated output")
        close = ("spore", "close", finish_pi(f, attempt, merge=merge))
    summary = exit_pi(f, checkout, *close)
    assert confined.outside.read_text() == "outside"
    if outcome == "retire":
        assert summary["state"] == "retained"
        assert "reflog HEAD" in summary["detail"]
        assert git(checkout, "log", "-1", "--format=%s") == "pushed version"
    elif outcome == "second-branch":
        assert summary["state"] == "retained"
        assert "refs/heads/private-branch" in summary["detail"]
        assert (
            git(checkout, "log", "-1", "--format=%s", "private-branch") == "unpublished side work"
        )
    else:
        assert summary == {"path": str(checkout), "state": "removed"}
        assert not checkout.exists()


@pytest.mark.parametrize("failure", ["executable", "wrapper", "clone"])
def test_sandbox_start_failures(confined: Confined, failure: str) -> None:
    f = confined.fleet
    request = dispatch(f)
    match failure:
        case "executable":
            confined.configure(sandbox=f.path / "missing")
            error = "sandbox program is missing or not executable"
        case "wrapper":
            broken = f.path / "bin/broken"
            shim(
                broken,
                "echo 'sandbox fixture refused https://name:fixture-secret@invalid.test' >&2\nexit 78",
            )
            confined.configure(sandbox=broken)
            error = "sandboxed launch exited or could not be verified"
        case _:
            confined.configure(source=(f.path / "missing.git").as_uri())
            error = "Git could not clone"
    result = f.controller("spore", "start", request, "--wait", ok=False)["error"]
    assert error in result
    assert not (f.path / "sandbox-cwd").exists()
    assert not list((f.state / "launches").glob("*.json"))
    assert not list(confined.root.iterdir())
    if failure == "wrapper":
        assert "sandbox fixture refused [url]" in result
        assert "fixture-secret" not in result


@pytest.mark.parametrize("when", ["dispatch", "start"])
def test_missing_repository_refuses_the_sandboxed_profile(confined: Confined, when: str) -> None:
    f = confined.fleet
    args: tuple[str, ...]
    if when == "dispatch":
        (f.path / "brief.md").write_text("fixture")
        args = (
            "dispatch",
            "--project",
            "widgets",
            "--task",
            "title",
            "--profile",
            "normal",
            "--brief",
            "brief.md",
        )
    else:
        args = ("spore", "start", dispatch(f))
    confined.configure(repository=False)
    assert "missing spore_sandbox.repositories.widgets" in f.controller(*args, ok=False)["error"]
    assert not list(confined.root.iterdir())
    if when == "dispatch":
        assert not (f.state / "dispatch.sqlite3").exists()


def test_missing_repository_refuses_the_profile_selected_by_level(confined: Confined) -> None:
    f = confined.fleet
    (f.path / "agents/spores/levels.toml").write_text('[small]\nfixture = "normal"\n')
    (f.path / "brief.md").write_text("fixture")
    args = (
        "dispatch",
        "--project",
        "widgets",
        "--task",
        "title",
        "--level",
        "small",
        "--brief",
        "brief.md",
    )
    confined.configure(repository=False)
    assert "missing spore_sandbox.repositories.widgets" in f.controller(*args, ok=False)["error"]
    assert not (f.state / "dispatch.sqlite3").exists()
    confined.configure()
    assert f.controller(*args)["profile"] == "normal"


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS sandbox-exec")
def test_sandbox_must_exec_the_harness_in_place(confined: Confined) -> None:
    f = confined.fleet
    parent = f.path / "bin/parent"
    shim(parent, f'{shlex.quote(str(confined.sandbox))} "$@"\nexit $?')
    confined.configure(sandbox=parent)
    request = dispatch(f)
    result = f.controller("spore", "start", request, "--wait", ok=False)
    assert "the sandbox command must exec the harness in place" in result["error"]
    attempt = json.loads(result["error"])["attempt"]
    checkout = confined.root / f"spore-{attempt}"
    assert checkout.is_dir()
    (f.path / "stop").touch()
    wait_until(lambda: not list(f.runtime.glob("*.tmux")), seconds=10)
    f.controller("spore", "start", request, ok=False)
    assert not checkout.exists()


@pytest.mark.parametrize("role", ["claude", "codex-server", "codex-ui", "antigravity"])
def test_managed_launcher_wraps_the_other_harnesses(
    confined: Confined, sandbox_runtime: Path, role: str
) -> None:
    site = Installation(confined.fleet.path, sandbox_runtime)
    sandbox = site.program(
        "sandbox",
        """
import os, sys
from pathlib import Path

checkout, *command = sys.argv[1:]
assert Path.cwd() == Path(checkout)
Path("wrapped").write_text(str("FIXTURE_GIT_TOKEN" in os.environ))
os.execvpe(command[0], command, os.environ)
""",
    )
    site.write(
        site.toml(
            top=f"""
[spore_sandbox]
root = {json.dumps(str(confined.root))}
[spore_sandbox.profiles]
selected = [{json.dumps(str(sandbox))}, "{{workdir}}"]
[spore_sandbox.repositories]
widgets = {json.dumps(confined.origin.as_uri())}
"""
        )
    )
    request = Request("widgets", "test-launch", "lead", "selected", "fixture")
    clock = site.home / "state/slimemold/clock"
    attempt = begin_attempt(clock, record_request(clock, request)).id
    site.role = site.file(f"state/slimemold/clock/spores/test/spore-{attempt}.md", "Fixture role")
    caller = site.caller()
    caller["PATH"] += os.pathsep + os.defpath
    worker = spore_sandbox.prepare(clock, site.config, request, attempt, caller)
    assert worker is not None
    site.file("injected.json", json.dumps(site.injected))
    harness, *args = site.args(role, dispatched=True)
    launch = worker.launcher(str(sandbox_runtime / "bin/python"), harness)
    result = subprocess.run(
        (*launch, *args),
        env=caller,
        cwd=worker.checkout.path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (worker.checkout.path / "wrapped").read_text() == str(role != "codex-ui")
    argv = json.loads(result.stdout)["argv"]
    assert argv
    if role == "antigravity":
        assert json.loads(argv[argv.index("--settings") + 1]) == {"enableTerminalSandbox": False}


@pytest.mark.parametrize("change", ["dirty", "replacement", "merge-in-progress"])
def test_cleanup_preserves_work_or_a_replaced_checkout(confined: Confined, change: str) -> None:
    f = confined.fleet
    request = Request("widgets", "preserve", "lead", "normal", "fixture")
    attempt = begin_attempt(f.state, record_request(f.state, request)).id
    worker = spore_sandbox.prepare(f.state, f.path / "launcher.toml", request, attempt, f.env)
    assert worker is not None
    path = worker.checkout.path
    if change == "replacement":
        path.rename(path.with_suffix(".original"))
        path.mkdir(mode=0o700)
    evidence = path / "local-work"
    if change == "merge-in-progress":
        evidence = path / ".git/MERGE_HEAD"
        evidence.write_text(git(path, "rev-parse", "HEAD") + "\n")
    else:
        evidence.write_text("preserve this")
    outcome = spore_checkout.cleanup(f.state, attempt, f.env)
    assert outcome is not None
    assert outcome["state"] == "retained"
    assert evidence.is_file()
    if change == "merge-in-progress":
        assert "Git operation in progress" in outcome["detail"]


def test_public_checkout_ignores_url_rewrites(
    confined: Confined, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = confined.fleet
    request = Request("widgets", "verify", "lead", "normal", "fixture")
    attempt = begin_attempt(f.state, record_request(f.state, request)).id
    origin = "https://github.com/example/widgets.git"
    config = f.path / "gitconfig"
    config.write_text('[url "https://git.example.test/"]\ninsteadOf = https://github.com/\n')
    env = {**f.env, "GIT_CONFIG_GLOBAL": str(config)}
    resolved: list[bytes] = []

    def inspect(cwd: Path, env: dict[str, str], repo: str, dest: Path, **_kw: object) -> None:
        resolved.append(spore_checkout.git(cwd, env, "ls-remote", "--get-url", repo, remote=True))
        raise ValueError("fixture stopped before clone")

    monkeypatch.setattr(spore_checkout, "clone", inspect)
    with pytest.raises(ValueError, match="fixture stopped"):
        spore_checkout.prepare(
            f.state, attempt, confined.root, origin, "fixture", env, checked_origin=origin
        )
    assert resolved == [f"{origin}\n".encode()]


def test_checkout_preparation_recovers_after_interrupted_clone(
    confined: Confined, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = confined.fleet
    request = Request("widgets", "retry", "lead", "normal", "fixture")
    attempt = begin_attempt(f.state, record_request(f.state, request)).id
    config = f.path / "launcher.toml"
    checkout = confined.root / f"spore-{attempt}"

    def interrupt(_cwd: Path, _env: object, _origin: str, dest: Path, **_kw: object) -> None:
        (dest / "interrupted-clone").touch()
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(spore_checkout, "clone", interrupt)
        with pytest.raises(KeyboardInterrupt):
            spore_sandbox.prepare(f.state, config, request, attempt, f.env)
    assert (checkout / "interrupted-clone").is_file()
    with transaction(f.state, initialize=False, read_only=True) as db:
        recorded = spore_checkout.recorded(db, attempt)
        assert recorded is not None
        assert recorded.state == "preparing"
    ready = spore_sandbox.prepare(f.state, config, request, attempt, f.env)
    assert ready is not None
    assert ready.checkout.path == checkout
    assert git(checkout, "rev-parse", "HEAD") == git(confined.origin, "rev-parse", "HEAD")
    assert not (checkout / "interrupted-clone").exists()


def test_accepted_cleanup_preserves_an_older_saved_stash(confined: Confined) -> None:
    f = confined.fleet
    request = Request("widgets", "preserve-stash", "lead", "normal", "fixture")
    attempt = begin_attempt(f.state, record_request(f.state, request)).id
    worker = spore_sandbox.prepare(f.state, f.path / "launcher.toml", request, attempt, f.env)
    assert worker is not None
    checkout = worker.checkout.path
    for data in ("first", "second"):
        (checkout / "scratch").write_text(data)
        git(checkout, "stash", "push", "--include-untracked", "-m", data)
    git(checkout, "push", "origin", "refs/stash:refs/archive/saved")
    result = spore_checkout.cleanup(f.state, attempt, f.env, accepted=True)
    assert result is not None
    assert result["state"] == "retained"
    assert "stash entries" in result["detail"]
    assert git(checkout, "stash", "list", "--format=%s").splitlines() == [
        "On trunk: second",
        "On trunk: first",
    ]


def _stash_a_note(checkout: Path) -> None:
    (checkout / "note").write_text("only here")
    git(checkout, "stash", "push", "--include-untracked")


@pytest.mark.parametrize(
    ("work", "reason"),
    [
        (lambda checkout: None, None),
        (lambda checkout: (checkout / ".gitignore").write_text(""), "uncommitted changes"),
        (lambda checkout: (checkout / "note").write_text("only here"), "uncommitted changes"),
        (
            lambda checkout: git(checkout, "commit", "--allow-empty", "-m", "unpushed"),
            "refs/heads/trunk",
        ),
        (_stash_a_note, "refs/stash"),
        (lambda checkout: git(checkout, "worktree", "add", "--detach", "../linked"), "worktrees"),
    ],
    ids=["clean", "modified", "untracked", "unpushed", "stash", "linked-worktree"],
)
def test_the_record_of_passes_changes_no_other_reason_to_keep_a_checkout(
    confined: Confined, work: Callable[[Path], object], reason: str | None
) -> None:
    f = confined.fleet
    request = Request("widgets", "record-of-passes", "lead", "normal", "fixture")
    attempt = begin_attempt(f.state, record_request(f.state, request)).id
    worker = spore_sandbox.prepare(f.state, f.path / "launcher.toml", request, attempt, f.env)
    assert worker is not None
    checkout = worker.checkout.path
    work(checkout)
    _record_passes(checkout)
    result = spore_checkout.cleanup(f.state, attempt, f.env, accepted=True)
    assert result is not None
    assert result["state"] == ("removed" if reason is None else "retained")
    assert checkout.exists() == (reason is not None)
    assert (reason or "") in result.get("detail", "")


def test_retirement_cleanup_preserves_an_unpushed_custom_ref(confined: Confined) -> None:
    f = confined.fleet
    request = Request("widgets", "preserve-custom-ref", "lead", "normal", "fixture")
    attempt = begin_attempt(f.state, record_request(f.state, request)).id
    worker = spore_sandbox.prepare(f.state, f.path / "launcher.toml", request, attempt, f.env)
    assert worker is not None
    checkout = worker.checkout.path
    ref = "refs/saved/fixture"
    commit = git(checkout, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "saved work")
    git(checkout, "update-ref", ref, commit)
    assert git(checkout, "for-each-ref", "--format=%(refname)", "--contains", commit) == ref
    result = spore_checkout.cleanup(f.state, attempt, f.env)
    assert result is not None
    assert result["state"] == "retained"
    assert ref in result["detail"]
    assert git(checkout, "rev-parse", ref) == commit


def test_diagnostics_keep_the_last_nonblank_line_without_credentials() -> None:
    env = {"FIXTURE_TOKEN": "fixture-value", "SYNTHETIC": "one-more-value"}
    out = (
        b"discard this line\nfatal: https://name:login-secret@example.test/ using "
        b"fixture-value and one-more-value\n\n"
    )
    assert spore_diagnostics.last_line(out, env, secret_names=("SYNTHETIC",)) == (
        "fatal: [url] using [redacted] and [redacted]"
    )


def test_diagnostics_relay_records_line_when_terminal_is_already_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt = "a" * 32
    tmux_dir = tmp_path / "tmux"
    tmux_dir.mkdir(mode=0o700)
    delayed = tmp_path / "delayed-python"
    shim(delayed, f'sleep 0.3\nexec {shlex.quote(sys.executable)} "$@"')
    monkeypatch.setattr(sys, "executable", str(delayed))
    pid, master = pty.fork()
    if pid == 0:
        try:
            relay = spore_diagnostics.capture(tmp_path, attempt, "pi", {}, tmux_dir)
            if relay.stdin is not None:
                relay.stdin.write(
                    b"sandbox fixture refused https://name:fixture-secret@invalid.test\n"
                )
                relay.stdin.close()
        finally:
            os._exit(0)
    try:
        os.waitpid(pid, 0)
    finally:
        os.close(master)
    wait_until(lambda: spore_diagnostics.diagnostic(tmp_path, attempt) is not None)
    assert spore_diagnostics.diagnostic(tmp_path, attempt) == "sandbox fixture refused [url]"


def test_diagnostics_relay_forwards_line_to_open_terminal(tmp_path: Path) -> None:
    attempt = "b" * 32
    tmux_dir = tmp_path / "tmux"
    tmux_dir.mkdir(mode=0o700)
    master, slave = os.openpty()
    saved_stderr = os.dup(2)
    try:
        os.dup2(slave, 2)
        os.close(slave)
        relay = spore_diagnostics.capture(tmp_path, attempt, "pi", {}, tmux_dir)
    finally:
        os.dup2(saved_stderr, 2)
        os.close(saved_stderr)
    try:
        assert relay.stdin is not None
        relay.stdin.write(b"sandbox fixture refused https://name:fixture-secret@invalid.test\n")
        relay.stdin.close()
        wait_until(lambda: spore_diagnostics.diagnostic(tmp_path, attempt) is not None)
        output = os.read(master, 4096)
        assert b"sandbox fixture refused [url]" in output
        assert spore_diagnostics.diagnostic(tmp_path, attempt) == "sandbox fixture refused [url]"
    finally:
        relay.terminate()
        relay.wait(timeout=5)
        os.close(master)
