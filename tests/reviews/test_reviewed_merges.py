import json
from functools import partial
from pathlib import Path

import pytest

from reviews.test_github import NODE
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.commands import poll as _cmd_poll
from slimemold.diagnostics.alerts import Alert
from slimemold.reviews import github, pull_list, reviewed_merges
from slimemold.reviews.poll import ReviewAnswers
from slimemold.scheduler.clock_io import Services

OPEN_LISTING = {
    "title": "t",
    "body": None,
    "createdAt": "2027-01-01T00:00:00Z",
    "updatedAt": "2027-01-01T00:00:00Z",
}
MERGED_LISTING = {
    "title": "t",
    "createdAt": "2027-01-01T00:00:00Z",
    "closedAt": "2027-01-02T00:00:00Z",
    "headRefOid": "h",
    "mergedBy": {"login": "dev"},
}


def block(first: str = "No", last: str = "Yes", note: str = "details") -> str:
    return "\r\n".join(
        [
            "## Reviewed",
            "",
            f"✅ **For Pat (Jr.):** {first} {note}\\",
            "✅ **What:** change\\",
            "✅ **Why:** reason\\",
            "✅ **Review:** independent\\",
            "✅ **Findings:** zero\\",
            "✅ **QA:** checked\\",
            f"⚠️ **Look closer:** {last} {note}",
        ]
    )


def short_block(first: str = "No", after: str = "") -> str:
    return (
        "\r\n".join(
            [
                "## Reviewed",
                "",
                f"✅ **For Pat (Jr.):** {first} — reason\\",
                "✅ **What:** change and reason\\",
                "✅ **Checked:** independent, zero findings; Head 0123abc",
            ]
        )
        + after
    )


def merge(number: int, body: object, author: str = "dev") -> dict[str, object]:
    at = f"2027-01-02T{number // 3600:02}:{number // 60 % 60:02}:{number % 60:02}Z"
    return {
        "number": number,
        "mergedAt": at,
        "updatedAt": at,
        "author": {"login": author},
        "body": body,
    }


class Clock:
    def __init__(self, path: Path, patch: pytest.MonkeyPatch) -> None:
        self.config = path / "config/slimemold"
        self.config.mkdir(parents=True)
        self.state = path / "state"
        self.paths = _cmd_common.ClockPaths(path, self.config.parent, self.state, {})
        (self.config / "poll.toml").write_text(
            'dev = "dev"\nmaintainer = "pat"\nalerts_room = "room"\n'
            '[repo."org/project"]\nowners = ["agent"]\nreview = "author"\n'
        )
        (self.config / "digest.toml").write_text('room = "digest"\nat = "00:00"')
        self.pulls: list[dict[str, object]] = []
        self.pages: list[list[dict[str, object]]] = [[]]
        self.calls: list[tuple[int, bool]] = []
        self.errors: list[dict[str, object]] = []
        self.reject: int | None = None
        self.deliveries: list[Alert] = []
        self.failure: Exception | None = None
        patch.setenv("GH_TOKEN_ORG", "fixture")
        patch.setenv("XDG_CONFIG_HOME", str(self.config.parent))
        patch.setattr(_cmd_poll, "fetch", partial(github.fetch, send=self.post))
        patch.setattr(_cmd_common, "send", self.send)

    def enable(self) -> None:
        (self.config / reviewed_merges.CONFIG).write_text('maintainer_label = "Pat (Jr.)"')

    def post(self, payload: bytes, token: str) -> bytes:
        request = json.loads(payload)
        index = int(request["variables"].get("after", 0))
        bodies = " body " in request["query"]
        self.calls.append((index, bodies))
        if self.reject == index and bodies:
            return b'{"errors":[{"message":"refused fixture field"}]}'
        nodes = self.pages[index]
        shown = nodes if bodies else [{k: v for k, v in n.items() if k != "body"} for n in nodes]
        listing = "mergedBy" in request["query"]
        merged = {
            "nodes": [{**n, **MERGED_LISTING} for n in shown] if listing else shown,
            "pageInfo": {"hasNextPage": index + 1 < len(self.pages), "endCursor": str(index + 1)},
        }
        repository = {
            "defaultBranchRef": {
                "target": {
                    "oid": "head",
                    "statusCheckRollup": None,
                    "checkSuites": {"nodes": []},
                    "associatedPullRequests": {"nodes": []},
                }
            },
            "open": {
                "nodes": [{**n, **OPEN_LISTING} for n in self.pulls] if listing else self.pulls,
                "pageInfo": {"hasNextPage": False},
            },
            "merged": merged,
            **(
                {"closed": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
                if "closed:" in request["query"]
                else {}
            ),
        }
        return json.dumps(
            {"data": {"repository": repository}, "errors": self.errors if bodies else []}
        ).encode()

    def send(self, room: str, alert: Alert, *args: object, **kwargs: object) -> None:
        self.deliveries.append(alert)
        if self.failure:
            raise self.failure

    def poll(self) -> int:
        return cli.main(["poll", "--apply", "--state-dir", str(self.state)])

    def listed_pulls(self) -> dict[int, tuple[dict[str, object], str | None, str | None]]:
        listed = json.loads((self.state / pull_list.NAME).read_text())["repos"]["org/project"]
        return {
            p["number"]: (p["answers"], p["maintainer_text"], p["look_closer_text"])
            for p in listed["pulls"]
        }


@pytest.fixture
def clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(tmp_path, monkeypatch)


@pytest.mark.parametrize("extra", ["", "do-not-retain-" * 160_000])
def test_free_text_reaches_only_the_two_answer_lines_of_the_pull_request_list(
    clock: Clock, capsys: pytest.CaptureFixture[str], extra: str
) -> None:
    clock.enable()
    assert clock.poll() == 0
    clock.pages = [[merge(7, block(note="do-not-retain") + extra)]]
    assert clock.poll() == 0
    assert not (clock.state / "reviewed-merges.json").exists()
    logs = capsys.readouterr()
    assert "do-not-retain" not in logs.out + logs.err
    kept = [f for f in clock.state.iterdir() if f.is_file() and f.name != pull_list.NAME]
    assert all(b"do-not-retain" not in f.read_bytes() for f in kept)
    listing = (clock.state / pull_list.NAME).read_text()
    assert [word for word in ("reason", "independent", "checked") if word in listing] == []
    listed = json.loads(listing)["repos"]["org/project"]
    assert [(p["maintainer_text"], p["look_closer_text"]) for p in listed["pulls"]] == [
        ("No do-not-retain", pull_list.shown("Yes do-not-retain" + extra, 200))
    ]


def test_each_page_uses_optional_field_until_one_falls_back(clock: Clock) -> None:
    clock.enable()
    clock.pages = [[merge(1, block())]]
    assert clock.poll() == 0
    clock.pages = [
        [merge(5, block())],
        [merge(4, block())],
        [merge(3, block())],
        [merge(1, block())],
    ]
    clock.reject = 2
    assert clock.poll() == 0
    assert clock.calls[1:] == [(0, True), (1, True), (2, True), (2, False), (3, False)]
    assert set(clock.listed_pulls()) == {1}


def test_only_body_field_errors_allow_other_summaries_through(clock: Clock) -> None:
    clock.enable()
    assert clock.poll() == 0
    clock.pages = [[merge(3, None), merge(4, block())]]
    clock.errors = [{"path": ["repository", "merged", "nodes", 0, "body"]}]
    assert clock.poll() == 0
    assert clock.calls == [(0, True), (0, True)]
    pulls = clock.listed_pulls()
    assert pulls[3][0] == {"maintainer": None, "look_closer": None}
    assert pulls[4][0] == {"maintainer": False, "look_closer": True}
    clock.pages = [[merge(5, None), merge(6, block())]]
    clock.errors.append({"path": ["repository", "open"]})
    assert clock.poll() == 0
    assert clock.calls[-2:] == [(0, True), (0, False)]
    assert set(clock.listed_pulls()) == {3, 4}


def test_byte_prefix_cannot_complete_a_partial_answer(clock: Clock) -> None:
    clock.enable()
    assert clock.poll() == 0
    text = block().split("⚠️ **Look closer:**")[0]
    final = "⚠️ **Look closer:** Yes"
    pad = "é" * ((reviewed_merges.PREFIX - len((text + final).encode())) // 2)
    before = text.replace("checked", "checked" + pad) + final
    before = before.replace(
        "checked", "checked" + " " * (reviewed_merges.PREFIX - len(before.encode()))
    )
    assert len(before.encode()) == reviewed_merges.PREFIX
    beyond = before.replace("checked", "checked" + "é" * len(final.encode()))
    clock.pages = [[merge(5, before + "terday"), merge(6, beyond), merge(7, before)]]
    assert clock.poll() == 0
    pulls = clock.listed_pulls()
    assert pulls[5][0] == {"maintainer": None, "look_closer": None}
    assert pulls[6][0] == {"maintainer": False, "look_closer": None}
    assert pulls[7][0] == {"maintainer": False, "look_closer": True}


def test_depleted_body_fallback_budget_preserves_cursor(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.enable()
    assert clock.poll() == 0
    clock.pages = [[merge(3, block())]]
    clock.reject = 0

    def fetch(  # noqa: PLR0913
        slug: str, token: str, *, since: str | None, expired: object, label: str, listing: bool
    ) -> object:
        return github.fetch(
            slug, token, clock.post, since, lambda: True, label=label, listing=listing
        )

    with monkeypatch.context() as patch:
        patch.setattr(_cmd_poll, "fetch", fetch)
        assert clock.poll() == 0
    assert clock.calls == [(0, True), (0, True)]
    assert json.loads((clock.state / "poll.json").read_text())["resume"] == "org/project"
    clock.reject = None
    assert clock.poll() == 0
    assert clock.listed_pulls()[3][0] == {"maintainer": False, "look_closer": True}


def test_late_page_deadline_delivers_conflict_and_holds_merge_cursor(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.enable()
    clock.pages = [[merge(1, block())]]
    assert clock.poll() == 0
    (clock.state / "claims.json").write_text('{"org/project": {"7": "agent"}}')
    head: dict[str, object] = {"oid": "h1", "statusCheckRollup": None, "checkSuites": {"nodes": []}}
    clock.pulls.append({**NODE, "commits": {"nodes": [{"commit": head}]}})
    clock.pages = [[merge(3, block())], [merge(1, block())]]
    clock.reject = 1

    def fetch(  # noqa: PLR0913
        slug: str, token: str, *, since: str | None, expired: object, label: str, listing: bool
    ) -> object:
        return github.fetch(
            slug,
            token,
            clock.post,
            since,
            lambda: (1, True) in clock.calls,
            label=label,
            listing=listing,
        )

    sent: list[tuple[str, ...]] = []

    def board(_: Services, *args: str) -> dict[str, object]:
        sent.append(args)
        return {
            "message": {"id": "cb_0123456789ab", "receipts": [{"recipient": "agent", "read_at": 1}]}
        }

    monkeypatch.setattr(_cmd_poll, "fetch", fetch)
    monkeypatch.setattr(Services, "board", board)
    assert clock.poll() == 1
    assert sent == [
        (
            "dm",
            "agent",
            "From the clock, about pull requests:\n- org/project#7 conflicts with its base branch: https://github.com/org/project/pull/7",
        )
    ]
    assert clock.calls == [(0, True), (0, True), (1, True)]
    memory = json.loads((clock.state / "poll.json").read_text())
    assert memory["repos"]["org/project"]["merged_at"] == "2027-01-02T00:00:01Z"


def test_three_line_block_is_listed_whenever_the_maintainer_answer_is_no(
    clock: Clock,
) -> None:
    clock.enable()
    assert clock.poll() == 0
    clock.pages = [
        [
            merge(3, short_block()),
            merge(4, short_block(first="Yes")),
            merge(5, short_block(after="\r\n")),
            merge(6, short_block(after="\r\n\r\n### Detail\r\n")),
            merge(7, short_block(first="Nobody")),
            merge(8, short_block(), "dependency-bot"),
        ]
    ]
    assert clock.poll() == 0
    assert pull_list.load(clock.state / pull_list.NAME, "dev")
    pulls = clock.listed_pulls()
    assert {k: pulls[k] for k in (3, 4)} == {
        3: ({"maintainer": False, "look_closer": None}, "No — reason", None),
        4: ({"maintainer": True, "look_closer": None}, "Yes — reason", None),
    }


def lines(*names: str) -> str:
    marked = {"For": "For Pat (Jr.):** Yes", "Look closer": "Look closer:** No"}
    rows = (f"✅ **{marked.get(name, name + ':** text')}\\" for name in names)
    return "\n".join(["## Reviewed", "", *rows])


@pytest.mark.parametrize(
    ("body", "found"),
    [
        (lines("For", "What", "Why", "Code review", "QA", "Made by"), (True, None)),
        (lines("For", "Look closer", "What", "Checked"), (True, False)),
        (lines("For", "What", "Look closer", "QA", "Made by"), (True, False)),
        (lines("For", "What", "Review", "Findings", "QA", "Look closer"), (True, False)),
        (lines("For"), (True, None)),
        (lines("For", "Checked", "What"), (True, None)),
        (lines("For", "What", "Checked") + "\nand a fourth line", (True, None)),
        (lines("For", "What", "Checked").replace("✅ **Checked", "**Checked"), (True, None)),
        (lines("For", "Look closer") + "\n✅ **Look closer:** Maybe\\", (True, False)),
        (lines("For", "What") + "\n✅ **Look closer** needs another pass\\", (True, None)),
    ],
)
def test_block_with_any_lines_is_read(body: str, found: tuple[bool, bool | None]) -> None:
    assert reviewed_merges.summary(body, "Pat (Jr.)") == (
        ReviewAnswers(*found),
        "Yes",
        None if found[1] is None else "No",
    )


def test_the_two_blocks_of_older_templates_stay_readable() -> None:
    assert reviewed_merges.summary(block(), "Pat (Jr.)") == (
        ReviewAnswers(False, True),
        "No details",
        "Yes details",
    )
    assert reviewed_merges.summary(short_block(), "Pat (Jr.)") == (
        ReviewAnswers(False, None),
        "No — reason",
        None,
    )


@pytest.mark.parametrize(
    "body",
    [
        "preamble\n" + lines("For", "What", "Checked"),
        "## Reviewed\n",
        "## Reviewed\n✅ **For Pat (Jr.):** Yes\\",
        lines("For", "What", "Checked").replace("✅ **For", "**For"),
        "## Reviewed\n\n✅ **For Pat (Jr.):** Nobody — text\\",
        "## Reviewed\n\n✅ **For Pat (Jr.):** Yes—glued\\",
        lines("For", "What") + "\n✅ **Look closer:** Maybe — later\\",
        lines("For", "What") + "\n✅ **Look closer:**Yes glued to the label\\",
        lines("For", "What") + "\n⚠️ **Look closer:** yesterday and before\\",
    ],
)
def test_unreadable_opening_or_answer(body: str) -> None:
    assert reviewed_merges.summary(body, "Pat (Jr.)") is None


@pytest.mark.parametrize("below", ["✅ **Look closer:** No\\", "✅ **Look closer:** Maybe\\"])
def test_look_closer_below_the_block_does_not_count(below: str) -> None:
    body = lines("For", "What", "Checked") + "\n\n" + below
    assert reviewed_merges.summary(body, "Pat (Jr.)") == (ReviewAnswers(True, None), "Yes", None)


@pytest.mark.parametrize("end", ["", "\n", "\n\nmore", "\n  \n**Look closer:** Yes", "\n  "])
def test_block_ends_at_a_blank_line_or_the_end(end: str) -> None:
    assert reviewed_merges.summary(lines("For", "What", "Checked") + end, "Pat (Jr.)") == (
        ReviewAnswers(maintainer=True, look_closer=None),
        "Yes",
        None,
    )


def test_load_label_reads_both_plain_file_and_relative_link(tmp_path: Path) -> None:
    raw = 'maintainer_label = "Pat"\n'
    plain = tmp_path / "plain.toml"
    plain.write_text(raw, encoding="utf-8")
    store = tmp_path / ".slimemold-rules" / "current"
    store.mkdir(parents=True)
    (store / reviewed_merges.CONFIG).write_text(raw, encoding="utf-8")
    link = tmp_path / reviewed_merges.CONFIG
    link.symlink_to(Path(".slimemold-rules", "current", reviewed_merges.CONFIG))
    assert reviewed_merges.load_label(plain) == "Pat"
    assert reviewed_merges.load_label(link) == "Pat"
