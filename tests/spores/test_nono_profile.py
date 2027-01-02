import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from slimemold.spores.nono_profile import (
    Folders,
    WorkerPaths,
    conflict,
    profile,
    refusal,
    worker_paths,
)

FOLDERS = Folders(
    granted=(Path("/account/state/slimemold"), Path("/account/cache")),
    tools=(Path("/account/.cargo/git"),),
    tmpdir=Path("/private/var/folders/x/T"),
    runtime=Path("/private/tmp/bellhop-7"),
    read_protected=(Path("/account/.npmrc"),),
)
WORKER = WorkerPaths(checkout=Path("/work/spore-1"), session=Path("/account/pi/sessions/one"))
LOCK, LOGIN = Path("/account/pi/auth.json.lock"), Path("/account/pi/auth.json")


def built(folders: Folders = FOLDERS, worker: WorkerPaths = WORKER) -> Any:
    return profile(folders, worker)


def rules(document: Any, start: str) -> list[str]:
    return [
        rule for rule in document["unsafe_macos_seatbelt_rules"] if rule.startswith(f"({start} ")
    ]


def named(document: Any, start: str) -> set[str]:
    return {
        path
        for rule in rules(document, start)
        for path in re.findall(r'\((?:literal|subpath) "([^"]+)"', rule)
    }


def matched(document: Any, start: str, path: str) -> bool:
    patterns = re.findall(r'#"([^"]+)"', " ".join(rules(document, start)))
    return any(re.search(pattern, path) for pattern in patterns)


def test_it_grants_the_state_the_configured_folders_and_the_session() -> None:
    document = built()
    assert document["filesystem"] == {
        "read": ["/"],
        "allow": [
            "/account/state/slimemold",
            "/account/cache",
            "/account/.cargo/git",
            "/account/pi/sessions/one",
        ],
        "bypass_protection": ["/account/.npmrc"],
        "read_file": ["/account/.npmrc"],
    }
    assert document["workdir"] == {"access": "readwrite"}


@pytest.mark.parametrize(
    ("runtime", "granted"),
    [
        ("/private/tmp/bellhop-7", False),
        ("/account/state/slimemold/run", False),
        ("/account/run", True),
    ],
)
def test_the_runtime_folder_is_granted_where_no_other_grant_covers_it(
    runtime: str, granted: bool
) -> None:
    folders = replace(FOLDERS, runtime=Path(runtime))
    assert (runtime in built(folders)["filesystem"]["allow"]) == granted


@pytest.mark.parametrize("rule", ["deny file-write-create", "deny file-write-unlink"])
def test_every_granted_folder_and_those_above_it_stay_in_place(rule: str) -> None:
    assert named(built(), rule) == {
        "/account",
        "/account/state",
        "/account/state/slimemold",
        "/account/cache",
        "/account/.cargo",
        "/account/.cargo/git",
        "/account/pi",
        "/account/pi/sessions",
        "/account/pi/sessions/one",
        "/private",
        "/private/tmp",
        "/private/tmp/bellhop-7",
        "/private/var",
        "/private/var/folders",
        "/private/var/folders/x",
        "/private/var/folders/x/T",
        "/work",
        "/work/spore-1",
    }


def test_the_sign_in_file_is_writable_but_cannot_become_a_link() -> None:
    document = built(worker=replace(WORKER, locks=(LOCK,), login=LOGIN))
    assert named(document, "allow file-write*") == {str(LOCK), str(LOGIN)}
    assert {str(LOCK), str(LOGIN)} <= named(document, "deny file-write-create")
    assert str(LOGIN) in named(document, "deny file-write-unlink")
    order = document["unsafe_macos_seatbelt_rules"]
    assert order.index(rules(document, "allow file-write*")[0]) < order.index(
        rules(document, "deny file-write-create")[0]
    )


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/private/tmp/tmux-7/default", True),
        ("/private/tmp/bellhop-8/claude-lead.tmux", True),
        ("/account/run (1)/pi-lead.tmux", True),
        ("/account/.colima/default/docker.sock", True),
        ("/account/.config/colima/_lima/colima/ssh.sock", True),
        ("/account/.docker/run/docker.sock", True),
        ("/private/var/run/docker.sock", True),
        ("/account/.orbstack/run/docker.sock", True),
        ("/account/.rd/docker.sock", True),
        ("/private/var/folders/x/T/podman/podman-machine-default-api.sock", True),
        ("/private/tmp/slimemold-tmux-1/tmux-7/default", False),
        ("/private/tmp/bellhop-7/codex-lead.sock", False),
        ("/account/run (1)/codex-lead.sock", False),
        ("/work/spore-1/test.sock", False),
    ],
)
def test_sockets_of_programs_outside_are_closed(path: str, expected: bool) -> None:
    folders = replace(FOLDERS, runtime=Path("/account/run (1)"))
    assert matched(built(folders), "deny network-outbound", path) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/private/tmp/tmux-7", True),
        ("/private/tmp/tmux-7/default", True),
        ("/private/tmp/bellhop-8", True),
        ("/account/run (1)", True),
        ("/account/run (1)/pi-lead.tmux", True),
        ("/account/run (1)/codex-lead.sock", False),
        ("/private/tmp/slimemold-tmux-1/tmux-7", False),
    ],
)
def test_no_worker_can_put_its_own_socket_in_place_of_a_terminal(path: str, expected: bool) -> None:
    folders = replace(FOLDERS, runtime=Path("/account/run (1)"))
    assert matched(built(folders), "deny file-write*", path) == expected


def test_container_folders_are_closed_to_reading() -> None:
    folders = replace(FOLDERS, unreadable=(Path("/account/.colima"),))
    assert named(built(folders), "deny file-read-data") == {"/account/.colima"}


@pytest.mark.parametrize(
    ("name", "written"),
    [
        ("7.json", True),
        ("7.0a1b.key", True),
        ("7.0a1b.key.tmp.81aef54e", True),
        ("7.json.other", False),
        ("other.json", False),
        ("x7.json", False),
        ("7.x/other.json", False),
    ],
)
def test_a_session_writes_only_files_named_after_a_process(name: str, written: bool) -> None:
    worker = replace(WORKER, registry=Path("/account/claude/sessions"))
    (rule,) = rules(built(worker=worker), "allow file-write*")
    assert "(vnode-type REGULAR-FILE)" in rule
    pattern = rule.split('#"')[1].split('"')[0]
    assert bool(re.search(pattern, f"/account/claude/sessions/{name}")) == written


def test_claude_session_keys_and_listing_are_denied() -> None:
    registry = Path("/account/claude/sessions")
    document = built(worker=replace(WORKER, registry=registry))
    assert f'(deny file-read-data (literal "{registry}"))' in rules(document, "deny file-read-data")
    assert matched(document, "deny file-read-data", f"{registry}/7.0a1b.key")
    assert matched(document, "deny file-read-data", f"{registry}/7.0a1b.key.tmp.81aef54e")
    assert not matched(document, "deny file-read-data", f"{registry}/7.json")


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/private/tmp/cc-socks", True),
        ("/private/tmp/cc-socks/12.sock", True),
        ("/private/tmp/cc-socks-501", True),
        ("/private/tmp/cc-socks-501/12.sock", True),
        ("/private/tmp/slimemold-cc-abc", True),
        ("/private/tmp/slimemold-cc-abc/cc-socks/12.sock", True),
        ("/private/tmp/cc-socks-other/12.sock", False),
        ("/private/tmp/other/12.sock", False),
    ],
)
def test_claude_socket_folders_are_closed_to_every_worker(path: str, expected: bool) -> None:
    document = built()
    assert matched(document, "deny network-outbound", path) == expected
    assert matched(document, "deny file-write*", path) == expected


def test_a_claude_worker_opens_only_its_own_socket_folder() -> None:
    claude_tmp = Path("/private/tmp/slimemold-cc-own")
    socks = claude_tmp / "cc-socks"
    document = built(worker=replace(WORKER, claude_tmp=claude_tmp))
    order = document["unsafe_macos_seatbelt_rules"]
    deny_write = '(deny file-write* (regex #"^/private/tmp/slimemold-cc-"))'
    deny_net = '(deny network-outbound (regex #"^/private/tmp/slimemold-cc-"))'
    allow_write = f'(allow file-write* (subpath "{claude_tmp}"))'
    allow_net = f'(allow network-outbound (subpath "{socks}"))'
    deny_unlink = (
        f'(deny file-write-unlink (require-any (literal "{claude_tmp}") (literal "{socks}")))'
    )
    deny_symlink = (
        "(deny file-write-create (require-all (vnode-type SYMLINK) "
        f'(require-any (literal "{claude_tmp}") (literal "{socks}"))))'
    )
    assert order.index(deny_write) < order.index(allow_write) < order.index(deny_unlink)
    assert order.index(deny_net) < order.index(allow_net)
    assert order.index(allow_write) < order.index(deny_symlink)


@pytest.mark.parametrize(("harness", "kept"), [("claude", True), ("pi", False)])
def test_worker_paths_keeps_claude_tmp_only_for_claude(harness: str, kept: bool) -> None:
    claude_tmp = Path("/private/tmp/slimemold-cc-own")
    worker = worker_paths(
        harness,
        Path("/home"),
        checkout=Path("/c"),
        session=Path("/s"),
        save_login=False,
        claude_tmp=claude_tmp,
    )
    assert worker.claude_tmp == (claude_tmp if kept else None)


def test_a_denied_path_is_closed_and_no_folder_above_it_moves() -> None:
    document = built(replace(FOLDERS, denied=(Path("/account/cache/inner/keys"),)))
    assert (
        "(deny file-read-data file-read-xattr file-write* file-clone network-outbound "
        '(subpath "/account/cache/inner/keys"))'
    ) in document["unsafe_macos_seatbelt_rules"]
    assert {"/account/cache/inner", "/account/cache/inner/keys"} <= (
        named(document, "deny file-write-unlink") & named(document, "deny file-write-create")
    )


def test_a_container_folder_and_those_above_it_stay_in_place() -> None:
    document = built(replace(FOLDERS, unreadable=(Path("/private/tmp/data/containers"),)))
    assert {"/private/tmp/data", "/private/tmp/data/containers"} <= (
        named(document, "deny file-write-unlink")
    )


def test_a_link_to_a_denied_path_cannot_be_replaced() -> None:
    document = built(replace(FOLDERS, denied_links=(Path("/account/cache/link"),)))
    assert (
        '(deny file-write* (require-any (literal "/account/cache/link")))'
        in (document["unsafe_macos_seatbelt_rules"])
    )


def test_folders_are_cloned_only_within_the_writable_places() -> None:
    (rule,) = rules(built(), "deny file-clone")
    assert set(re.findall(r'subpath "([^"]+)"', rule)) == {
        *map(str, (*FOLDERS.all_granted, *FOLDERS.temporary, WORKER.checkout, WORKER.session))
    }


def test_no_worker_connects_below_a_browser_folder() -> None:
    document = built(replace(FOLDERS, browsers=(Path("/account/vault"),)))
    assert (
        '(deny network-outbound (subpath "/account/vault"))'
        in (document["unsafe_macos_seatbelt_rules"])
    )


@pytest.mark.parametrize("browser", [True, False])
def test_the_rules_for_chrome_come_with_the_browser(browser: bool) -> None:
    document = built(replace(FOLDERS, browser=browser))
    assert bool(rules(document, "allow mach-register")) == browser
    assert ("(allow iokit-open)" in document["unsafe_macos_seatbelt_rules"]) == browser


@pytest.mark.parametrize(("save_login", "login"), [(True, "/pi/auth.json"), (False, None)])
def test_only_save_login_names_the_sign_in_file(save_login: bool, login: str | None) -> None:
    worker = worker_paths(
        "pi", Path("/pi"), checkout=Path("/c"), session=Path("/s"), save_login=save_login
    )
    assert worker.login == (Path(login) if login else None)
    assert worker.locks == tuple(
        Path("/pi") / f"{name}.json.lock" for name in ("auth", "settings", "trust", "models-store")
    )


def test_workers_signal_only_processes_of_their_own_sandbox() -> None:
    assert built()["security"]["signal_mode"] == "isolated"


@pytest.mark.parametrize("name", ['a"b', "$HOME", "a*", "a?", "a\\b", "a\nb"])
def test_a_path_the_profile_would_read_differently_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="cannot name a path"):
        built(replace(FOLDERS, granted=(Path("/account") / name,)))


@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        ("/account", "it contains the root (/account/work)"),
        ("/account/work", "it contains the root (/account/work)"),
        ("/account/work/other", "it lies in the root (/account/work)"),
        ("/account/workshop", None),
    ],
)
def test_conflict_names_the_place_a_folder_overlaps(folder: str, expected: str | None) -> None:
    assert conflict(Path(folder), [("the root", Path("/account/work"))]) == expected


@pytest.mark.parametrize(
    ("folder", "expected"),
    [("/pnpm", "it contains a program folder (/pnpm)"), ("/pnpm/store", None)],
)
def test_a_folder_below_a_program_folder_is_no_conflict(folder: str, expected: str | None) -> None:
    assert conflict(Path(folder), [], [("a program folder", Path("/pnpm"))]) == expected


def test_a_refusal_names_the_setting_the_folder_and_the_reason() -> None:
    folders = [("write", Path("/fine")), ("write", Path("/work"))]
    assert refusal(folders, [("the root", Path("/work/root"))], []) == (
        "write: a spore must not write to /work: it contains the root (/work/root)"
    )
