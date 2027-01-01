<h1 align="center">Slime Mold</h1>

<p align="center">
  <img src="assets/logo.svg" alt="Slime Mold logo: a round green spore with branching arms" width="320" height="320">
</p>

<p align="center">
  <a href="https://github.com/nielsmadan/slimemold/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/nielsmadan/slimemold/ci.yml?branch=main&amp;label=CI" alt="CI"></a>
  <a href="https://github.com/nielsmadan/slimemold/releases/latest"><img src="https://img.shields.io/github/v/release/nielsmadan/slimemold" alt="Latest release"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.13%2B-blue" alt="Python 3.13+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/nielsmadan/slimemold" alt="MIT license"></a>
</p>

Building blocks for a software factory: coding agents that build and maintain your projects, and
the programs that start them, give them work and notice when something breaks.

> [!WARNING]
> **Slime Mold is pre-alpha.** It runs on one Mac today. Commands, files and formats change without
> notice. You can try it with [Getting started](docs/user/getting-started.md), but do not depend on
> it yet.

## The plan

1. **Building blocks** for a software factory. The ones listed below exist today and are still
   changing.
2. **A guide on setup.** [Getting started](docs/user/getting-started.md) takes you to a first agent
   and a first spore, and the [user guides](docs/user/README.md) cover every other part.
3. **Example configurations** to get started: [`examples/first-fleet`](examples/first-fleet),
   [`examples/project-leads`](examples/project-leads), and [`examples/unattended`](examples/unattended).

From there you continue on your own: change the agents, the rules and the schedule until the factory
fits your work.

## The parts of the factory

Most of them are commands of one program, `slimemold`. Several stay off until you configure them.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/overview-dark.png">
  <img src="assets/overview-light.png" width="900" alt="Slime Mold in the centre with its parts: clock, launcher, triggers, jobs, watches, spores, GitHub poll, pacing, health and watchdog. It reads your definitions and starts, wakes and restarts your agents. Around it are the needed tools Callboard, Bellhop and Hooklinesinker and the optional tools Cadet, Ringleader, Stagedoor, Loadout, Lightbooth and Slimetrail.">
</picture>

**What keeps it running**

- **Clock:** looks every few minutes at what is due, then starts or restarts agents and runs jobs.
  `slimemold tick` shows what is due now.
- **Daemons:** the programs that run all the time. One is the clock service, `slimemold clock run`.
  The other is the [watchdog](watchdog/README.md), a separate program that checks each new version
  of Slime Mold and reports when the clock stops working. It also has a command to pause the
  factory.
- **Launchers:** start an agent on Claude Code, Codex, Pi or Antigravity, all through
  `slimemold launch` and one [configuration file](docs/user/configuration-files.md#launchertoml). You can also launch
  OpenCode by hand or [dispatch a spore](docs/user/spores-and-levels.md#opencode-spores).

**Who does the work**

- **Permanent agents:** each has a role and its own instructions, and can have a schedule. You
  describe them in files, and `slimemold sync` prepares them so that they can be started.
  You choose the roles, for example a lead for each project, or a monitor that watches the factory.
- **Spores:** short-lived workers. A spore is an agent session that gets one task with a written
  brief, does it, reports the result and exits. An agent asks for one with `slimemold dispatch`.
- **Levels:** how capable, and so how costly, a spore should be. You name the levels, for example
  `low`, `mid` and `high`, and list for each the models that can serve it. The agent that hands out
  a task picks the level, and Slime Mold picks among its models. It prefers the subscription (your
  paid plan with a model provider) that has the most room left.

**What starts work**

- **Jobs:** work that a fresh agent session does on a schedule or when a trigger fires, such as a weekly
  check. Each is a folder with a `job.toml` and a brief. `slimemold job list` shows them.
- **Triggers:** start a job when there is something to do: a command you supply reports new items,
  or another job has finished. They are set in `job.toml`.
- **Watches:** watchers that wait for one event, such as a merged pull request or a published
  release, then wake the agent that asked. `slimemold watch add` sets one up.
- **GitHub poll:** reads your repositories and tells the right agent about failed checks and pull
  requests that need attention. `slimemold poll` shows what it would say.

**What keeps it under control**

- **Pacing:** compares how much of each subscription is used with how much time is left, and holds
  back new work of normal priority when no suitable subscription has room. `slimemold pace` shows
  the figures.
- **Health and alerts:** `slimemold health` says whether the clock does its work. Alerts go to a
  chat room you choose.
- **Open work:** `slimemold work` lists what every agent has open, and what waits for you.

## The other tools of the factory

Slime Mold connects separate tools. Each has its own repository and works without Slime Mold, except
Lightbooth.

**Needed**

- An agent program, such as Claude Code or Codex.
- tmux, the terminal program in which agents and spores are started.
- [Bellhop](https://github.com/nielsmadan/bellhop) starts agents and delivers messages into their
  running sessions.
- [Callboard](https://github.com/nielsmadan/callboard) is where agents write to each other: chat,
  groups and mail.
- [Hooklinesinker](https://github.com/nielsmadan/hooklinesinker) reports which sessions are working,
  idle or waiting for approval. Slime Mold uses it to confirm that a spore has started.

**Optional**

- [Ringleader](https://github.com/nielsmadan/ringleader) reads session files and usage. Slime Mold
  takes its token and subscription figures from it, and uses it to copy a running session.
- [Stagedoor](https://github.com/nielsmadan/stagedoor) connects the factory to Telegram. Alerts go
  through it unless you name another sender.
- [Lightbooth](https://github.com/nielsmadan/lightbooth) shows the factory in a browser. It is built
  for Slime Mold and reads the output of its commands.

**Recommended, but Slime Mold does not depend on them**

- [Cadet](https://github.com/nielsmadan/cadet) keeps the tasks. Slime Mold reads tasks through a
  command you name, so another task list works too.
- [Slimetrail](https://github.com/nielsmadan/slimetrail) searches past agent sessions.
- [Loadout](https://github.com/nielsmadan/loadout) keeps the settings, skills and permissions of all
  agent programs in one source.

## Documentation

- [Getting started](docs/user/getting-started.md): from nothing to a first agent and a first spore
- [User guides](docs/user/README.md): all guides and reference pages
- [Commands](docs/user/commands.md): every command with its options, output and exit codes
- [Configuration files](docs/user/configuration-files.md): every configuration file and key
- [JSON output](docs/user/json-output.md): nested JSON fields and event shapes for programs
- [Documentation map](docs/overview.md): all other documents
- [Slime Mold diaries](https://nlsmdn.com/series/slimemold-diaries/): a blog series on how it is built
- [Changelog](CHANGELOG.md): what changed in each release

## Development

You need [uv](https://docs.astral.sh/uv/), [just](https://just.systems/),
[lefthook](https://lefthook.dev/) and Rust.

```sh
just setup   # install dependencies and git hooks
just check   # lint, types and tests
```

[AGENTS.md](AGENTS.md) describes the code layout, the conventions and what a push needs. To change
the picture above, edit `assets/source/make_diagram.py` and run `assets/source/render.sh assets`.

## License

[MIT](LICENSE). The fonts in `assets/source/fonts/` are under the SIL Open Font License 1.1.
