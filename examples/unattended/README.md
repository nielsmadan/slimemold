# Unattended

Adds the clock as a service, alerts, the daily digest, usage limits, and the deploy watchdog on top
of [`examples/first-fleet`](../first-fleet). Unchanged files from `first-fleet` are not repeated
here.

See:

- [Alerts and the daily digest](../../docs/user/alerts-and-the-daily-digest.md) for `alerts.toml`,
  `digest.toml`, and `bin/alert-to-file`.
- [Health, history and the watchdog](../../docs/user/health-history-and-the-watchdog.md) for
  `etc/watchdog.toml` and `etc/clock.toml`.
- [Usage and limits](../../docs/user/usage-and-limits.md) for `pace.toml` and `usage.toml`.
- [Schedules and the clock](../../docs/user/schedules-and-the-clock.md#4-run-the-clock-as-a-service)
  for installing `etc/clock-service.toml` and its LaunchAgent plist.
- [`watchdog/README.md`](../../watchdog/README.md) for building and installing the watchdog and
  switching between the watchdog's kill switch and `slimemold-fleet`.

| File | Where it goes | Owner |
| --- | --- | --- |
| `config/alerts.toml` | `~/.config/slimemold/alerts.toml` | fleet user |
| `config/digest.toml` | `~/.config/slimemold/digest.toml` | fleet user |
| `config/pace.toml` | `~/.config/slimemold/pace.toml` | fleet user |
| `config/usage.toml` | `~/.config/slimemold/usage.toml` | fleet user |
| `bin/alert-to-file` | `/opt/example/bin/alert-to-file` (or `~/first-fleet/bin/alert-to-file` when testing; test sender writing to `~/first-fleet/alerts/<room>.jsonl`) | root or fleet user |
| `etc/clock.toml` | `/etc/slimemold/clock.toml` | root (`0644`) |
| `etc/clock-service.toml` | `/etc/slimemold/clock-service.toml` | root (`0644`) |
| `etc/watchdog.toml` | `/etc/watchdog/config.toml` | root (`0644`) |

Replace `example` and `501` in `etc/clock-service.toml` and `etc/watchdog.toml` with your fleet
user's name and UID, and install the LaunchAgent plist before enabling `pause` and `resume` in
`etc/watchdog.toml`.
