# User guides

> [!WARNING]
> Slime Mold is pre-alpha. Commands, files and formats change without notice.

The [README](../../README.md) says what Slime Mold is and names its parts. These pages say how to
use it and look up every command and configuration file. Contributor and wrapper docs cover
[installer internals](../install.md), [launcher internals and wrapper API](../launcher.md) and
[clock service internals](../clock-service.md).

## Start here

| Page | What it covers |
| --- | --- |
| [Getting started](getting-started.md) | From nothing to a first agent and a first spore on your Mac, and how to remove what you set up |
| [How it fits together](how-it-fits-together.md) | What happens between a definition file and a running agent, and which tool does which part |

## Guides

| I want to… | Page |
| --- | --- |
| describe an agent, give it instructions, a model and a memory, and change them later | [Agents](agents.md) |
| give agents the keys and tokens they need, and only those | [Secrets](secrets.md) |
| start, watch, talk to, restart and stop an agent from the terminal, or talk to a copy while it works on | [Day-to-day operation](day-to-day-operation.md) |
| stop everything, keep it stopped, and start it again | [Pausing and stopping](pausing-and-stopping.md) |
| have agents start, restart and wake at fixed times, for unread messages or when a team goes quiet, with the clock as a service and its rules installed | [Schedules and the clock](schedules-and-the-clock.md) |
| hand out single tasks to short-lived workers, and choose and compare the models they run on | [Spores and levels](spores-and-levels.md) |
| limit what a spore can read and write, and which projects a model may see | [Sandboxes and private projects](sandboxes-and-private-projects.md) |
| run the same work every week, when something new turns up, or once an event has happened | [Jobs, triggers and watches](jobs-triggers-and-watches.md) |
| see what each agent uses, stay within my subscriptions, and keep working when one is used up | [Usage and limits](usage-and-limits.md) |
| hear about failures, and get one summary a day | [Alerts and the daily digest](alerts-and-the-daily-digest.md) |
| have agents told about failed checks and pull requests that need attention | [GitHub poll](github-poll.md) |
| have agents told about their waiting and ready tasks, and see what every agent has open and what waits for me | [Tasks and open work](tasks-and-open-work.md) |
| find out whether everything works, and what happened when it did not | [Health, history and the watchdog](health-history-and-the-watchdog.md) |
| keep the disk and the memory free, and all repositories at the same standard | [Housekeeping](housekeeping.md) |
| install a new version and go back to the old one | [Updating and rolling back](updating-and-rolling-back.md) |

## Reference

| Page | What it covers |
| --- | --- |
| [Commands](commands.md) | Every command with its options, output and exit codes |
| [Configuration files](configuration-files.md) | Every file with every key: where it goes, who may write to it, what happens without it |
| [JSON output](json-output.md) | Nested JSON field types, null rules and event shapes for programs that read Slime Mold |
| [Agent programs](agent-programs.md) | What differs between Claude Code, Codex, Pi, Antigravity and OpenCode |

## Example configurations

| Example | What it shows |
| --- | --- |
| [First fleet](../../examples/first-fleet) | One agent and one level of spores, as built in [Getting started](getting-started.md) |
| [Project leads](../../examples/project-leads) | A lead for each repository, spores on three levels, and the [GitHub poll](github-poll.md), as shown in [Spores and levels](spores-and-levels.md#example-project-leads) |
| [Unattended](../../examples/unattended) | The clock as a service, with alerts, usage limits and the watchdog |
