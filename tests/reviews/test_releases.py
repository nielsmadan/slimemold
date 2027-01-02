from dataclasses import replace
from pathlib import Path

import pytest

from reviews.test_poll_send import World, lines
from slimemold.reviews import releases
from slimemold.reviews.poll import Release, Snapshot
from slimemold.reviews.releases import Entry, Known, Store, refreshed

SHA = "a" * 40
JAN_1 = 1767225600
OLD, NEW = JAN_1, JAN_1 + 86400
NOW = JAN_1 + 200_000


def found(*tags: tuple[str, int]) -> Snapshot:
    days = {OLD: "2026-01-01", NEW: "2026-01-02", OLD - 86400: "2025-12-31"}
    published = tuple(Release(tag, SHA, f"{days[at]}T00:00:00Z") for tag, at in tags)
    return Snapshot("m", None, None, (), (), releases=published)


def read(before: Store, snapshot: Snapshot, now: int = NOW) -> Store:
    return refreshed(before, ["o/n"], {"o/n": snapshot}, now)


def seen(store: Store) -> dict[str, int]:
    return {known.tag: known.seen_at for known in store.repos["o/n"].releases}


def test_the_first_look_dates_releases_by_their_publication() -> None:
    assert seen(read(Store(), found(("v2", NEW), ("v1", OLD)))) == {"v2": NEW, "v1": OLD}


def test_a_later_release_is_dated_by_the_save_that_first_has_it() -> None:
    first = read(Store(), found(("v1", OLD)))
    second = read(first, found(("v2", NEW), ("v1", OLD)), NOW + 300)
    third = read(second, found(("v2", NEW), ("v1", OLD)), NOW + 600)
    assert seen(third) == {"v2": NOW + 300, "v1": OLD}


def test_the_first_release_of_a_known_repository_is_new() -> None:
    assert seen(read(read(Store(), found()), found(("v1", OLD)), NOW + 300)) == {"v1": NOW + 300}


def test_an_old_release_that_comes_back_into_reach_is_not_new() -> None:
    before = read(Store(), found(("v2", NEW), ("v1", OLD)))
    after = read(before, found(("v1", OLD), ("v0", OLD - 86400)), NOW + 300)
    assert seen(after) == {"v1": OLD, "v0": OLD - 86400}


def test_releases_that_were_not_read_stay_as_they_were() -> None:
    before = read(Store(), found(("v1", OLD)))
    after = read(before, Snapshot("m", None, None, (), ()), NOW + 300)
    assert after.repos == before.repos


def test_each_save_is_later_than_the_last_even_if_the_clock_was_set_back() -> None:
    assert read(Store(NOW), found(), NOW - 1000).saved_at == NOW + 1


@pytest.mark.parametrize("now", [NOW, NOW - 1000], ids=["same second", "clock set back"])
def test_a_read_is_dated_by_its_save(now: int) -> None:
    first = read(Store(), found(("v1", OLD)))
    unread = Snapshot("m", None, None, (), ())
    assert read(first, unread, now).repos["o/n"].read_at == NOW
    assert read(first, found(("v1", OLD)), now).repos["o/n"].read_at == NOW + 1


def test_a_repository_no_longer_watched_is_dropped() -> None:
    before = read(Store(), found(("v1", OLD)))
    assert refreshed(before, [], {}, NOW).repos == {}


def test_the_newest_release_is_the_last_published_of_any_part() -> None:
    parts = (Known("go/v0.2.0", SHA, OLD, OLD), Known("rust-v0.1.0", SHA, NEW, NEW))
    newest = Entry(NOW, parts).newest
    assert newest is not None
    assert newest.tag == "rust-v0.1.0"


def test_a_prerelease_made_a_full_release_is_new_unless_it_already_counted() -> None:
    def rc(snapshot: Snapshot) -> Snapshot:
        assert snapshot.releases is not None
        newest, *rest = snapshot.releases
        return replace(snapshot, releases=(replace(newest, prerelease=True), *rest))

    both = found(("v2", NEW), ("v1", OLD))
    assert seen(read(read(Store(), rc(both)), both, NOW + 300)) == {"v2": NOW + 300, "v1": OLD}
    only = found(("v2", NEW))
    assert seen(read(read(Store(), rc(only)), only, NOW + 300)) == {"v2": NEW}


def test_the_newest_is_a_prerelease_only_where_there_is_nothing_else() -> None:
    rc = Known("v2-rc", SHA, NEW, NEW, prerelease=True)
    full = Known("v1", SHA, OLD, OLD)
    assert [Entry(NOW, kept).newest for kept in ((rc, full), (rc,))] == [full, rc]


def test_the_record_reads_back_as_saved(tmp_path: Path) -> None:
    path = tmp_path / releases.NAME
    store = Store(NOW, {"o/n": Entry(NOW, (Known("go/v1", None, OLD, NEW, prerelease=True),))})
    releases.save(path, store)
    assert releases.load(path) == store


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("{", id="not JSON"),
        pytest.param('{"version": 2, "saved_at": 1, "repos": {}}', id="other version"),
        pytest.param('{"version": true, "saved_at": 1, "repos": {}}', id="version no number"),
        pytest.param('{"version": 1, "saved_at": -1, "repos": {}}', id="odd time"),
        pytest.param(
            '{"version": 1, "saved_at": 1, "repos": {"o/n": {"read_at": 1, "releases": [{}]}}}',
            id="odd release",
        ),
    ],
)
def test_an_unreadable_record_is_refused(tmp_path: Path, text: str) -> None:
    path = tmp_path / releases.NAME
    path.write_text(text)
    with pytest.raises(ValueError, match="unreadable record of releases"):
        releases.load(path)


def test_an_applied_round_keeps_the_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    world.releases = (Release("v1", SHA, "2026-01-01T00:00:00Z"),)
    assert world.run() == 0
    stored = releases.load(world.state / releases.NAME)
    assert stored is not None
    assert seen(stored) == {"v1": OLD}


def test_an_applied_round_without_an_answer_says_so_and_keeps_what_it_had(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path, monkeypatch)
    world.releases = (Release("v1", SHA, "2026-01-01T00:00:00Z"),)
    world.run()
    capsys.readouterr()
    world.releases = None
    assert world.run() == 0
    unread = [line for line in lines(capsys) if line["status"] == "releases-unread"]
    assert [line["repos"] for line in unread] == [["o/n"]]
    stored = releases.load(world.state / releases.NAME)
    assert stored is not None
    assert seen(stored) == {"v1": OLD}
