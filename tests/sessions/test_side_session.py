import concurrent.futures
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import closing, nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace

import pytest

from fixtures.launch_fixture import Installation, build_runtime
from sessions.test_attach_start import ROUTING
from sessions.test_fork_start import (
    CLAUDE,
    CODEX,
    CODEX_MODEL,
    FOREIGN,
    MODEL,
    PI,
    PI_MODEL,
    PI_PROVIDER,
    SERVER_ENV,
    SERVER_PATH,
)
from sessions.test_terminal import STARTED, envelope, record
from slimemold import cli
from slimemold.adapters.pi import pi_confirm
from slimemold.commands import common as _common
from slimemold.config import service_policy
from slimemold.config.service_policy import ClockPolicy, StartDecision
from slimemold.runtime.layout import Engine, valid_name
from slimemold.runtime.self_exit import SIDE_SESSION, processes, request_exit
from slimemold.sessions import (
    attach_picker,
    fork_attach,
    fork_start,
    launcher,
    side_records,
    side_session,
    terminal,
)
from slimemold.sessions.attach_start import FAILED, PAUSED, REFUSED, Stop
from slimemold.sessions.fork_attach import Edges, Original
from slimemold.sessions.fork_pane import ForkRecord, PaneStart, read_record
from slimemold.sessions.terminal import Opened

TMUX = shutil.which("tmux")
AGENT = "lead-a"


@pytest.fixture(scope="module")
def runtime(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_runtime(tmp_path_factory.mktemp("side-runtimes").resolve() / "v1")


def _write_bellhop_config(
    path: Path, entries: Mapping[str, tuple[str, str, str, Path, Path]]
) -> None:
    blocks = []
    for name, (harness, model, effort, prompt, cwd) in entries.items():
        cmd = json.dumps([f"/fixture/bin/fleet-{harness}", model, effort, str(prompt)])
        blocks.append(f'[agents.{name}]\nharness = "{harness}"\ncwd = "{cwd}"\ncommand = {cmd}\n')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(blocks), encoding="utf-8")


def _write_callboard_store(
    data_home: Path, *participants: tuple[str, str, str | None, str | None, str | None]
) -> Path:
    path = data_home / "callboard/callboard.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS participants (handle TEXT PRIMARY KEY, kind TEXT, "
            "route TEXT, pruned_at TEXT, peer TEXT)"
        )
        db.execute("DELETE FROM participants")
        db.executemany("INSERT INTO participants VALUES (?, ?, ?, ?, ?)", participants)
    path.chmod(0o600)
    return path


class Sides:
    def __init__(self, site: Installation, sockets: Path) -> None:
        self.site = site
        self.sockets = sockets
        self.claude_home = site.home / "homes/claude"
        self.codex_home = site.home / "homes/codex"
        self.pi_home = site.home / "homes/pi/agent"
        self.cwd = site.home / "work"
        self.cwd.mkdir()
        self.prompt = site.file("prompts/lead-a.md", "You are lead-a.\nSide rule: keep notes.\n")
        site.program("claude", CLAUDE)
        site.program("codex", CODEX)
        site.program("pi", PI)
        (site.home / "native").mkdir()
        for name in ("claude", "codex", "pi"):
            (site.home / f"native/{name}").symlink_to(Path(sys.executable).resolve())
        self.socket = self.serve("main")
        self.site.file("injected.json", json.dumps(self.site.injected))

    def serve(self, name: str, session_name: str = "keeper") -> Path:
        socket = self.sockets / name
        env = {"HOME": str(self.site.home), "PATH": SERVER_PATH, **SERVER_ENV}
        command = ("-f", os.devnull, "new-session", "-d", "-s", session_name, "sleep", "600")
        subprocess.run((str(TMUX), "-S", str(socket), *command), env=env, check=True, timeout=10)
        return socket

    def tmux(self, *command: str, socket: Path | None = None) -> str:
        target = self.socket if socket is None else socket
        done = subprocess.run(
            (str(TMUX), "-S", str(target), "-N", *command),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        return done.stdout

    def stop(self) -> None:
        if not self.sockets.exists():
            return
        for sock in list(self.sockets.iterdir()):
            with suppress(subprocess.SubprocessError):
                self.tmux("kill-server", socket=sock)
                deadline = time.monotonic() + 15
                while self.tmux("list-sessions", socket=sock) and time.monotonic() < deadline:
                    time.sleep(0.02)

    def sessions(self, socket: Path | None = None) -> list[str]:
        return [
            name
            for name in self.tmux(
                "list-sessions", "-F", "#{session_name}", socket=socket
            ).splitlines()
            if name != "keeper"
        ]

    def write_bindings(
        self, *rows: tuple[str, str, str], pid: int = 99999, started_at: str = STARTED
    ) -> Path:
        db = self.site.home / ".local/state/bellhop/bellhop.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT, value TEXT)")
            conn.execute("DELETE FROM meta")
            conn.execute("INSERT INTO meta VALUES ('schema_version', '4')")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS bindings ("
                "agent TEXT PRIMARY KEY, harness TEXT, session_id TEXT, tmux_target TEXT, "
                "pid INTEGER, app_server_pid INTEGER, process_started_at TEXT, state TEXT)"
            )
            conn.execute("DELETE FROM bindings")
            for agent, state, tmux_target in rows:
                conn.execute(
                    "INSERT INTO bindings VALUES (?,?,?,?,?,?,?,?)",
                    (agent, "claude", f"sid-{agent}", tmux_target, pid, None, started_at, state),
                )
        db.chmod(0o600)
        return db

    def read_bindings(self, db: Path) -> list[tuple[object, ...]]:
        with closing(sqlite3.connect(db)) as conn:
            return conn.execute("SELECT * FROM bindings ORDER BY agent").fetchall()

    def write_sync_config(self, *agents: str, harness: str = "claude") -> Path:
        names = agents or (AGENT,)
        agents_dir = self.site.home / "defs"
        bellhop_entries: dict[str, tuple[str, str, str, Path, Path]] = {}
        for name in names:
            (agents_dir / name).mkdir(parents=True, exist_ok=True)
            (agents_dir / name / "agent.toml").write_text(
                f'harness = "{harness}"\nmodel = "{MODEL}"\neffort = "high"\n'
            )
            bellhop_entries[name] = (harness, MODEL, "high", self.prompt, self.cwd)
        bellhop = self.site.home / "bellhop.toml"
        _write_bellhop_config(bellhop, bellhop_entries)
        config_file = self.site.home / ".config/slimemold/config.toml"
        config_file.parent.mkdir(parents=True, exist_ok=True)
        config_file.write_text(
            f'agents_dir = "{agents_dir}"\n'
            f'prompt_dir = "{self.site.home / "prompts"}"\n'
            f'wrapper_dir = "{self.site.home / "bin"}"\n'
            f'bellhop_config = "{bellhop}"\n'
            f'default_cwd = "{self.cwd}"\n'
            f'launcher_file = "{self.site.config}"\n'
            f'[homes]\nclaude = "{self.claude_home}"\n'
        )
        return config_file

    def env(self) -> dict[str, str]:
        return {
            "HOME": str(self.site.home),
            "PATH": os.environ["PATH"],
            "XDG_STATE_HOME": str(self.site.home / ".local/state"),
            "XDG_DATA_HOME": str(self.site.home / ".local/share"),
            "XDG_CONFIG_HOME": str(self.site.home / ".config"),
        }

    def edges(
        self,
        *,
        now: float = 1_800_000_000.0,
        reported: Sequence[Mapping[str, object]] = (),
    ) -> Edges:
        env = self.env()

        def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
            if argv and argv[0] == "hooklinesinker":
                payload = {"protocol": 1, "sessions": list(reported), "problems": []}
                return subprocess.CompletedProcess(list(argv), 0, json.dumps(payload), "")
            return terminal.command(argv, env=env)

        return Edges(
            self.site.home,
            env,
            run,
            lambda _: None,
            now=lambda: now,
        )

    def open_original(
        self,
        orig: Original,
        *,
        topic: str | None = None,
        now: float = 1_800_000_000.0,
        reserved: Collection[str] = (),
    ) -> Opened:
        options = side_session.SideOptions(self.site.config, topic)
        return side_session.open_side(
            orig.agent,
            options,
            self.edges(now=now),
            lambda: side_session.SideTarget(orig, reserved),
        )

    def open_claude(
        self,
        agent: str = AGENT,
        *,
        topic: str | None = None,
        now: float = 1_800_000_000.0,
        reserved: Collection[str] = (),
    ) -> Opened:
        orig = Original(agent, MODEL, "high", self.prompt, self.cwd, "claude", "anthropic")
        return self.open_original(orig, topic=topic, now=now, reserved=reserved)

    def runs(self, harness: str) -> list[dict[str, object]]:
        path = self.site.home / f"{harness}-runs"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line]

    def side_dir(self) -> Path:
        return self.site.home / ".local/state/slimemold/clock/side-sessions"


@pytest.fixture
def sides(runtime: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Sides]:
    if TMUX is None:
        pytest.skip("tmux is not installed")
    site_root = tmp_path / "site"
    site_root.mkdir()
    site = Installation(site_root, runtime)
    monkeypatch.setattr(fork_start, "SETTLE_SECONDS", 0.2)
    monkeypatch.setattr(fork_start, "service_home", lambda: site.home)
    monkeypatch.setattr(
        fork_start,
        "runtime_python",
        lambda _prefix, _origin, *, isolated: site.current / "bin/python",
    )
    monkeypatch.setattr(fork_start, "check_start", lambda _python, _home: None)
    monkeypatch.setattr(sys, "prefix", str(site.current))
    with tempfile.TemporaryDirectory(prefix="side-", dir="/tmp") as directory:
        sockets = Path(directory).resolve()
        env: Sides | None = None
        try:
            env = Sides(site, sockets)
            yield env
        finally:
            if env is not None:
                env.stop()
            else:
                for sock in list(sockets.iterdir()):
                    with suppress(subprocess.SubprocessError):
                        subprocess.run(
                            (str(TMUX), "-S", str(sock), "-N", "kill-server"),
                            capture_output=True,
                            check=False,
                            timeout=5,
                        )


def test_session_name_format_and_constraints() -> None:
    named = side_session.session_name("lead-a", 4, "backups")
    assert named == "lead-a-go-4-backups"
    plain = side_session.session_name("lead-a", 4, None)
    assert plain == "lead-a-go-4"
    punct = side_session.session_name("lead-a", 4, "!!! ---")
    assert punct == "lead-a-go-4"
    underscored = side_session.session_name("lead_a", 1, 'Check #{pane_id} "quotes"')
    assert underscored == "lead-a-go-1-check-pane-id-quotes"
    long_name = side_session.session_name(
        "very-long-agent-name-over-twenty-five-chars",
        42,
        "very-long-topic-about-backups-and-restores",
    )
    assert "-go-42-" in long_name
    for item in (named, plain, punct, underscored, long_name):
        assert len(item) <= 40
        assert re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", item)
        assert valid_name(item)
    assert side_session.session_title(named, "backups") == "lead-a-go-4-backups: backups"
    assert side_session.session_title(plain, None) == "lead-a-go-4"
    assert side_session._visible_side_number("lead-a", "lead-a-go-5-go-10") == 5


@pytest.mark.parametrize(
    "bad_topic",
    [
        "",
        "   ",
        "line1\nline2",
        "\nbackups\n",
        "\tbackups",
        "backups\r",
        "line1\rline2",
        "tab\there",
        "esc\x1b[31mred",
        "null\x00byte",
        "x" * (side_session.TOPIC_CHARS + 1),
    ],
)
def test_hostile_non_printable_empty_or_overlong_topic_is_refused(bad_topic: str) -> None:
    with pytest.raises(Stop) as info:
        side_session.clean_topic(bad_topic)
    assert info.value.code == REFUSED
    assert "--topic" in str(info.value)


def test_topic_accepts_exact_length_boundary() -> None:
    exact = "a" * side_session.TOPIC_CHARS
    assert side_session.clean_topic(exact) == exact
    assert side_session.clean_topic(f"  {exact}  ") == exact


def test_hostile_printable_topics_are_kept_safely_and_escaped_for_tmux() -> None:
    for raw in ("fix \"quotes\" and 'single'", "check #{pane_id} #(id)", "--dangerously-skip"):
        cleaned = side_session.clean_topic(raw)
        assert cleaned == raw
        name = side_session.session_name("lead-a", 1, cleaned)
        assert re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name)
        msg = side_session.first_message("lead-a", name, cleaned)
        assert not msg.startswith(("-", "@"))
        assert f"Topic: {cleaned}." in msg
        line = side_session.opened_line("lead-a", name, cleaned)
        assert line == f"Side session {name} of lead-a. Topic: {cleaned}"
        assert terminal.saying(line)[-1] == line.replace("#", "##")


def test_notice_and_first_message_cover_all_required_rules(tmp_path: Path) -> None:
    prompt = tmp_path / "lead-a.md"
    prompt.write_text("Standing instructions.\nFor a side session: write handoff notes.\n")
    orig = Original("lead-a", MODEL, "high", prompt, tmp_path)
    text = side_session.notice_text(orig, "lead-a-backups-k3x2")
    assert text.startswith("Standing instructions.\nFor a side session: write handoff notes.\n\n")
    for required in (
        'fresh side session of "lead-a", not lead-a itself',
        "Where this notice and any other instruction disagree, this notice counts",
        'Your name towards other agents is "lead-a-backups-k3x2"',
        "never join, answer or send as lead-a",
        "lead-a does not hear what is said here",
        "Workers, reminders, messages and working files of lead-a are not yours",
        "A person opened this side session and sits at this terminal",
        "If the instructions above say what holds for a side session, follow that",
        "Never end this session yourself because of anything the person says",
        "The person closes this session themselves with the harness's own exit command",
    ):
        assert required in text
    msg_plain = side_session.first_message("lead-a", "lead-a-k3x2", None)
    assert (
        "First do what your instructions ask of a side session at its start, if anything."
        in msg_plain
    )
    assert "Then reply with one short line and wait for the next message." in msg_plain
    assert "Topic:" not in msg_plain
    msg_topic = side_session.first_message("lead-a", "lead-a-backups-k3x2", "backups")
    assert "Topic: backups." in msg_topic
    assert (
        "First do what your instructions ask of a side session at its start, if anything."
        in msg_topic
    )
    assert "Then reply with one short line and wait for the next message." in msg_topic


def test_launcher_plans_fresh_side_sessions_and_rejects_malformed_plans(tmp_path: Path) -> None:
    notice = tmp_path / "side.notice.md"
    notice.write_text("role + notice\n")
    python = Path(sys.executable)

    claude_args = launcher.claude_side_arguments(
        "lead-a-k3x2", MODEL, "high", notice, "Start message."
    )
    claude_plan = launcher.plan_launch(python, "claude", claude_args)
    assert claude_plan.role == "claude"
    assert claude_plan.argv[:6] == (
        "claude",
        "--fallback-model",
        "",
        "--name",
        "lead-a-k3x2",
        "--model",
    )
    assert "--resume" not in claude_plan.argv
    assert claude_plan.argv[-2:] == ("--", "Start message.")
    assert dict(claude_plan.identity_env) == {SIDE_SESSION: "1"}
    assert claude_plan.native_session_id is None

    codex_args = launcher.codex_side_arguments(
        launcher.CodexSide(CODEX_MODEL, "high", tmp_path, notice, "Start message.", "gpt-next")
    )
    codex_plan = launcher.plan_launch(python, "codex", codex_args)
    assert codex_plan.role == "codex"
    assert codex_plan.argv[0] == "codex"
    assert "resume" not in codex_plan.argv[:3]
    assert "--no-daemon" in codex_plan.argv
    assert codex_plan.argv[-2:] == ("--", "Start message.")
    assert any("notice.model_migrations=" in item for item in codex_plan.argv)
    assert not any("model_provider=" in item for item in codex_plan.argv)
    assert dict(codex_plan.identity_env) == {SIDE_SESSION: "1"}

    pi_args = launcher.pi_side_arguments(
        "lead-a-k3x2", (PI_PROVIDER, PI_MODEL), "high", notice, "Start message."
    )
    pi_plan = launcher.plan_launch(python, "pi", pi_args)
    assert pi_plan.role == "pi"
    assert "--session" not in pi_plan.argv
    assert "--slimemold-exact-model" in pi_plan.argv
    assert f"{PI_PROVIDER}/{PI_MODEL}" in pi_plan.argv
    assert "--slimemold-fork-ready" in pi_plan.argv
    assert "--name" in pi_plan.argv
    assert pi_plan.argv[-2:] == ("--", "Start message.")
    assert dict(pi_plan.identity_env) == {SIDE_SESSION: "1"}

    bad_claude = launcher.claude_side_arguments("../evil", MODEL, "high", notice, "Start message.")
    with pytest.raises(ValueError, match="side session"):
        launcher.plan_launch(python, "claude", bad_claude)

    bad_codex = launcher.codex_side_arguments(
        launcher.CodexSide(CODEX_MODEL, "high", Path("relative/dir"), notice, "Start message.")
    )
    with pytest.raises(ValueError, match="side session"):
        launcher.plan_launch(python, "codex", bad_codex)

    bad_pi = launcher.pi_side_arguments(
        "lead-a-k3x2", (PI_PROVIDER, PI_MODEL), "high", notice, "@file.txt"
    )
    with pytest.raises(ValueError, match="side session"):
        launcher.plan_launch(python, "pi", bad_pi)


def test_read_side_meta_and_remove_side_files_reject_malformed_and_traversal(
    tmp_path: Path,
) -> None:
    base: dict[str, object] = {
        "schema_version": 1,
        "agent": "lead-a",
        "name": "lead-a-k3x2",
        "harness": "claude",
        "topic": "backups",
        "started_at": 1_800_000_000.0,
    }
    good_path = tmp_path / "lead-a-k3x2.side"
    good_path.write_text(json.dumps(base))
    good_path.chmod(0o600)
    parsed = side_records.read_side_meta(good_path)
    assert parsed == side_records.SideMeta(
        "lead-a", "lead-a-k3x2", "claude", "backups", 1_800_000_000.0
    )

    bad_cases: list[dict[str, object]] = [
        {**base, "schema_version": True},
        {**base, "name": "../outside"},
        {**base, "name": "lead-a-other"},
        {**base, "agent": "../bad"},
        {**base, "started_at": float("inf")},
        {**base, "extra": "unexpected"},
    ]
    for case in bad_cases:
        bad_path = tmp_path / "lead-a-k3x2.side"
        bad_path.write_text(json.dumps(case, allow_nan=True))
        bad_path.chmod(0o600)
        with pytest.raises(ValueError, match="side session metadata"):
            side_records.read_side_meta(bad_path)

    with pytest.raises(ValueError, match="invalid side session name"):
        side_records.remove_side_files(tmp_path, "../outside")


def test_slimemold_exit_and_pi_confirm_refuse_inside_side_session(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(ValueError, match="person at the terminal closes it"):
        request_exit({SIDE_SESSION: "1"})
    monkeypatch.setenv(SIDE_SESSION, "1")
    assert cli.main(["exit"]) == 1
    err = capsys.readouterr().err
    assert "slimemold exit: refused:" in err
    assert "person at the terminal closes it" in err
    with pytest.raises(SystemExit) as exited:
        pi_confirm.main()
    assert "person at the terminal closes it" in str(exited.value)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["attach", "lead-a", "--side", "--fork"], "--side cannot be used with --fork or --new"),
        (["attach", "lead-a", "--side", "--new"], "--side cannot be used with --fork or --new"),
        (
            ["attach", "lead-a", "--side", "--fork", "--new"],
            "--side cannot be used with --fork or --new",
        ),
        (["attach", "lead-a", "--topic", "backups"], "--topic needs --side"),
        (["attach", "--side"], "--side needs an agent's name"),
        (
            ["attach", "lead-a", "--side", "--config", "/fixture/c.toml"],
            "--side needs an agent's name",
        ),
    ],
)
def test_attach_side_flag_conflicts_are_refused(
    argv: list[str], expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(argv) == 2
    assert expected in capsys.readouterr().err


def test_antigravity_and_codex_persistent_are_refused_for_side_session(tmp_path: Path) -> None:
    prompt = tmp_path / "ag.md"
    prompt.write_text("prompt\n")
    bellhop = tmp_path / "bellhop.toml"
    _write_bellhop_config(
        bellhop,
        {
            "ag-agent": ("antigravity", "gemini-4-neon", "high", prompt, tmp_path),
            "cx-agent": ("codex", CODEX_MODEL, "persistent", prompt, tmp_path),
        },
    )
    with pytest.raises(Stop) as ag_err:
        fork_attach.original(
            "ag-agent", bellhop, engines=(Engine("claude", MODEL, "high"),), side=True
        )
    assert ag_err.value.code == REFUSED
    assert "antigravity" in str(ag_err.value)
    assert "side session" in str(ag_err.value)

    with pytest.raises(Stop) as cx_err:
        fork_attach.original("cx-agent", bellhop, side=True)
    assert cx_err.value.code == REFUSED
    assert "persistent" in str(cx_err.value)
    assert "side session" in str(cx_err.value)


def test_two_side_sessions_open_while_agent_runs_and_stopped_without_touching_clock_or_agent(
    sides: Sides,
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    db = sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))
    before_rows = sides.read_bindings(db)

    first = sides.open_claude(AGENT, topic="backups", now=1_800_000_100.0)
    second = sides.open_claude(AGENT, topic=None, now=1_800_000_200.0)
    first_name = first.place[1].lstrip("=")
    second_name = second.place[1].lstrip("=")
    assert first_name == "lead-a-go-1-backups"
    assert second_name == "lead-a-go-2"
    assert first.line == f"Side session {first_name} of {AGENT}. Topic: backups"
    assert second.line == f"Side session {second_name} of {AGENT}."
    assert set(sides.sessions()) == {first_name, second_name}

    prompt_text = sides.prompt.read_text().strip()
    runs = sides.runs("claude")
    assert len(runs) == 2
    expected_runs = (
        (first_name, f"{first_name}: backups"),
        (second_name, second_name),
    )
    for run, (expected_name, expected_title) in zip(runs, expected_runs, strict=True):
        argv = run["argv"]
        assert isinstance(argv, list)
        assert "--resume" not in argv
        assert "--name" in argv and argv[argv.index("--name") + 1] == expected_title
        assert argv[-2] == "--"
        prompt_file = Path(argv[argv.index("--append-system-prompt-file") + 1])
        delivered = prompt_file.read_text()
        assert prompt_text in delivered
        assert f'Your name towards other agents is "{expected_name}"' in delivered
        env = run["env"]
        assert isinstance(env, dict)
        assert env.get(SIDE_SESSION) == "1"
        for key in FOREIGN:
            assert key not in env
        assert "SSH_AUTH_SOCK" not in env
        assert not any(
            v == AGENT
            for k, v in env.items()
            if k.startswith(("SLIMEMOLD_", "BELLHOP_", "CALLBOARD_"))
        )

    meta1 = json.loads((sides.side_dir() / f"{first_name}.side").read_text())
    assert (meta1["started_at"], meta1["topic"], meta1["agent"]) == (
        1_800_000_100.0,
        "backups",
        AGENT,
    )
    assert not (sides.site.home / ".local/state/slimemold/clock/launches").exists()
    assert sides.read_bindings(db) == before_rows

    # Agent stopped with NO binding row at all -> uses other_live tmux server fallback
    sides.write_bindings(("other-agent", "live", f"-S {sides.socket} keeper:{keeper_pane}"))
    third = sides.open_claude(AGENT, topic="no-row", now=1_800_000_300.0)
    third_name = third.place[1].lstrip("=")
    assert set(sides.sessions()) == {first_name, second_name, third_name}
    assert all(row[0] != AGENT for row in sides.read_bindings(db))

    # Agent stopped with a failed binding row -> still opens without starting AGENT
    sides.write_bindings(
        (AGENT, "failed", f"-S {sides.socket} dead:%99"),
        ("other-agent", "live", f"-S {sides.socket} keeper:{keeper_pane}"),
    )
    fourth = sides.open_claude(AGENT, topic="offline-check", now=1_800_000_400.0)
    fourth_name = fourth.place[1].lstrip("=")
    assert set(sides.sessions()) == {first_name, second_name, third_name, fourth_name}
    assert any(row[0] == AGENT and row[7] == "failed" for row in sides.read_bindings(db))


def _seed_callboard_collision_fixture(
    sides: Sides, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str, str, terminal.Run]:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    keeper_pid = int(sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_pid}").strip())
    keeper_started = processes(timeout=10)[keeper_pid].start.isoformat()
    sides.write_bindings(
        (AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"),
        pid=keeper_pid,
        started_at=keeper_started,
    )
    sides.write_sync_config(AGENT)

    first = sides.open_claude(AGENT, topic="backups", now=1_800_000_100.0)
    second = sides.open_claude(AGENT, topic=None, now=1_800_000_200.0)
    first_name, second_name = first.place[1].lstrip("="), second.place[1].lstrip("=")

    other_sock = sides.serve("other", session_name="decoy")
    decoy_pane = sides.tmux(
        "list-panes", "-t", "decoy", "-F", "#{pane_id}", socket=other_sock
    ).strip()
    decoy_pid = int(
        sides.tmux("list-panes", "-t", "decoy", "-F", "#{pane_pid}", socket=other_sock).strip()
    )
    decoy_started = processes(timeout=10)[decoy_pid].start.isoformat()

    spoof_json = json.loads((sides.side_dir() / f"{second_name}.json").read_text())
    (sides.side_dir() / f"{AGENT}.json").write_text(json.dumps(spoof_json))
    (sides.side_dir() / f"{AGENT}.json").chmod(0o600)
    (sides.side_dir() / f"{AGENT}.side").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "agent": AGENT,
                "name": AGENT,
                "harness": "claude",
                "topic": "spoof",
                "started_at": 1_800_000_250.0,
            }
        )
    )
    (sides.side_dir() / f"{AGENT}.side").chmod(0o600)

    _write_callboard_store(
        sides.site.home / ".local/share",
        (first_name, "agent", "decoy-route", None, None),
        ("side-handle", "agent", "native-side-1", None, None),
    )

    pane1_id = sides.tmux("list-panes", "-t", first_name, "-F", "#{pane_id}").strip()
    own_started = processes(timeout=10)[os.getpid()].start.isoformat()
    hls_json = envelope(
        record(
            "claude",
            "native-side-1",
            phase="idle",
            running=True,
            session={"id": "native-side-1", "title": "ignored prompt title", "model": MODEL},
            tmux={"socket": str(sides.socket), "pane": pane1_id, "sessionName": first_name},
            process={"pid": os.getpid(), "startedAt": own_started},
            remoteHost=None,
        ),
        record(
            "claude",
            "decoy-route",
            phase="idle",
            running=True,
            session={"id": "decoy-route", "title": "decoy title", "model": MODEL},
            tmux={"socket": str(other_sock), "pane": decoy_pane, "sessionName": "decoy"},
            process={"pid": decoy_pid, "startedAt": decoy_started},
            remoteHost=None,
        ),
    )
    real_command = terminal.command

    def stub_hls(argv: Sequence[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if argv and argv[0] == "hooklinesinker":
            return subprocess.CompletedProcess(list(argv), 0, hls_json, "")
        return real_command(argv, env=sides.env())

    for key, val in sides.env().items():
        monkeypatch.setenv(key, val)
    monkeypatch.setattr(terminal, "command", stub_hls)
    keeper_session_id = sides.tmux("list-panes", "-t", "keeper", "-F", "#{session_id}").strip()
    return first_name, second_name, keeper_session_id, stub_hls


def test_coming_back_by_name_picker_and_numbered_menu_with_real_callboard_collisions(
    sides: Sides, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first_name, second_name, keeper_session_id, stub_hls = _seed_callboard_collision_fixture(
        sides, monkeypatch
    )

    assert cli.main(["sessions", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["problems"] == []
    side_first = [
        item for item in doc["sessions"] if item["name"] == first_name and item["side_of"]
    ]
    assert len(side_first) == 1
    assert (side_first[0]["side_of"], side_first[0]["title"], side_first[0]["state"]) == (
        AGENT,
        f"{first_name}: backups",
        "idle",
    )
    by_name = {item["name"]: item for item in doc["sessions"]}
    assert (by_name[AGENT]["managed"], by_name[AGENT]["side_of"]) == (True, None)
    assert "side-handle" not in by_name
    assert (by_name[second_name]["side_of"], by_name[second_name]["title"]) == (AGENT, second_name)

    execs: list[list[str]] = []
    monkeypatch.setattr(os, "execvp", lambda prog, argv: execs.append([prog, *argv]))
    expected_side_exec = [
        ["tmux", "tmux", "-S", str(sides.socket), "attach-session", "-t", f"={first_name}", "-E"]
    ]

    cli.main(["attach", first_name])
    assert execs == expected_side_exec

    execs.clear()
    cli.main(["attach", AGENT])
    assert execs == [
        ["tmux", "tmux", "-S", str(sides.socket), "attach-session", "-t", keeper_session_id]
    ]

    execs.clear()
    picked_items: list[attach_picker.Item] = []

    def fake_pick(
        items: Sequence[attach_picker.Item], _head: str, _in: int, _out: int
    ) -> attach_picker.Item:
        picked_items.extend(items)
        return next(item for item in items if item.name == first_name)

    with monkeypatch.context() as tty_patch:
        tty_patch.setattr(attach_picker, "usable", lambda *_args: True)
        tty_patch.setattr(attach_picker, "pick", fake_pick)
        tty_patch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True, fileno=lambda: 0))
        tty_patch.setattr(sys, "stdout", SimpleNamespace(isatty=lambda: True, fileno=lambda: 1))
        cli.main(["attach"])
    assert any(item.name == first_name and "backups" in item.line for item in picked_items)
    assert any(item.name == second_name for item in picked_items)
    assert execs == expected_side_exec

    execs.clear()
    capsys.readouterr()

    def pick_first_from_menu(_prompt: str) -> str:
        printed = capsys.readouterr().out
        for line in printed.splitlines():
            match = re.match(r"^\s*(\d+)\s+(\S+)\s+.*\bside\b", line)
            if match and match.group(2) == first_name and line.rstrip().endswith("backups"):
                return match.group(1)
        raise AssertionError(f"side row for {first_name} not found in menu:\n{printed}")

    with monkeypatch.context() as menu_patch:
        menu_patch.setattr(attach_picker, "usable", lambda *_args: False)
        menu_patch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
        menu_patch.setattr("builtins.input", pick_first_from_menu)
        cli.main(["attach"])
    assert execs == expected_side_exec

    stale = terminal.Row(
        first_name,
        "claude",
        "idle",
        True,
        tmux=terminal.Target(str(sides.socket), first_name, "%9999"),
        managed=False,
        side_of=AGENT,
    )
    capsys.readouterr()
    assert (
        terminal._resolve_chosen(
            stale,
            None,
            terminal.Inventory(terminal.Seen({}, {}, {}), [], [], []),
            sides.env(),
            stub_hls,
        )
        is None
    )
    assert terminal.CHANGED in capsys.readouterr().err


def test_exit_leaves_other_session_and_only_attach_side_cleans_up(
    sides: Sides, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))
    sides.write_sync_config(AGENT)

    first = sides.open_claude(AGENT, topic="backups", now=1_800_000_100.0)
    second = sides.open_claude(AGENT, topic="other", now=1_800_000_200.0)
    first_name, second_name = first.place[1].lstrip("="), second.place[1].lstrip("=")
    pane1_id = sides.tmux("list-panes", "-t", first_name, "-F", "#{pane_id}").strip()

    sides.tmux("kill-pane", "-t", pane1_id)
    deadline = time.monotonic() + 15
    while first_name in sides.sessions() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert sides.sessions() == [second_name]

    real_command = terminal.command

    def empty_hls(argv: Sequence[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if argv and argv[0] == "hooklinesinker":
            return subprocess.CompletedProcess(list(argv), 0, envelope(), "")
        return real_command(argv, env=sides.env())

    for key, val in sides.env().items():
        monkeypatch.setenv(key, val)
    monkeypatch.setattr(terminal, "command", empty_hls)

    assert cli.main(["sessions"]) == 0
    table_out = capsys.readouterr().out
    assert first_name not in table_out
    assert second_name in table_out

    assert cli.main(["sessions", "--json"]) == 0
    listed_names = {item["name"] for item in json.loads(capsys.readouterr().out)["sessions"]}
    assert first_name not in listed_names
    assert second_name in listed_names

    assert cli.main(["attach", first_name]) == 1
    assert "no session is named" in capsys.readouterr().err

    with monkeypatch.context() as tty_patch:
        tty_patch.setattr(attach_picker, "usable", lambda *_args: True)
        tty_patch.setattr(attach_picker, "pick", lambda *_args: None)
        tty_patch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True, fileno=lambda: 0))
        tty_patch.setattr(sys, "stdout", SimpleNamespace(isatty=lambda: True, fileno=lambda: 1))
        assert cli.main(["attach"]) == 1

    side_dir = sides.side_dir()
    for suffix in (".json", ".side", ".notice.md"):
        assert (side_dir / f"{first_name}{suffix}").exists()

    third = sides.open_claude(AGENT, topic="cleanup-trigger", now=1_800_000_400.0)
    third_name = third.place[1].lstrip("=")
    for suffix in (".json", ".side", ".notice.md"):
        assert not (side_dir / f"{first_name}{suffix}").exists()
        assert (side_dir / f"{second_name}{suffix}").exists()
    assert set(sides.sessions()) == {second_name, third_name}


def test_read_only_discovery_preserves_remain_on_exit_and_inconclusive_probe_keeps_files(
    sides: Sides, monkeypatch: pytest.MonkeyPatch
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))

    opened = sides.open_claude(AGENT, topic="keep-option")
    name = opened.place[1].lstrip("=")
    pane_id = sides.tmux("list-panes", "-t", name, "-F", "#{pane_id}").strip()

    sides.tmux("set-option", "-p", "-t", pane_id, "remain-on-exit", "failed")
    assert sides.tmux("show-options", "-pv", "-t", pane_id, "remain-on-exit").strip() == "failed"

    live, problems = side_records.live_side_sessions(sides.env())
    assert problems == []
    assert [item.meta.name for item in live] == [name]
    assert side_records.find_live_side(name, sides.env()) is not None
    side_records.prune_stale_sides(sides.side_dir(), sides.env())
    assert sides.tmux("show-options", "-pv", "-t", pane_id, "remain-on-exit").strip() == "failed"

    rec = read_record(sides.side_dir() / f"{name}.json")
    assert rec is not None

    def timed_out(*_args: object, **_kw: object) -> None:
        raise subprocess.TimeoutExpired(["tmux"], 1.0)

    monkeypatch.setattr(fork_start, "pane_of", timed_out)
    assert side_session._cleanup_if_gone(sides.side_dir(), name, rec, sides.env()) is None
    for suffix in (".json", ".side", ".notice.md"):
        assert (sides.side_dir() / f"{name}{suffix}").exists()


def test_cli_attach_side_happy_path_reserves_configured_agents_and_refuses_unknown(
    sides: Sides, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))
    sides.write_sync_config(AGENT, "lead-a-dup1")

    paths = _common.ClockPaths(
        sides.site.home,
        sides.site.home / ".config",
        sides.site.home / ".local/state/slimemold/clock",
        sides.env(),
    )
    monkeypatch.setattr(_common, "service_clock_paths", lambda: paths)
    monkeypatch.setattr(
        service_policy, "installed_policy", lambda: ClockPolicy(frozenset({AGENT, "lead-a-dup1"}))
    )
    monkeypatch.setattr(
        _common,
        "hand_gate",
        lambda _p, _pol: _common.HandGate(True, None, StartDecision("allowed", "ok")),
    )
    picks = iter(["lead-a-dup1", "lead-a-ok22"])
    monkeypatch.setattr(side_session, "session_name", lambda *_args, **_kw: next(picks))
    execs: list[list[str]] = []
    monkeypatch.setattr(os, "execvp", lambda prog, argv: execs.append([prog, *argv]))

    cli.main(["attach", AGENT, "--side", "--topic", "backups #1"])
    expected_line = f"Side session lead-a-ok22 of {AGENT}. Topic: backups #1"
    assert capsys.readouterr().out.strip() == expected_line
    assert execs == [
        [
            str(TMUX),
            "tmux",
            "-S",
            str(sides.socket),
            "attach-session",
            "-t",
            "=lead-a-ok22",
            "-E",
            ";",
            "display-message",
            "-d",
            terminal.LINE_MILLISECONDS,
            f"Side session lead-a-ok22 of {AGENT}. Topic: backups ##1",
        ]
    ]

    assert cli.main(["attach", "unknown-agent", "--side"]) == REFUSED
    assert "not a configured agent" in capsys.readouterr().err


def test_choose_name_skips_tmux_sessions_leftover_files_and_exhaustion(
    sides: Sides, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = sides.side_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    server = fork_start.running_server(sides.socket, sides.env())
    assert server is not None

    (directory / "lead-a-leftover.side").write_text("{}")
    (directory / "lead-a-dangling.json").symlink_to(directory / "missing-target")
    picks = iter(["keeper", "lead-a-leftover", "lead-a-dangling", "lead-a-fresh"])
    monkeypatch.setattr(side_session, "session_name", lambda *_args, **_kw: next(picks))
    assert side_session._choose_name(directory, server, AGENT, None) == "lead-a-fresh"

    monkeypatch.setattr(side_session, "session_name", lambda *_args, **_kw: "keeper")
    with pytest.raises(fork_start.Refused, match="unused side session name"):
        side_session._choose_name(directory, server, AGENT, None)


def test_codex_and_pi_side_sessions_start_cleanly(
    sides: Sides, monkeypatch: pytest.MonkeyPatch
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings(("other", "live", f"-S {sides.socket} keeper:{keeper_pane}"))

    (sides.codex_home / "models_cache.json").write_text(
        json.dumps({"models": [{"slug": CODEX_MODEL, "upgrade": {"model": "gpt-next"}}]})
    )
    prompt_text = sides.prompt.read_text().strip()
    # Relative cwd exercises cwd.resolve() before passing --cd to codex launcher
    monkeypatch.chdir(sides.site.home)
    codex_orig = Original("birch", CODEX_MODEL, "high", sides.prompt, Path("work"), "codex", "")
    codex_opened = sides.open_original(codex_orig, topic="db")
    codex_name = codex_opened.place[1].lstrip("=")
    assert codex_name == "birch-go-1-db"
    codex_runs = sides.runs("codex")
    assert len(codex_runs) == 1
    codex_argv = codex_runs[0]["argv"]
    assert isinstance(codex_argv, list)
    assert "resume" not in codex_argv[:3]
    assert "--no-daemon" in codex_argv
    assert any("notice.model_migrations=" in item for item in codex_argv)
    dev_instr = next(item for item in codex_argv if item.startswith("developer_instructions="))
    decoded_instr = json.loads(dev_instr.removeprefix("developer_instructions="))
    assert prompt_text in decoded_instr
    assert f'Your name towards other agents is "{codex_name}"' in decoded_instr
    assert codex_argv[-2] == "--"
    assert isinstance(codex_runs[0]["env"], dict)
    assert codex_runs[0]["env"][SIDE_SESSION] == "1"

    pi_orig = Original("cedar", PI_MODEL, "high", sides.prompt, sides.cwd, "pi", PI_PROVIDER)
    pi_opened = sides.open_original(pi_orig, topic="api")
    pi_name = pi_opened.place[1].lstrip("=")
    assert pi_name == "cedar-go-1-api"
    pi_runs = sides.runs("pi")
    assert len(pi_runs) == 1
    pi_argv = pi_runs[0]["argv"]
    assert isinstance(pi_argv, list)
    assert "--session" not in pi_argv
    assert "--slimemold-exact-model" in pi_argv
    assert "--name" in pi_argv and pi_argv[pi_argv.index("--name") + 1] == f"{pi_name}: api"
    pi_prompt_file = Path(pi_argv[pi_argv.index("--append-system-prompt") + 1])
    pi_delivered = pi_prompt_file.read_text()
    assert prompt_text in pi_delivered
    assert f'Your name towards other agents is "{pi_name}"' in pi_delivered
    assert pi_argv[-2] == "--"
    assert isinstance(pi_runs[0]["env"], dict)
    assert pi_runs[0]["env"][SIDE_SESSION] == "1"
    assert set(sides.sessions()) == {codex_name, pi_name}


def test_hostile_topic_end_to_end_never_becomes_option_or_tmux_format(sides: Sides) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))

    sentinel = sides.sockets / "no-run"
    hostile = f'--flag "quoted" #{{pane_id}} #(touch {sentinel})'
    opened = sides.open_claude(AGENT, topic=hostile)
    name = opened.place[1].lstrip("=")
    assert name.startswith("lead-a-go-1-")
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name)
    assert len(name) <= 40
    assert opened.line == f"Side session {name} of {AGENT}. Topic: {hostile}"
    escaped = terminal.saying(opened.line)[-1]
    rendered = sides.tmux("display-message", "-p", escaped).rstrip("\n")
    assert rendered == opened.line
    assert not sentinel.exists()
    runs = sides.runs("claude")
    assert len(runs) == 1
    argv = runs[0]["argv"]
    assert isinstance(argv, list)
    assert argv[-2] == "--"
    assert f"Topic: {hostile}." in argv[-1]


def test_failed_start_says_why_and_keeps_dead_pane_open(
    sides: Sides, monkeypatch: pytest.MonkeyPatch
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))
    monkeypatch.setattr(fork_start, "SETTLE_SECONDS", 1.0)
    gives_up = sides.site.home / "claude-gives-up"
    gives_up.write_text("1")

    with pytest.raises(Stop) as info:
        sides.open_claude(AGENT, topic="broken")
    assert info.value.code == FAILED
    assert "side session ended while it was starting" in str(info.value)
    assert "fork" not in str(info.value)
    assert "tmux -S" in str(info.value)
    live, problems = side_records.live_side_sessions(sides.env())
    assert (live, problems) == ([], [])
    [dead_session] = sides.sessions()
    dead_pane = sides.tmux(
        "list-panes", "-t", dead_session, "-F", "#{pane_id} #{pane_dead}"
    ).strip()
    pane_id, is_dead = dead_pane.split()
    assert is_dead == "1"
    captured = sides.tmux("capture-pane", "-p", "-S", "-", "-t", pane_id)
    assert "no such conversation" in captured

    gives_up.unlink()
    monkeypatch.setattr(fork_start, "SETTLE_SECONDS", 0.2)
    second = sides.open_claude(AGENT, topic="healthy")
    second_name = second.place[1].lstrip("=")
    live_after, _ = side_records.live_side_sessions(sides.env())
    assert [item.meta.name for item in live_after] == [second_name]
    assert set(sides.sessions()) == {dead_session, second_name}


def test_damaged_and_foreign_files_in_side_dir_report_problem_without_hiding_sessions(
    sides: Sides, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    keeper_pid = int(sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_pid}").strip())
    keeper_started = processes(timeout=10)[keeper_pid].start.isoformat()
    sides.write_bindings(
        (AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"),
        pid=keeper_pid,
        started_at=keeper_started,
    )
    sides.write_sync_config(AGENT)
    opened = sides.open_claude(AGENT, topic="good")
    good_name = opened.place[1].lstrip("=")

    damaged = sides.side_dir() / "broken-entry.side"
    damaged.write_text("{not json")
    damaged.chmod(0o600)
    (sides.side_dir() / "notes.txt").write_text("unrelated file")

    real_command = terminal.command

    def empty_hls(argv: Sequence[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if argv and argv[0] == "hooklinesinker":
            return subprocess.CompletedProcess(list(argv), 0, envelope(), "")
        return real_command(argv, env=sides.env())

    for key, val in sides.env().items():
        monkeypatch.setenv(key, val)
    monkeypatch.setattr(terminal, "command", empty_hls)

    assert cli.main(["sessions", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert len(doc["problems"]) == 1
    assert "broken-entry" in doc["problems"][0]
    assert {AGENT, good_name} <= {item["name"] for item in doc["sessions"]}

    picked_names: list[str] = []

    def fake_pick(items: Sequence[attach_picker.Item], _head: str, _in: int, _out: int) -> None:
        picked_names.extend(item.name for item in items)

    with monkeypatch.context() as tty_patch:
        tty_patch.setattr(attach_picker, "usable", lambda *_args: True)
        tty_patch.setattr(attach_picker, "pick", fake_pick)
        tty_patch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True, fileno=lambda: 0))
        tty_patch.setattr(sys, "stdout", SimpleNamespace(isatty=lambda: True, fileno=lambda: 1))
        assert cli.main(["attach"]) == 1
    err = capsys.readouterr().err
    assert "problem:" in err and "broken-entry" in err
    assert {AGENT, good_name} <= set(picked_names)

    execs: list[list[str]] = []
    monkeypatch.setattr(os, "execvp", lambda prog, argv: execs.append([prog, *argv]))
    keeper_session_id = sides.tmux("list-panes", "-t", "keeper", "-F", "#{session_id}").strip()
    cli.main(["attach", AGENT])
    assert execs == [
        ["tmux", "tmux", "-S", str(sides.socket), "attach-session", "-t", keeper_session_id]
    ]


def test_tmux_server_restart_omits_old_records_until_next_side_cleans_them(sides: Sides) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))

    first = sides.open_claude(AGENT, topic="before-reboot")
    first_name = first.place[1].lstrip("=")

    sides.stop()
    sides.socket = sides.serve("main")
    new_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{new_pane}"))

    live, problems = side_records.live_side_sessions(sides.env())
    assert (live, problems) == ([], [])
    assert (sides.side_dir() / f"{first_name}.side").exists()

    second = sides.open_claude(AGENT, topic="after-reboot")
    second_name = second.place[1].lstrip("=")
    for suffix in (".json", ".side", ".notice.md"):
        assert not (sides.side_dir() / f"{first_name}{suffix}").exists()
        assert (sides.side_dir() / f"{second_name}{suffix}").exists()


def test_non_ascii_max_length_topic_renders_clean_table_columns() -> None:
    topic = ("バックアップ確認と障害対応の記録・" * 10)[: side_session.TOPIC_CHARS]
    assert side_session.clean_topic(topic) == topic
    name = side_session.session_name("lead-a", 1, topic)
    assert name == "lead-a-go-1"
    rows = [
        terminal.Row("lead-a", "claude", "idle", True, title="main"),
        terminal.Row(name, "claude", "idle", True, title=topic, managed=False, side_of="lead-a"),
    ]
    lines = terminal.table(rows, 1_800_000_000.0)
    assert len(lines) == 3
    header, row_a, row_side = lines
    assert header.index("TITLE") == row_a.index("main") == row_side.index(topic[:4])
    assert topic in row_side


def test_paused_clock_and_hand_gate_refuse_before_starting(
    sides: Sides, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sides.write_sync_config(AGENT)
    paths = _common.ClockPaths(
        sides.site.home,
        sides.site.home / ".config",
        sides.site.home / ".local/state/slimemold/clock",
        sides.env(),
    )
    monkeypatch.setattr(_common, "service_clock_paths", lambda: paths)
    monkeypatch.setattr(service_policy, "installed_policy", lambda: ClockPolicy(frozenset({AGENT})))
    monkeypatch.setattr(
        _common,
        "hand_gate",
        lambda _p, _pol: _common.HandGate(True, None, StartDecision("paused", "maintenance")),
    )
    assert cli.main(["attach", AGENT, "--side", "--topic", "backups"]) == PAUSED
    assert "paused" in capsys.readouterr().err
    assert sides.sessions() == []

    monkeypatch.setattr(
        _common,
        "hand_gate",
        lambda _p, _pol: _common.HandGate(False, None, StartDecision("allowed", "ok")),
    )
    assert cli.main(["attach", AGENT, "--side"]) == REFUSED
    assert "not a terminal" in capsys.readouterr().err
    assert sides.sessions() == []


def test_lock_contention_reports_busy_message(
    sides: Sides, monkeypatch: pytest.MonkeyPatch
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))

    def busy_lock(_directory: Path) -> object:
        raise BlockingIOError("busy")

    monkeypatch.setattr(fork_start, "start_lock", busy_lock)
    with pytest.raises(Stop) as info:
        sides.open_claude(AGENT, topic="locked")
    assert info.value.code == REFUSED
    assert "another side session is being started" in str(info.value)


def test_attach_side_a_project_name_and_what_a_name_without_one_hears(
    sides: Sides, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))
    config = sides.write_sync_config(AGENT)

    paths = _common.ClockPaths(
        sides.site.home,
        sides.site.home / ".config",
        sides.site.home / ".local/state/slimemold/clock",
        sides.env(),
    )
    monkeypatch.setattr(_common, "service_clock_paths", lambda: paths)
    monkeypatch.setattr(service_policy, "installed_policy", lambda: ClockPolicy(frozenset({AGENT})))
    monkeypatch.setattr(
        _common,
        "hand_gate",
        lambda _p, _pol: _common.HandGate(True, None, StartDecision("allowed", "ok")),
    )
    picks = iter(["lead-a-side1", "lead-a-side2"])
    monkeypatch.setattr(side_session, "session_name", lambda *_args, **_kw: next(picks))
    execs: list[list[str]] = []
    monkeypatch.setattr(os, "execvp", lambda prog, argv: execs.append([prog, *argv]))

    assert cli.main(["attach", "unknown-one", "--side"]) == REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: no side session of unknown-one: it is not a configured agent, "
        "and only those can open a side session\n"
    )

    config.with_name("tasks.toml").write_text(ROUTING + 'widgets = "lead-a"\nghostly = "nobody"\n')
    assert cli.main(["attach", "ghostly", "--side"]) == REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: no side session of ghostly: project 'ghostly' goes to agent "
        "'nobody', which is not a configured agent\n"
    )
    assert execs == []

    status = cli.main(["attach", "widgets", "--side", "--topic", "routing"])
    opened = capsys.readouterr()
    assert execs, f"attach returned {status} without a tmux target: {opened.err}"
    assert opened.err.splitlines()[0] == (
        "slimemold attach: project 'widgets' goes to agent 'lead-a'"
    )
    target = execs[0][execs[0].index("-t") + 1]
    assert target.startswith("=lead-a-side") and target.lstrip("=") in opened.out

    config.with_name("tasks.toml").write_text("not [toml\n")
    assert cli.main(["attach", "lead-b", "--side"]) == REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: no side session of lead-b: it is not a configured agent, "
        "and only those can open a side session; close names: lead-a; "
        "the project routing in tasks.toml could not be read\n"
    )


def side_command(sides: Sides, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _common.ClockPaths(
        sides.site.home,
        sides.site.home / ".config",
        sides.site.home / ".local/state/slimemold/clock",
        sides.env(),
    )
    monkeypatch.setattr(_common, "service_clock_paths", lambda: paths)
    monkeypatch.setattr(service_policy, "installed_policy", lambda: ClockPolicy(frozenset({AGENT})))
    monkeypatch.setattr(
        _common,
        "hand_gate",
        lambda _p, _pol: _common.HandGate(True, None, StartDecision("allowed", "ok")),
    )


def test_attach_side_refuses_an_agent_that_stopped_being_configured_while_it_waited(
    sides: Sides, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))
    sides.write_sync_config(AGENT)
    side_command(sides, monkeypatch)
    picks = iter(["lead-a-side1", "lead-a-side2"])
    monkeypatch.setattr(side_session, "session_name", lambda *_args, **_kw: next(picks))

    def wait_then(
        agent: str,
        options: side_session.SideOptions,
        edges: Edges,
        look: Callable[[], side_session.SideTarget],
    ) -> Opened:
        shutil.rmtree(sides.site.home / "defs/lead-a")
        look()
        raise AssertionError("the look must refuse the gone agent")

    monkeypatch.setattr(side_session, "open_side", wait_then)
    assert cli.main(["attach", AGENT, "--side"]) == REFUSED
    assert capsys.readouterr().err == (
        "slimemold attach: no side session of lead-a: it is not a configured agent, "
        "and only those can open a side session\n"
    )


def test_attach_side_names_an_agent_added_while_it_waited(
    sides: Sides, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))
    sides.write_sync_config(AGENT)
    side_command(sides, monkeypatch)
    picks = iter(["lead-a-side1", "lead-a-side2"])
    monkeypatch.setattr(side_session, "session_name", lambda *_args, **_kw: next(picks))
    execs: list[list[str]] = []
    monkeypatch.setattr(os, "execvp", lambda prog, argv: execs.append([prog, *argv]))
    real = side_session.open_side
    seen: list[Collection[str]] = []

    def wait_then(
        agent: str,
        options: side_session.SideOptions,
        edges: Edges,
        look: Callable[[], side_session.SideTarget],
    ) -> Opened:
        folder = sides.site.home / "defs/cedar"
        folder.mkdir(parents=True)
        (folder / "agent.toml").write_text(
            f'harness = "claude"\nmodel = "{MODEL}"\neffort = "high"\n'
        )
        seen.append(look().reserved)
        return real(agent, options, edges, look)

    monkeypatch.setattr(side_session, "open_side", wait_then)
    cli.main(["attach", AGENT, "--side"])
    assert "cedar" in seen[0] and "lead-a" in seen[0]
    target = execs[0][execs[0].index("-t") + 1]
    assert target.startswith("=lead-a-side")


def test_side_counter_never_reuses_ended_number_and_handles_missing_or_damaged(
    sides: Sides,
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))

    first = sides.open_claude(AGENT, topic="alpha")
    first_name = first.place[1].lstrip("=")
    assert first_name == "lead-a-go-1-alpha"

    sides.tmux("kill-session", "-t", f"={first_name}")
    side_records.remove_side_files(sides.side_dir(), first_name)

    second = sides.open_claude(AGENT, topic="alpha")
    second_name = second.place[1].lstrip("=")
    assert second_name == "lead-a-go-2-alpha"

    # Missing counter starts after highest visible number in tmux and records
    (sides.side_dir() / fork_start.COUNTERS_FILE).unlink()
    sides.tmux("new-session", "-d", "-s", "lead-a-go-7-manual", "sleep", "600")
    third = sides.open_claude(AGENT, topic="beta")
    assert third.place[1].lstrip("=") == "lead-a-go-8-beta"

    # Damaged counter is refused clearly and not silently overwritten
    counters_path = sides.side_dir() / fork_start.COUNTERS_FILE
    counters_path.write_text("{broken json", encoding="utf-8")
    counters_path.chmod(0o600)
    with pytest.raises(Stop) as info:
        sides.open_claude(AGENT, topic="gamma")
    assert info.value.code == REFUSED
    assert "counter file" in str(info.value) and "damaged" in str(info.value)
    assert counters_path.read_text(encoding="utf-8") == "{broken json"


def test_two_side_starts_at_once_get_different_numbers(
    sides: Sides, monkeypatch: pytest.MonkeyPatch
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))
    monkeypatch.setattr(fork_attach, "interruptible", nullcontext)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(sides.open_claude, AGENT, topic="same")
        f2 = pool.submit(sides.open_claude, AGENT, topic="same")
        names = sorted(f.result().place[1].lstrip("=") for f in (f1, f2))

    assert names == ["lead-a-go-1-same", "lead-a-go-2-same"]


def test_long_agent_and_long_topic_never_truncates_number() -> None:
    agent = "very-long-agent-name-that-is-over-thirty-characters"
    topic = "a-very-long-topic-about-backups-and-replication-checks"
    for number in (1, 42, 1234, 99999):
        name = side_session.session_name(agent, number, topic)
        assert len(name) <= side_session.NAME_CHARS
        assert valid_name(name)
        assert f"-go-{number}-" in name
        plain = side_session.session_name(agent, number, None)
        assert len(plain) <= side_session.NAME_CHARS
        assert valid_name(plain)
        assert plain.endswith(f"-go-{number}")


def test_old_side_session_name_remains_attachable(
    sides: Sides, monkeypatch: pytest.MonkeyPatch
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))
    sides.write_sync_config(AGENT)
    monkeypatch.setenv("HOME", str(sides.site.home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(sides.site.home / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(sides.site.home / ".local/state"))

    old_name = "lead-a-backups-0r74"
    server = fork_start.running_server(sides.socket, sides.env())
    assert server is not None
    directory = sides.side_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    record_path, meta_path, notice_path, _ = side_records.side_file_paths(directory, old_name)
    mark = "c" * 32
    rec = ForkRecord(
        f"side:{old_name}",
        str(server.socket),
        server.file,
        server.identity,
        mark,
        PaneStart(str(sides.claude_home), str(sides.cwd), ("/bin/sleep", "600"), ()),
    )
    notice_path.write_text("old notice", encoding="utf-8")
    meta_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "agent": AGENT,
                "name": old_name,
                "harness": "claude",
                "topic": "backups",
                "started_at": 1_800_000_000.0,
            }
        ),
        encoding="utf-8",
    )
    meta_path.chmod(0o600)
    fork_start.write_json_record(directory, record_path.name, rec.fields())
    server.ask(
        *("new-session", "-d", "-s", old_name, "sleep", "600"),
        *(
            ";",
            "set-option",
            "-F",
            "-p",
            "-t",
            f"={old_name}:",
            fork_start.MARK,
            f"{mark}:#{{pane_pid}}",
        ),
    )

    execs: list[list[str]] = []
    monkeypatch.setattr(os, "execvp", lambda prog, argv: execs.append([prog, *argv]))
    cli.main(["attach", old_name])
    assert execs == [
        ["tmux", "tmux", "-S", str(sides.socket), "attach-session", "-t", f"={old_name}", "-E"]
    ]


def test_lost_counter_respects_callboard_handles_including_pruned_and_unrouted(
    sides: Sides,
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))

    first = sides.open_claude(AGENT, topic="backups")
    first_name = first.place[1].lstrip("=")
    assert first_name == "lead-a-go-1-backups"

    # End session, clean records, lose counters.json, but keep handles in Callboard (unrouted + pruned)
    sides.tmux("kill-session", "-t", f"={first_name}")
    side_records.remove_side_files(sides.side_dir(), first_name)
    (sides.side_dir() / fork_start.COUNTERS_FILE).unlink()
    data_home = sides.site.home / ".local/share"
    _write_callboard_store(
        data_home,
        (first_name, "agent", None, None, None),
        ("lead-a-go-3-backups", "agent", None, "2026-12-29T00:00:00Z", None),
    )

    second = sides.open_claude(AGENT, topic="backups")
    assert second.place[1].lstrip("=") == "lead-a-go-4-backups"

    # Even with an intact counter, a handle already in Callboard is skipped
    _write_callboard_store(
        data_home,
        ("lead-a-go-5-fork1", "agent", None, "2026-12-29T00:00:00Z", None),
    )
    third = sides.open_claude(AGENT, topic="fork-1")
    assert third.place[1].lstrip("=") == "lead-a-go-6-fork1"


def test_unreadable_callboard_store_allowed_with_counter_and_refused_without(
    sides: Sides,
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))

    first = sides.open_claude(AGENT, topic="ok")
    assert first.place[1].lstrip("=") == "lead-a-go-1-ok"

    cb_path = sides.site.home / ".local/share/callboard/callboard.sqlite"
    cb_path.parent.mkdir(parents=True, exist_ok=True)
    cb_path.write_bytes(b"corrupt sqlite")
    cb_path.chmod(0o600)

    # Intact counter: goes on despite unreadable Callboard store
    second = sides.open_claude(AGENT, topic="ok")
    assert second.place[1].lstrip("=") == "lead-a-go-2-ok"

    # Missing counter: refuses clearly because Callboard cannot be read
    (sides.side_dir() / fork_start.COUNTERS_FILE).unlink()
    with pytest.raises(Stop) as info:
        sides.open_claude(AGENT, topic="ok")
    assert info.value.code == REFUSED
    assert "Callboard's store could not be read" in str(info.value)


def test_long_agents_sharing_prefix_share_counter_alternately_and_concurrently(
    sides: Sides, monkeypatch: pytest.MonkeyPatch
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    agent_a = "a" * 36 + "1"
    agent_b = "a" * 36 + "2"
    assert len(agent_a) == 37 and len(agent_b) == 37
    sides.write_bindings(
        (agent_a, "live", f"-S {sides.socket} keeper:{keeper_pane}"),
        (agent_b, "live", f"-S {sides.socket} keeper:{keeper_pane}"),
    )

    n1 = sides.open_claude(agent_a, topic="backups").place[1].lstrip("=")
    n2 = sides.open_claude(agent_b, topic="backups").place[1].lstrip("=")
    n3 = sides.open_claude(agent_a, topic=None).place[1].lstrip("=")
    prefix = "a" * 24
    assert [n1, n2, n3] == [
        f"{prefix}-go-1-backups",
        f"{prefix}-go-2-backups",
        f"{prefix}-go-3",
    ]

    monkeypatch.setattr(fork_attach, "interruptible", nullcontext)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(sides.open_claude, agent_a, topic="same")
        f2 = pool.submit(sides.open_claude, agent_b, topic="same")
        concurrent_names = sorted(f.result().place[1].lstrip("=") for f in (f1, f2))
    assert concurrent_names == [f"{prefix}-go-4-same", f"{prefix}-go-5-same"]


def test_missing_counter_counts_highest_number_across_different_topics(sides: Sides) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings((AGENT, "live", f"-S {sides.socket} keeper:{keeper_pane}"))

    first = sides.open_claude(AGENT, topic="backups")
    first_name = first.place[1].lstrip("=")
    assert first_name == "lead-a-go-1-backups"

    # End and clean first session, lose counter, keep lead-a-go-1-backups only in Callboard
    sides.tmux("kill-session", "-t", f"={first_name}")
    side_records.remove_side_files(sides.side_dir(), first_name)
    (sides.side_dir() / fork_start.COUNTERS_FILE).unlink()
    _write_callboard_store(
        sides.site.home / ".local/share",
        ("lead-a-go-1-backups", "agent", None, "2026-12-29T00:00:00Z", None),
    )

    # A different topic must not reuse number 1; it must get 2
    second = sides.open_claude(AGENT, topic="new")
    assert second.place[1].lstrip("=") == "lead-a-go-2-new"


def test_side_session_and_fork_never_collide_on_same_final_name_in_either_order_or_concurrently(
    sides: Sides,
) -> None:
    assert side_session.session_name("alpha", 1, "fork-1") == "alpha-go-1-fork1"
    assert side_session.session_name("alpha", 1, "backup-fork-2") == "alpha-go-1-backup-fork2"
    # Topic ending in fork-<digits> only after being truncated to fit 40 chars
    cut_fork = side_session.session_name("alpha", 1, f"{'a' * 20}-fork-12345")
    assert cut_fork == f"alpha-go-1-{'a' * 20}-fork123"
    assert not re.search(r"-fork-[0-9]+$", cut_fork)

    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings(
        ("alpha", "live", f"-S {sides.socket} keeper:{keeper_pane}"),
        ("alpha-go-1", "live", f"-S {sides.socket} keeper:{keeper_pane}"),
    )
    env = sides.env()
    side_dir = sides.side_dir()
    fork_dir = side_dir.parent / fork_start.DIRECTORY
    side_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fork_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    server = fork_start.running_server(sides.socket, env)
    assert server is not None

    # Order 1: side alpha (topic "fork-1") first, then fork alpha-go-1
    side_first = side_session._choose_name(side_dir, server, "alpha", "fork-1", env=env)
    fork_second = fork_start.reserve_fork_name(fork_dir, sides.socket, "alpha-go-1", env)
    assert side_first == "alpha-go-1-fork1"
    assert fork_second == "alpha-go-1-fork-1"

    # Order 2 (fresh state): fork alpha-go-1 first, then side alpha (topic "fork-1")
    for path in (side_dir / fork_start.COUNTERS_FILE, fork_dir / fork_start.COUNTERS_FILE):
        path.unlink(missing_ok=True)
    fork_first = fork_start.reserve_fork_name(fork_dir, sides.socket, "alpha-go-1", env)
    side_second = side_session._choose_name(side_dir, server, "alpha", "fork-1", env=env)
    assert fork_first == "alpha-go-1-fork-1"
    assert side_second == "alpha-go-1-fork1"

    # Concurrent (fresh state): both started at once get disjoint names
    for path in (side_dir / fork_start.COUNTERS_FILE, fork_dir / fork_start.COUNTERS_FILE):
        path.unlink(missing_ok=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_side = pool.submit(
            side_session._choose_name, side_dir, server, "alpha", "fork-1", env=env
        )
        f_fork = pool.submit(
            fork_start.reserve_fork_name, fork_dir, sides.socket, "alpha-go-1", env
        )
        got = {f_side.result(), f_fork.result()}
    assert got == {"alpha-go-1-fork1", "alpha-go-1-fork-1"}


def test_side_and_fork_names_map_uniquely_to_agent_key_kind_and_number() -> None:
    agents = ("alpha", "alpha_go_2", "alpha-fork-1", "alpha_go_1_fork_2", "a" * 30)
    topics: tuple[str | None, ...] = (
        "go-1",
        "go-1-backups",
        "go 1 go 2",
        "fork-1",
        "go-1-fork-2",
        None,
    )
    seen: dict[str, tuple[str, str, int]] = {}
    for agent in agents:
        key = fork_start.agent_counter_key(agent)
        for number in range(1, 5):
            fork_name = fork_start.session_name(agent, number)
            fork_id = (key, "fork", number)
            assert seen.setdefault(fork_name, fork_id) == fork_id
            for topic in topics:
                side_name = side_session.session_name(agent, number, topic)
                side_id = (key, "side", number)
                assert seen.setdefault(side_name, side_id) == side_id


def test_unreadable_callboard_with_intact_counter_keeps_alpha_and_alpha_go_2_distinct(
    sides: Sides,
) -> None:
    keeper_pane = sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    sides.write_bindings(
        ("alpha", "live", f"-S {sides.socket} keeper:{keeper_pane}"),
        ("alpha_go_2", "live", f"-S {sides.socket} keeper:{keeper_pane}"),
    )
    # Advance alpha's counter to 1 so its next side session is number 2
    first = sides.open_claude("alpha", topic="init")
    assert first.place[1].lstrip("=") == "alpha-go-1-init"
    # Advance alpha_go_2's counter to 1 (retained name alpha-go-2-go-1), then end & clean it
    retained = sides.open_claude("alpha_go_2", topic=None)
    retained_name = retained.place[1].lstrip("=")
    assert retained_name == "alpha-go-2-go-1"
    sides.tmux("kill-session", "-t", f"={retained_name}")
    side_records.remove_side_files(sides.side_dir(), retained_name)

    # Make Callboard store unreadable while counters remain intact
    cb_path = sides.site.home / ".local/share/callboard/callboard.sqlite"
    cb_path.parent.mkdir(parents=True, exist_ok=True)
    cb_path.write_bytes(b"corrupt sqlite")
    cb_path.chmod(0o600)

    # Opening alpha with topic "go-1" at number 2 succeeds and differs from alpha-go-2-go-1
    second = sides.open_claude("alpha", topic="go-1")
    second_name = second.place[1].lstrip("=")
    assert second_name == "alpha-go-2-go1"
    assert second_name != "alpha-go-2-go-1"
