# Changelog

User-facing changes to slimemold. While it is on `0.x`, a minor release may break things.

`curtains` writes each release's section from its commit messages when the release is cut.
Don't edit this file by hand or add an `Unreleased` section; `curtains` refuses to release while
one is present.

## 0.5.0 - 2026-12-22

### Features

- Start the fleet again after a shutdown the pause marker asked for (#105)
- Monitor sustained resource use and follow orphaned workloads (#108)
- Tell a spore about its own pull request (#107)
- Support spore pull requests in shared repositories
- Preview clock failure diagnosis
- Dispatch and close Pi spores (#113)
- Wait for spore startup (#116)
- Retire unfinished Codex spores (#115)
- End a session that does not exit during a shutdown (#76)
- Retire unfinished Pi spores (#124)
- Dispatch and close Claude spores (#125)
- Retire unfinished Claude spores (#130)
- Start an idle agent once a day with a wake time (#129)
- Notify dispatchers about idle workers (#133)
- Notify agents about waiting tasks (#138)
- Read daily digest sections from task lists (#139)
- Install clock rules from a pinned definitions commit (#140)
- Install poll, updates and resources rules from the definitions commit (#142)
- Start an agent that is not running when attaching to it (#141)
- Pick the session to attach to from a list that narrows as you type (#147)
- List the fleet's pull requests and what each waits for (#148)
- Say when a pull request waits only for its merge (#149)

### Fixes

- Leave a Claude spore's pull request findings with its lead (#109)
- Verify pull requests before worker claims (#117)
- Hold a later restart while an earlier one is unfinished (#123)
- Hold a restart whose exit notice was never stored (#128)
- Hold watchdog verdicts when pause state is unknown (#126)
- Recover interrupted claims after retirement (#122)
- Accept a tmux pane listed once per linked window (#119)
- Say why a cycle record is unreadable before its path (#120)
- Reject overlapping sync outputs (#127)
- Count a workflow that cannot start as failed checks (#131)
- Count only a commit's own workflows that cannot start (#132)
- Leave an idle worker already notified out of the poll preview (#135)
- Send startup challenges to exact sessions (#137)
- Word the digest's first part as closed tasks, not finished work (#144)
- Clarify pending retirement status (#146)
- Keep reading a repository when GitHub withholds a commit's check state (#150)
- Isolate Python test environments (#152)

## 0.4.0 - 2026-12-19

### Features

- Tell one owner about a red default branch (#48)
- Show which repository a poll entry in the log is about (#49)
- Preview the dependency updates that wait for the maintainer (#53)
- List waiting dependency updates in the daily digest (#54)
- Start and recover a dispatch attempt (#55)
- Verify dispatch startup replies (#56)
- Record a finish receipt for a ready worker (#57)
- Verify process exit after a finish receipt (#58)
- Request graceful shutdown of a finished worker (#59)
- Expose dispatch attempts for health (#60)
- Recognize dispatched workers in leftover checks (#61)
- Expose dispatch start and readiness evidence (#62)
- Record the readiness deadline before starting a worker (#67)
- Alert on sustained gaps in leftover coverage (#68)
- Recognize Claude spore attempts (#70)
- Launch Claude spores through the fleet launcher (#71)
- Show what still runs and is unsaved before a shutdown (#72)
- Ask every fleet session to save and exit before a shutdown (#73)
- Start the fleet again from the shutdown's record (#75)
- Let spores answer their startup check (#79)
- Let a repository's authors review their own pull requests (#80)
- Record drop decisions for dispatched attempts (#81)
- Report completion of a dropped task (#82)
- Let a dispatched attempt claim the pull requests of its task (#83)
- Let a dispatched worker claim its pull request with pr claim (#84)
- Close a finished Codex spore gracefully (#85)
- Show unmanaged sessions in terminal commands (#91)
- Advance worker startup from its dispatch receipt (#93)
- Add the Codex dispatch process spawner (#95)
- Start a Codex spore from its dispatch receipt (#97)
- Close a finished Codex spore (#98)
- Finish diagnosis tasks against lead-checked findings (#99)
- Observe merged pull requests for a spore (#100)
- Record verified merges for an accepted spore task (#101)
- Report a spore task finished by merged pull requests (#102)
- Show each spore attempt's lead and claimed pull requests in the dispatch snapshot (#103)
- Shut the fleet down when the pause marker asks for it (#96)

### Fixes

- Start the Claude adapter without resolving a host name (#47)
- Acquire the finish commit lock before recording a receipt (#63)
- Reconcile failed dispatch starts (#64)
- Name the reviewer already asked in the poll preview (#66)
- Tell the person starting the fleet to run it alone (#77)
- Prune expired launch records (#86)
- Keep a shutdown's verdict when the session store or the process list cannot be read (#87)
- Attach unmanaged sessions by Callboard handle (#88)
- Attach unmanaged sessions opened over SSH (#89)
- Tell each worker its assigned Callboard handle (#90)
- Keep paused dispatch requests retryable (#92)
- Stop cycle status counting a binding whose process has ended as a running session (#94)
- Show verified spore task names in sessions (#104)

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
