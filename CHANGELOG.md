# Changelog

User-facing changes to slimemold. While it is on `0.x`, a minor release may break things.

`curtains` writes each release's section from its commit messages when the release is cut.
Don't edit this file by hand or add an `Unreleased` section; `curtains` refuses to release while
one is present.

## 0.3.0 - 2026-12-14

### Features

- Nudge an idle team of agents
- Timestamp clock and nudge events (#8)
- Record clock runs in an append-only store (#9)
- Record the phases of a restart (#10)
- Report clock job health from the run history (#11)
- Add a read-only self-check (#12)
- Guard service work with a pause marker (#13)
- Report the build commit in health and selfcheck (#14)
- Record how long each clock run took (#16)
- Page through clock history (#15)
- Give a sent nudge a trigger and its message ID (#19)
- Inspect clock triggers and their actions (#18)
- Identify sent nudges in trigger queries (#21)
- Prune run history older than 30 days (#20)
- Alert through stagedoor when a clock run fails (#22)
- Send a daily digest through stagedoor (#23)
- Add opt-in half-hour keepalive launches (#24)
- Record managed launch members (#27)
- Name the commit in the version of a build from main (#17)
- Report leftover sessions in health (#28)
- Let a Codex terminal launch skip hook review (#29)
- Preview what the fleet's pull requests call for (#30)
- Let an agent claim its pull request for the poll (#32)
- Alert on verified leftover sessions (#34)
- Remember what the poll found between runs (#35)
- Send what the poll finds from the clock (#36)
- Record waiting implementer requests (#37)
- Recover the same pre-launch attempt on retry (#38)
- Record the processes started for a task attempt (#40)
- Read clock settings from the installation (#43)
- List the fleet's sessions and attach to one (#45)

### Fixes

- Give a restarting session longer to exit (#6)
- Hold idle nudges on schedule errors (#7)
- Make the daily digest say what was finished, the plan and what comes next (#26)
- Read a launch record again when it is replaced mid-read (#31)
- Make watchdog rollback manual (#33)
- Find a session whose window is linked into another (#46)

## 0.2.0 - 2026-12-10

### Features

- Add deploy watchdog and kill switch
- Add caller-only steward self-exit

### Fixes

- Reduce CI dependence on macOS runners (#5)

## 0.1.0 - 2026-12-06

### Features

- Sync agent definitions to bellhop
- Schedule agent launches and restarts

### Fixes

- Reconcile scheduled restarts safely
