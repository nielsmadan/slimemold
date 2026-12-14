import json
from pathlib import Path

import pytest

from slimemold.poll import Event, RepoMemory, Seen
from slimemold.poll import load_settings as load_poll
from slimemold.poll_memory import Memory, Notice, decode, encode, load

CONFIG = """
dev = "dev"
review = "rev"
{key} = "boss"
alerts_room = "alerts"

[repo."o/guarded"]
lead = "lead-b"
review = "{value}"
"""
SEEN = Seen(
    maintainer_head="h1",
    maintainer_rounds=2,
    maintainer_involved=True,
    maintainer_asked=True,
    maintainer_renewed=True,
)
MEMORY = Memory(
    {"o/guarded": RepoMemory(pulls={7: SEEN})},
    pending=(Notice(None, "maintainer", "o/guarded", 7, "2", "guarded-pr-7-review"),),
)
EARLIER = {
    "niels_head": "h1",
    "niels_rounds": 2,
    "niels": True,
    "niels_asked": True,
    "niels_renewed": True,
}
CURRENT = {
    "maintainer_head": "h1",
    "maintainer_rounds": 2,
    "maintainer_involved": True,
    "maintainer_asked": True,
    "maintainer_renewed": True,
}
OTHER: dict[str, object] = {
    "agent": None,
    "reviewer": None,
    "review_head": None,
    "red_head": None,
    "conflicted": False,
    "answered": [],
    "unclaimed": 0,
}


def config(tmp_path: Path, key: str, value: str) -> Path:
    path = tmp_path / f"{key}-{value}.toml"
    path.write_text(CONFIG.format(key=key, value=value))
    return path


@pytest.mark.parametrize(
    ("key", "value"), [("niels", "niels"), ("niels", "maintainer"), ("maintainer", "niels")]
)
def test_a_config_with_the_earlier_names_means_the_same(
    tmp_path: Path, key: str, value: str
) -> None:
    current = load_poll(config(tmp_path, "maintainer", "maintainer"))
    assert current is not None and current.maintainer == "boss"
    assert load_poll(config(tmp_path, key, value)) == current


def test_a_config_naming_the_maintainer_twice_is_refused(tmp_path: Path) -> None:
    path = config(tmp_path, "maintainer", "maintainer")
    path.write_text('niels = "other"\n' + path.read_text())
    with pytest.raises(ValueError, match="niels and maintainer name the same thing"):
        load_poll(path)


def test_memory_is_written_with_the_names_the_previous_version_reads() -> None:
    data = json.loads(json.dumps(encode(MEMORY)))
    assert data["repos"]["o/guarded"]["pulls"]["7"] == {**OTHER, **EARLIER}
    assert [notice["kind"] for notice in data["pending"]] == ["niels"]
    assert decode(data) == MEMORY


def test_memory_with_the_current_names_loads_the_same() -> None:
    data = json.loads(json.dumps(encode(MEMORY)))
    data["repos"]["o/guarded"]["pulls"]["7"] = {**OTHER, **CURRENT}
    data["pending"][0]["kind"] = "maintainer"
    assert decode(data) == MEMORY


def test_memory_naming_a_field_twice_is_refused(tmp_path: Path) -> None:
    data = json.loads(json.dumps(encode(MEMORY)))
    data["repos"]["o/guarded"]["pulls"]["7"]["maintainer_rounds"] = 5
    path = tmp_path / "poll.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="unreadable poll memory; nothing sent"):
        load(path)


def test_a_finding_keeps_the_trigger_id_the_previous_version_recorded() -> None:
    assert Event("maintainer", "o/guarded", 7, "1").trigger_id == "poll:o/guarded#7:niels:1"
    assert MEMORY.pending[0].trigger_id == "poll:o/guarded#7:niels:2"
