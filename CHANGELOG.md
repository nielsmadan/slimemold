# Changelog

User-facing changes to slimemold. While it is on `0.x`, a minor release may break things.

`curtains` writes each release's section from its commit messages when the release is cut.
Don't edit this file by hand or add an `Unreleased` section; `curtains` refuses to release while
one is present.

## 0.6.2 - 2026-12-30

### Features

- Wake silent dispatched workers and notify leads (#372)
- Wake permanent agents that stopped at a limit or an error (#373)
- Give side sessions and forks short numbered names (#354)
- Report unexpected commit identities in GitHub poll (#359)
- Report subscription surplus in pace and daily digest (#367)
- Support {session_dir} placeholder in spore sandbox commands (#370)
- Add self-installer and offline rollback for Slime Mold versions
- Add OpenCode harness support to managed launcher (#378)
- Add after_job downstream batching trigger (#379)
- Count one-shot Pratfall runs for the session that started them (#385)
- Show pushes that wait for the maintainer in slimemold work (#384)
- Add slimemold-fleet, the administrator's command to stop and start the fleet (#374)
- Add Codex trusted_clone_roots handling to managed launcher (#382)
- Record side sessions and forks in sessions --recorded (#362)
- Report free and available disk space and gate builds on it (#388)
- End idle side sessions and forks from the clock (#363)
- Credit side sessions and forks to their agent in daily usage reports (#393)
- Add models and models refresh commands (#390)

### Fixes

- Wait for non-empty pid files before parsing in tests (#371)
- Name the reason when a sandboxed worker's start fails at once (#365)
- Let an Antigravity worker claim a pull request its lead claimed first (#369)
- Read the dispatch store while another command rolls back (#360)
- Harden Antigravity worker shutdown and exit verification (#358)
- Keep direct-collected waiting PRs when an older poll saves last (#366)
- Dismiss Antigravity quota dialog and end idle workers with Ctrl-D (#377)
- Verify installed versions statically without running installed code (#380)
- Keep a process without a command in the process list (#386)
- Remove a worker checkout that holds Curtaincall's record of passed checks (#361)
- Accept an Antigravity claim or finish reply after queued messages (#389)
- Format after_job triggers in plain-text job show output (#394)

## 0.6.1 - 2026-12-29

### Features

- Ask configured agents outside clock_recipients during manual cycle shutdown (#352)
- Remove closed sandboxed worker checkouts on clock tick (#348)
- Name pending Claude background tasks and wakeups from session reports (#347)
- Allow --force and --force-unseen to end unlisted configured agents asked by cycle shutdown (#353)

### Fixes

- Say how to retry a task when its dispatch key is taken (#349)
- Give the check before a session start 15 seconds on a busy machine (#351)
- Stop fork preflight process group after direct child exits (#343)
- Omit process names from resource wakes and ignore malformed optional details (#355)
- Recover unread messages when an Antigravity agent has one (#356)
- Prefer uv-managed Python to avoid macOS framework exec (#364)

## 0.6.0 - 2026-12-29

### Features

- Report rate-limited Claude turns in the digest
- Mark stale pull requests in the list and let their agent park one (#157)
- Add a work command that lists what every agent has open (#156)
- Ask agents about pull requests that nobody touches and name them in the daily digest (#158)
- Nudge owners of stalled tasks (#164)
- Include overdue stalled tasks in the daily digest (#165)
- Package the fleet launcher core (#160)
- Attach starts any configured agent (#170)
- Preserve origin terminal ownership across controller restarts
- Add isolated startup receipt replay (#169)
- Exercise private Antigravity attempt shutdown
- Verify configured Antigravity diagnosis attempts
- Ship the Antigravity worker launcher
- Recover unreached direct messages for stopped agents
- Claim and finish merged work for configured Antigravity workers
- Install tasks.toml from the definitions repository (#183)
- Install one digest.toml, task lists included, from the definitions repository (#184)
- Show a task's link in the open work list (#185)
- Add one Antigravity launcher entry that owns both private stages (#186)
- End idle Antigravity workers with spore close and spore retire (#188)
- Install the recipient list from the definitions repository (#190)
- Add APPROVAL.md as a prompt layer for every agent and worker (#194)
- Read a three-line reviewed block in merged pull requests (#195)
- Let the administrator's clock policy leave out the recipient list (#192)
- Leave a named commit status out of a repository's checks (#200)
- List everything that waits for the maintainer in work and the daily digest (#196)
- List every session Slime Mold started, ended ones included (#205)
- Copy fault alerts to named agents (#209)
- Start Claude, Codex, Pi and Antigravity with one launcher and one file (#208)
- Let root or the deploy account own the launcher file (#212)
- Restart one or all permanent agents now with slimemold restart (#206)
- Let a dispatched Pi worker join Callboard by itself (#214)
- Name an alternative provider per agent and hold those without one (#210)
- Record permanent Codex thread IDs while running (#217)
- Say what a pending spore close waits for and name a missing finish receipt (#221)
- Move agents to another provider and back with slimemold provider out and back (#222)
- Wake an agent on chosen weekdays (#223)
- Share the agents of a provider that is out among the others by model strength (#226)
- Start a forked Claude session in its own tmux pane with slimemold fork start (#227)
- Bring agents back by themselves when their provider's time is over (#229)
- Add self-exit support for permanent Antigravity sessions (#228)
- Attach to a copy of a running agent with slimemold attach NAME --fork (#231)
- Let Bellhop say why an agent whose provider is out cannot be started (#238)
- Send start notice when spore becomes ready (#240)
- Support permanent Antigravity agents at launch and sync (#225)
- Warn after a rules sync about agents that plain sync has not set up yet (#243)
- End sessions that do not answer with slimemold provider out --force (#242)
- Nudge idle Claude workers with a requested close (#245)
- Observe ended permanent Antigravity sessions and check home link in health (#248)
- Allow snoozing items waiting for the maintainer (#249)
- Tell a worker its model and effort when it starts (#251)
- Claim a pull request that has already merged (#252)
- Verify Claude Code automatically in attach --fork (#257)
- Keep daily digest closed-task and merge lists from building a backlog (#259)
- Remove the failure-preview command (#260)
- Retain Codex and Antigravity worker sessions at readiness
- Install work.toml from the definitions repository (#268)
- Start forked Pi sessions with slimemold fork start (#267)
- Support slimemold attach --fork for Pi agents and exclusion checks (#270)
- Record calling model on dispatch and list dispatches (#271)
- Start forked Codex sessions with slimemold fork start (#274)
- Support slimemold attach --fork for Codex agents (#275)
- Add daily token-usage producer and read-only report (#277)
- Show subscription pacing in the clock and work report (#280)
- Choose worker profiles by level at dispatch (#281)
- Notify agents of subscription pacing changes (#282)
- Move permanent agents with subscription pacing (#283)
- Sandbox selected workers in dedicated clones (#285)
- Keep the watchdog watching the clock after a deploy's health window (#278)
- Add slimemold standards command (#286)
- Name a permanent agent's session after the agent (#288)
- Allow daily restarts only when an agent is idle (#290)
- Include task plan fields and projects in work JSON (#291)
- Fall back to earlier sessions in attach --fork (#293)
- Add group and list-price cost to usage report (#295)
- Wake absent owners when their tasks are ready (#294)
- Add scheduled and triggered jobs (#297)
- Add --side option to attach for fresh side sessions (#303)
- Add waiting refresh and collect commands
- Add needs classification for waiting tasks (#308)
- Attach accepts a project name for its agent (#314)
- Serve waiting refresh requests (#315)
- Notify running owners when ready-task prerequisites clear (#307)
- Restrict training profiles by project (#316)
- Add built-in watches with one outcome notice
- Record trial answers on the waiting list
- Support monthly allowance windows in subscription pacing (#318)
- Notify on failing default-branch workflow runs
- Remind leads about red branches, updates and workflows
- Hold ready-task wakes when an absent owner's subscription is paced (#325)
- Read a pull request summary whatever lines it has (#327)
- Name the bot that opened a waiting pull request (#329)
- Run the clock as one supervised service (#331)
- Run one job per trigger item with at_once (#332)
- Support optional recheck_at for daily usage refresh (#338)
- Install waiting, reviewed-merges, leftover and worker-idle rules (#339)
- Let usage.toml map agents to display groups in the usage report (#340)
- Record machine-wide top memory processes under memory pressure (#345)

### Fixes

- Support Codex 0.179.0 lifecycle (#153)
- Recognize framework Python tool processes
- Stop telling the maintainer about pull requests in conflict (#155)
- Refuse unverified Codex adapter launches (#159)
- Close GitHub HTTP error responses (#166)
- Close private terminals after failed origin observation (#167)
- Observe startup after a failed initial tool (#174)
- Read bindings from Bellhop's next database version (#177)
- Say when an attach name has no running session (#181)
- Refuse claims on closed attempts and report a missing pull request (#182)
- Say when a worker check was refused because of a warning (#187)
- Restart an agent whose harness changed since its last session (#189)
- Say when HooklineSinker keeps a Codex worker from closing (#191)
- Restart an agent moved to Codex when its first start failed or something else started it (#204)
- Close an Antigravity worker whose empty input line shows a hint (#203)
- Send restart and shutdown notices into a running turn (#216)
- Accept a worker's startup, claim or finish reply that ends in a line break (#220)
- Count a fork as started only once its Claude has stayed for three seconds (#235)
- Keep waiting when start checks are unreadable past deadline (#230)
- Settle exited attempts and report finished leftovers (#232)
- Ask only sessions that are certain to run on a provider that is out (#237)
- Wait briefly before signalling Antigravity exit on Stop (#239)
- Keep waiting when Antigravity start checks are unreadable (#241)
- Make paths in the fleet's instructions work in Antigravity's home (#246)
- Do not report checks cancelled by a newer push as failed (#247)
- Expand ~ in config.toml against the account home under Antigravity (#250)
- Finish Antigravity workers with transcripts over 8 MiB (#253)
- Reset a damaged alerts.json and send one alert (#261)
- Attach to an unmanaged session while other agents send messages (#262)
- Let workers claim pull requests in their task’s repository (#263)
- Report unconfirmed Bellhop delivery in spore finish and claim (#266)
- Limit GitHub reply size (#269)
- Warn when slimemold work --as-clock cannot find or read the clock's LaunchAgent (#272)
- Wait for a private terminal that is not listening yet (#292)
- Validate ended session forks (#296)
- Retry daily usage reads with source gaps
- Clarify Antigravity startup replies
- Record live permanent Codex sessions (#301)
- Count a worker's punctual claim or finish reply when it is read late (#304)
- Stop reporting a failed release run of a tag as a red default branch (#305)
- Start sandboxed workers behind a secret injector that keeps running (#310)
- Show a running Antigravity worker as its spore in sessions (#313)
- Tell clock installers to turn off launchd's CPU and disk limits (#319)
- Give workflow run checks their own reading time in each poll (#322)
- Keep recording resource owners while an Antigravity session runs a workload (#326)
- Report too much list output correctly when the command has already exited (#328)
- Tell a new worker first to end its turn for the startup check (#330)
- Judge the place of the link by what is in it, not by its access time (#333)
- Correct two sentences in docs/launcher.md (#335)
- Do not report a commit as failed when the poll had no time to judge it (#336)
- Wait between retries when a file is being replaced (#337)
- Harden clock service locking, conflicts, output, and discovery (#334)
- Keep files that the clock's jobs create private (#341)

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
