import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from slimemold.providers import pace, pace_config, pace_move, provider_return
from slimemold.providers.provider_record import UNTIL, load
from slimemold.runtime.events import printable


def add_parsers(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]", config_home: Path
) -> None:
    parser = commands.add_parser("pace", help="show subscription usage and levels")
    parser.add_argument(
        "--json", action="store_true", help="print one JSON document (not accepted by pin or unpin)"
    )
    actions = parser.add_subparsers(dest="pace_action")
    pin = actions.add_parser("pin", help="hold a subscription at a level until a local time")
    unpin = actions.add_parser("unpin", help="use the subscription's own level again")
    move = actions.add_parser("move", help="preview the nightly move with the figures of now")
    move.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="print one JSON document"
    )
    for action in (pin, unpin):
        action.add_argument("subscription", help="subscription name from pace.toml")
    pin.add_argument("level", choices=pace.LEVELS, help="level to hold the subscription at")
    pin.add_argument(
        "--until",
        required=True,
        metavar="'YYYY-MM-DD HH:MM'",
        help="local time when the pin expires",
    )
    for command in (parser, pin, unpin, move):
        default = None if command is parser else argparse.SUPPRESS
        command.add_argument("--config", type=Path, default=default, help="pace.toml to read")
        command.add_argument(
            "--state-dir", type=Path, default=default, help="clock state directory"
        )
    parser.set_defaults(config=config_home / "slimemold" / pace_config.CONFIG)


def validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.command == "pace" and args.pace_action in ("pin", "unpin") and args.json:
        parser.error(f"pace {args.pace_action} does not accept --json")


def until(text: str, zone: ZoneInfo, now: float) -> int:
    local = datetime.strptime(text, UNTIL).replace(tzinfo=zone)
    epoch = int(local.timestamp())
    if datetime.fromtimestamp(epoch, zone).strftime(UNTIL) != text:
        raise ValueError(f"--until: expected YYYY-MM-DD HH:MM in {zone.key}")
    if epoch <= now:
        raise ValueError("--until must be in the future")
    return epoch


def line(item: pace.Standing, zone: ZoneInfo, now: float, *, show_window: bool = False) -> str:
    def local(at: int) -> str:
        return datetime.fromtimestamp(at, zone).strftime(UNTIL)

    parts = [item.subscription, item.level if item.known else "unknown"]
    if not item.known and item.fetched_at is not None:
        parts[1] = f"unknown (last {item.level})"
    if item.pinned_until is not None:
        parts[1] = f"pinned {item.level} until {local(item.pinned_until)}"
        if not item.known:
            parts.append("unknown")
    if item.surplus:
        parts.append("surplus")
    if item.use_up:
        parts.append("use up")
    if item.reserve_until is not None:
        parts.append(f"reserve until {local(item.reserve_until)}")
    if show_window and item.window is not None:
        parts.append(item.window)
    if item.used is not None:
        parts.append(f"{item.used:g}% used")
    if item.room is not None:
        parts.append(f"{item.room:+.1f} points")
    if item.resets_at is not None:
        parts.append(f"resets {local(item.resets_at)}")
    if item.fetched_at is not None:
        age = int(now) - item.fetched_at
        parts.append(f"{age // 60}m {age % 60}s old")
    if item.full_until is not None:
        parts.append(f"short window full until {local(item.full_until)}")
    return "  ".join(parts)


def preview(
    args: argparse.Namespace, directory: Path, settings: pace_config.Settings | None, now: float
) -> int:
    tonight = pace_move.tonight(settings, directory, now, preview=True)
    if tonight is None:
        print(json.dumps({"enabled": False}) if args.json else "The nightly move is off.")
        return 0
    root = args.config.absolute().parent
    seats = [one.seat for one in provider_return.kept(root, preview=True)]
    out = load(root).active(now)
    _, event = tonight.decide(seats, pace_move.load(root), out)
    if args.json:
        print(json.dumps({"enabled": True, **event}))
        return 0
    print("Room after the coming day's share")
    for name, points in tonight.room.items():
        figure = "unknown" if points is None else f"{points:+.1f} points"
        print(f"  {name}  {figure}{'  out' if name in out else ''}")
    changes = event["changes"]
    if isinstance(changes, dict) and changes:
        print("At the next start")
        for name, change in changes.items():
            print(f"  {name}  {change['from']} -> {change['to']}")
    else:
        print("No agent would change.")
    return 0


def run(args: argparse.Namespace, directory: Path, now: float) -> int:
    try:
        settings = pace_config.load_settings(args.config)
        if args.pace_action == "move":
            return preview(args, directory, settings, now)
        if args.json and not args.pace_action:
            print(
                json.dumps(
                    {
                        "schema_version": 1,
                        "generated_at": int(now),
                        "subscriptions": pace.subscriptions(directory, settings, now),
                    }
                )
            )
            return 0
        if settings is None:
            hint = (
                f"Configure subscriptions in {args.config} with provider and account (ID). "
                "Supported providers supply window defaults; other providers need weekly or monthly."
            )
            if args.pace_action:
                raise ValueError(hint)
            print(hint)
            return 0
        if args.pace_action:
            if args.subscription not in settings.subscriptions:
                raise ValueError(f"unknown subscription {args.subscription!r}")
            pin = None
            if args.pace_action == "pin":
                pin = pace.Pin(args.level, until(args.until, settings.zone, now))
            pace.set_pin(directory, args.subscription, pin)
        items = pace.standings(directory, settings, now)
    except (ValueError, OSError, OverflowError, RecursionError) as exc:
        print(f"slimemold pace: {printable(exc)}", file=sys.stderr)
        return 1
    if args.pace_action:
        sub = settings.subscriptions[args.subscription]
        print(
            line(
                items[args.subscription],
                settings.zone,
                now,
                show_window=sub.monthly is not None,
            )
        )
    else:
        for name, item in items.items():
            sub = settings.subscriptions[name]
            print(line(item, settings.zone, now, show_window=sub.monthly is not None))
    return 0
