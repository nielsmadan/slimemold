from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

from slimemold.providers.provider_record import Outage, Record, save

UNTIL = int(datetime(2099, 12, 28, 10, 20).timestamp())
SHOWN = "2099-12-28 10:20"
WAITS = f"it waits for its provider: openai is out until {SHOWN}"
NOT_BACK = (
    "its provider is back, and it can start once the clock has put it back; "
    "`slimemold sync` does that at once"
)


def strengths(agents: Path, **rows: str) -> None:
    sides = {
        "openai": "codex",
        "anthropic": "claude",
        "router": "pi",
        "second": "pi",
    }
    lines = []
    for row, text in rows.items():
        lines.append(f"[{row}]")
        for part in text.split(", "):
            provider, model, effort = part.split(" ")
            lines.append(
                f'{provider} = {{ harness = "{sides[provider]}", model = "{model}", '
                f'effort = "{effort}" }}'
            )
    agents.mkdir(parents=True, exist_ok=True)
    (agents / "strengths.toml").write_text("\n".join(lines) + "\n")


def outages(*providers: str, until: int = UNTIL) -> dict[str, Outage]:
    return {name: Outage(until, 1000, "alder") for name in providers}


def record(
    directory: Path,
    *providers: str,
    until: int = UNTIL,
    moved: Mapping[str, str] | None = None,
    waiting: Mapping[str, Sequence[str]] | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    save(directory, Record(outages(*providers, until=until), moved or {}, waiting or {}))
    return directory


def waits(directory: Path, *agents: str, until: int = UNTIL) -> Path:
    return record(directory, "openai", until=until, waiting={agent: ["openai"] for agent in agents})
