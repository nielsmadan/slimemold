# GitHub poll

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you have a `poll.toml` for one repository and one agent, you know the least
GitHub token rights it needs, and you have previewed what the poll would send without writing to
GitHub or messaging any agent. You also know what each notice looks like, how shared repositories
route pull requests through claims, and how to turn on reminders or quiet noisy checks. Nothing in
this page modifies your repositories or sends a message until you run `--apply` or enable the clock
service.

The first half is a short guide. Complete rules, keys, state files, delivery limits and rollback
notes are in [In full](#in-full) below.

1. [Set up `poll.toml`, the token, and preview without sending](#1-set-up-polltoml-the-token-and-preview-without-sending)
2. [What an agent is told and what it looks like](#2-what-an-agent-is-told-and-what-it-looks-like)
3. [Who is told: `lead`, `owners`, and claims](#3-who-is-told-lead-owners-and-claims)
4. [Reminders and making it quieter](#4-reminders-and-making-it-quieter)

**You need:**

- steps 1 to 6 of [Getting started](getting-started.md), with `~/first-fleet`, `slimemold` on your
  `PATH`, and `gardener` defined;
- for sending notices on a schedule (not needed for the preview in step 1): the recipient list
  installed from `rules/recipients.toml` (see
  [Schedules and the clock](schedules-and-the-clock.md#2-set-the-recipient-list)) and the clock
  service ([Schedules and the clock](schedules-and-the-clock.md#4-run-the-clock-as-a-service));
- a read-only GitHub token for the repositories you want to watch (see step 1).

If `~/.config/slimemold` belongs to a fleet you depend on rather than the Getting started example,
do not overwrite its `poll.toml`. Write a separate file and pass `--config /path/to/poll.toml` to
preview it safely.

> [!NOTE]
> The preview outputs and error messages on this page were tried on macOS with Slime Mold
> `0.6.2+c0f6eb8c0251` in an empty throwaway home, using stand-in GitHub answers (no real token, no
> write to GitHub, and no `stagedoor` alert sender on `PATH`). Message bodies were checked against
> the code in `src/slimemold/reviews/`. These parts were **not** run:
>
> - `slimemold poll` against the real GitHub API with a real token, and `slimemold poll --apply`
>   or `slimemold poll --as-clock --apply` against real Callboard and Bellhop;
> - `slimemold pr claim`, `slimemold pr park` and `slimemold pr unpark` inside a live agent session;
> - `slimemold pulls --json` on a populated `pulls.json` written by `poll --apply`;
> - `updates.toml` hourly reads, `reviewed-merges.toml` parsing, `commit_emails` checks, workflow
>   run checks over REST, and spore session-only delivery (`poll-workers.json`).

## 1. Set up `poll.toml`, the token, and preview without sending

The poll is off until `~/.config/slimemold/poll.toml` exists. Without it, you can run:

```sh
slimemold poll
```

```json
{"event": "poll", "status": "disabled", "at": 1798744195}
```

### Write the smallest `poll.toml`

Create `~/.config/slimemold/poll.toml` for one repository owned by `gardener` (you run this at your
terminal):

```toml
dev = "fleet-dev"
maintainer = "pat"
alerts_room = "alerts"

[repo."owner/garden"]
lead = "gardener"
review = "author"
```

- `dev` is the GitHub login your agents open pull requests as.
- `maintainer` is your own GitHub login (whose review requests and change requests matter).
- `alerts_room` is the room name used when a pull request waits for `maintainer`.
- `lead = "gardener"` sends findings for `owner/garden` to `gardener`.
- `review = "author"` means no second agent reviews `gardener`'s pull requests. Because of that,
  you do not need a `review` login or a `[reviewers]` table yet. (Without `review = "author"`, the
  default is `"steward"`, and `slimemold poll` refuses the file until `[reviewers]` names who may
  review `gardener`.)

### Create a read-only GitHub token

The poll never writes to GitHub. Give it a fine-grained personal access token (or GitHub App token)
with **read** access only, scoped to the repositories listed in `poll.toml`:

- **Metadata:** Read (required by GitHub)
- **Contents:** Read (default branch commit and ref)
- **Pull requests:** Read (open, merged and closed pull requests, reviews and review requests)
- **Checks:** Read (check runs and check suites, including `STARTUP_FAILURE` and tag-run filtering)
- **Commit statuses:** Read (legacy commit statuses on `statusCheckRollup`)
- **Actions:** Read (scheduled, manual and dynamic workflow runs over the REST API)

Supply the token through the environment variable `GH_TOKEN_<OWNER>` (the repository owner in
uppercase, non-alphanumeric characters replaced with `_`, for example `GH_TOKEN_OWNER`) or else
`GH_TOKEN`. Store it in your secret store or injector rather than in `poll.toml` (see
[Secrets](secrets.md)). Never print or commit the token.

### Preview without sending

Run `slimemold poll` at your terminal (without `--apply`). It sends no messages and does not modify
`poll.json`. With a stand-in GitHub response where PR #12 has failed checks, PR #13 has a conflict,
PR #14 has requested changes, and the default branch `main` is red, it prints one JSON line per
finding. Here is the first line (formatted for reading, with the 40-character commit SHA shortened):

```json
{
  "event": "poll",
  "status": "preview",
  "kind": "red",
  "repo": "owner/garden",
  "number": 12,
  "to": ["gardener"],
  "alert": null,
  "trigger": "poll:owner/garden#12:red:aaaa...",
  "at": 1798744231
}
```

The other three lines have the same shape:

- `conflict` for PR #13, to `gardener`
- `changes` for PR #14, to `gardener`
- `red-main` with `number: null`, to `gardener`

**If `slimemold poll` exits `1` with `no GitHub token for owner/garden: set GH_TOKEN_OWNER or GH_TOKEN`**
(in a JSON `status: "error"` line on stdout), supply one of those variables when running the command.

**If it exits `1` with `reviewers.gardener: expected the stewards who may review it, since ... has review = 'steward' (the default); or set review = 'author' there`**
(in a JSON error line on stderr), either add `review = "author"` under the repository table or add
`review` and `[reviewers]`.

When you are ready for the poll to remember findings and send Callboard DMs, run
`slimemold poll --apply` (or let the clock service run `slimemold poll --as-clock --apply`; see
[Schedules and the clock](schedules-and-the-clock.md#4-run-the-clock-as-a-service)). Install
`recipients.toml` from `rules/recipients.toml` first for `--as-clock` runs (and for the reminder
and task rules) — see
[Set the recipient list](schedules-and-the-clock.md#2-set-the-recipient-list). Do not write
`recipients.toml` by hand: a hand-written file gets in the way of `slimemold sync --rules-commit`.

## 2. What an agent is told and what it looks like

When `slimemold poll --apply` sends findings, it delivers Callboard direct messages from the clock:

- **Pull request findings** (`red`, `conflict`, `changes`, `approved`, `merged`, `review`, `commit-identity`,
  `unclaimed`) are grouped into one DM per agent per run (up to 15 lines; the rest follow on the
  next run):

  ```text
  From the clock, about pull requests:
  - owner/garden#12 has failed checks: https://github.com/owner/garden/pull/12
  - owner/garden#13 conflicts with its base branch: https://github.com/owner/garden/pull/13
  - owner/garden#14 has a review asking for changes: https://github.com/owner/garden/pull/14
  - owner/garden#15 was approved by the maintainer and no check is failing or pending; merge head eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee: https://github.com/owner/garden/pull/15
  - owner/garden#11 was merged: https://github.com/owner/garden/pull/11
  ```

- **A red default branch** (`red-main`) arrives as its own standalone DM, so the recipient can pass
  it straight to a spore:

  ```text
  From the clock. You can pass this message on unchanged.
  Repository: owner/garden
  Kind: red-main
  Link: https://github.com/owner/garden/commit/dddddddddddddddddddddddddddddddddddddddd
  Target branch: main
  Head commit: dddddddddddddddddddddddddddddddddddddddd
  Checks: https://github.com/owner/garden/commit/dddddddddddddddddddddddddddddddddddddddd/checks
  Task key: main-garden-dddddddddddd
  The default branch has failed checks. Single failing checks are not listed; the checks page has them.
  ```

Each finding fires once per event (and per recipient for `red` and `conflict`): `red` once per
head commit (delivered recipients are kept in `poll-told.json`), `conflict` each time a conflict
begins (delivered recipients are kept in `poll-told.json`), `changes` once per review, `approved`
once per approved head commit (delivered head SHAs are kept in `poll-approved.json`), `red-main`
once per failing commit, and `merged` once per merge.
The first `--apply` run with no saved `poll.json` remembers what is already true and sends nothing;
the preview leaves past merges out.

## 3. Who is told: `lead`, `owners`, and claims

Each repository in `poll.toml` names either one `lead` or a shared list of `owners`:

- **`lead = "gardener"`:** every pull request opened by `dev` in that repository belongs to
  `gardener`.
- **`owners = ["gardener", "seed-clerk"]`:** several agents share the repository (here `seed-clerk`
  is a second agent name; define it and add it to `rules/recipients.toml` before running `--apply`
  or `--as-clock`). Add `review` at the top level and a `[reviewers]` table when `review` is
  `"steward"` (the default):

  ```toml
  dev = "fleet-dev"
  review = "fleet-review"
  maintainer = "pat"
  alerts_room = "alerts"

  [reviewers]
  gardener = ["seed-clerk"]
  seed-clerk = ["gardener"]

  [repo."owner/garden"]
  owners = ["gardener", "seed-clerk"]
  ```

Because every agent opens pull requests as `dev`, a shared repository needs a **claim** to know who
opened a pull request. Until someone claims it, `slimemold poll` prints `unclaimed` with no
recipient (and holds `review`, `changes`, `approved`, `red`, `conflict` and `commit-identity` findings):

```json
{"event": "poll", "status": "preview", "kind": "unclaimed", "repo": "owner/garden", "number": 16, "to": [], "alert": null, "trigger": "poll:owner/garden#16:unclaimed:aaaa...", "at": 1798744271}
{"event": "poll", "status": "preview", "kind": "maintainer", "repo": "owner/garden", "number": 17, "to": [], "alert": "garden-pr-17-review", "trigger": "poll:owner/garden#17:maintainer:1", "at": 1798744271}
```

On the third run a pull request stays unclaimed, all `owners` receive one message telling them how
to claim it:

```text
From the clock, about pull requests:
- owner/garden#16 has no agent. If you opened it, run: slimemold pr claim https://github.com/owner/garden/pull/16
```

**The agent that opened the pull request** runs that command directly inside its own session (not
you from your shell):

```sh
slimemold pr claim https://github.com/owner/garden/pull/16
```

Slime Mold identifies the caller from its live Bellhop binding and writes the claim to `claims.json`
in the clock state directory. A claim routes findings; it approves nothing. In a repository with a
`lead`, a spore runs `slimemold pr claim <url>` (or `slimemold spore claim <url>`) to
link the pull request to its attempt; see [Spores and levels](spores-and-levels.md).

## 4. Reminders and making it quieter

Five optional settings keep standing work visible without flooding agents:

- **Remind about staying red (`red-reminders.toml`):** create
  `~/.config/slimemold/red-reminders.toml` beside `poll.toml`:

  ```toml
  remind_days = 3
  ```

  When a default branch, failing dependency update (`update-red`), or failing workflow
  (`workflow-red`) stays red for that many days without a new notice, the current `lead` or one
  owner gets one reminder DM:

  ```text
  From the clock (reminder): still red after 3 days or more:
  - owner/garden: default branch (main) — red since 2026-12-27 (4 days) — https://github.com/owner/garden/commit/dddddddddddddddddddddddddddddddddddddddd
  ```

- **Follow up on quiet pull requests (`stale-pulls.toml`):** create
  `~/.config/slimemold/stale-pulls.toml` beside `poll.toml` (it reads `pulls.json`, so previewing
  before `poll --apply` has run once prints `stale-pulls-error: ... no pull request list yet`):

  ```toml
  quiet_days = 3
  ```

  Open and draft pull requests untouched for 3 full days (and not waiting for `maintainer`) trigger
  a DM asking their agent to continue, park, or close them:

  ```text
  From the clock: this pull request has had no update for 3 days or more.
  - owner/garden#15: 5 days, waits for its merge: https://github.com/owner/garden/pull/15
  Do one of these: continue it, park it with a reason (slimemold pr park https://github.com/owner/garden/pull/15 --reason "<why it waits>"), or close it.
  ```

  **The pull request's agent** runs `slimemold pr park <url> --reason "<why>"` inside its own
  session to pause those nudges (and `slimemold pr unpark <url>` to resume them).

- **Say when a release is due (`releases.toml`):** create `~/.config/slimemold/releases.toml`
  beside `poll.toml`:

  ```toml
  commits = 10
  days = 14
  min_days_between = 1
  remind_days = 7
  repos = ["owner/garden"]
  ```

  Once the default branch has 10 commits that the newest release does not contain, or at least one
  and the release is 14 days old, the `lead` or one owner gets a DM. Slime Mold never releases
  anything itself:

  ```text
  From the clock: a release of owner/garden is due: 12 commits since the last one, v1.4.0, 4 days ago.
  ```

- **Ignore one noisy commit status:** add `ignored_status` under the repository table when an
  external service always posts a failing status unrelated to your code (both `context` and
  `description` must match verbatim):

  ```toml
  [repo."owner/garden"]
  lead = "gardener"
  ignored_status = { context = "acme-host", description = "Deployment was held" }
  ```

- **Ignore noisy scheduled/manual/dynamic workflows:** add `ignored_workflows` under the repository
  table with normalized workflow names or workflow file paths:

  ```toml
  [repo."owner/garden"]
  lead = "gardener"
  ignored_workflows = ["Nightly", ".github/workflows/experimental.yml"]
  ```

## Undo

Remove only the files you created for this guide. Existing files and saved state stay unless you
delete them yourself (you run this at your terminal):

```sh
rm -f ~/.config/slimemold/poll.toml ~/.config/slimemold/red-reminders.toml \
  ~/.config/slimemold/releases.toml ~/.config/slimemold/stale-pulls.toml
```

Removing `poll.toml` turns the poll off (`slimemold poll` prints `"status": "disabled"` again).
State files under `~/.local/state/slimemold/clock/` (`poll.json`, `poll-cancelled.json`,
`claims.json`, `pulls.json`, `releases.json`, `parked.json`, `poll-red-reminders.json`,
`poll-releases.json`, `poll-stale.json`,
`poll-workflows.json`, `poll-updates.json`, `poll-workers.json`, `poll-identity.json`,
`poll-approved.json`, `poll-told.json`) remain in place if you turn the poll back on later. Any
existing `reviewed-merges.json` left by an older build is left untouched.

## In full

### Related pages and sections not repeated here

- Idle spores and silent spores (`worker-idle`, `worker-silent`) are covered in
  [Spores and levels](spores-and-levels.md#2-when-a-spore-stalls-stays-quiet-or-has-to-be-dropped).
- Waiting tasks, ready tasks and stalled tasks (`task-pickup`, `ready-task`, `stalled-task`) are on
  [Tasks and open work](tasks-and-open-work.md).
- Daily digest layout is in
  [Alerts and the daily digest](alerts-and-the-daily-digest.md#3-get-one-summary-a-day).
- Clock service setup and `recipients.toml` are in
  [Schedules and the clock](schedules-and-the-clock.md).

### Commands and options

| Command | Who runs it | Options |
| --- | --- | --- |
| `slimemold poll` | you, or the clock service | `--as-clock`, `--apply`, `--config FILE`, `--state-dir DIR` |
| `slimemold pulls` | you, or a view | `--json` (always on), `--as-clock`, `--config FILE`, `--state-dir DIR` |
| `slimemold pr claim <url>` | the calling agent (or spore in a `lead` repo) | `--config FILE`, `--state-dir DIR` |
| `slimemold pr park <url> --reason TEXT` | the PR's agent (`lead` or claimant; never a spore) | none (reads `XDG_CONFIG_HOME` / `XDG_STATE_HOME` defaults) |
| `slimemold pr unpark <url>` | the PR's agent (`lead` or claimant; never a spore) | none (reads `XDG_CONFIG_HOME` / `XDG_STATE_HOME` defaults) |

### `poll.toml` keys

Top-level keys:

| Key | Needed | Meaning |
| --- | --- | --- |
| `dev` | yes | GitHub login agents open pull requests as |
| `review` | when any repo uses `review = "steward"` | GitHub login agents review as |
| `maintainer` | yes | GitHub login whose review protected changes wait for |
| `alerts_room` | yes | Room name for alerts sent to `maintainer` |
| `maintainer_notices` | no | Boolean (default `true`); set `false` to stop sending `maintainer` notices to `alerts_room` while still remembering handled PRs (older builds refuse `poll.toml` as an unknown key on rollback) |
| `commit_emails` | no | Non-empty list of distinct expected Git commit e-mails (case-insensitive) |
| `[reviewers]` | when any repo uses `review = "steward"` | Table mapping each agent name to other agents allowed to review its PRs (cannot be empty or include itself) |

Per-repository keys under `[repo."owner/name"]`:

| Key | Needed | Default | Meaning |
| --- | --- | --- | --- |
| `lead` | one of `lead` or `owners` | — | Single agent that owns the repository's pull requests |
| `owners` | one of `lead` or `owners` | — | List of distinct agents that share the repository |
| `review` | no | `"steward"` | `"steward"` (agent from `[reviewers]` reviews), `"maintainer"` (only `maintainer` reviews), or `"author"` (no agent review; `maintainer` still told when requested once checks pass; author still hears requested changes) |
| `requested` | no (only with `review = "steward"`) | `"after"` | `"after"` (agent reviews first, then `maintainer`) or `"alone"` (`maintainer` only once checks pass) |
| `merged` | no | `[]` | Extra agents told about every merge besides the PR's own agent |
| `ignored_status` | no | off | `{ context = "...", description = "..." }` — exact match for one commit status to leave out |
| `ignored_workflows` | no | `[]` | Distinct workflow normalized names or workflow file paths to leave out |

Two repositories may not share the same short name under different owners (`alert keys would collide`).
Unknown keys refuse the entire `poll.toml`. In a `steward` repository, `requested = "after"`
(default) asks an agent review before notifying `maintainer`, while `requested = "alone"` asks no
agent and notifies `maintainer` once checks pass. Under `review = "author"`, it behaves like
`requested = "alone"` for `maintainer`, so remove any `requested` line from that repository.

### Every finding `kind`

Pull request findings cover changes opened by `dev` and, with `updates.toml`, configured bot
updates. One line of JSON is printed per finding (`kind`, `repo`, `number`, `to`, `alert`,
`trigger`).

| `kind` | When | Once per | To |
| --- | --- | --- | --- |
| `review` | `steward` repo: open, non-draft, checks not failed, no approval or change request from `review` on head | head commit | one allowed reviewer in rotation (same one for later commits) |
| `changes` | `review` or `maintainer` asked for changes on head | review | the PR's agent |
| `approved` | open, non-draft PR; `review` is not `"maintainer"`; no agent review due (`review_due`) and no changes requested on head (`changes_on_head`); `maintainer`'s latest review approves head and is not re-requested; checks passed or absent; `MERGEABLE`; auto-merge off | head commit | the PR's agent |
| `maintainer` | open, non-draft PR; `maintainer` is requested, reviewed/commented before, or reviews everything in this repo; checks passed or absent; not `CONFLICTING` (nor `UNKNOWN` after a remembered conflict); agent approval on head if `steward` + `after`; last review not on head unless requested again | head commit, and each new request | `alerts_room`, key `<name>-pr-<number>-review` (later rounds `-<round>`) |
| `red` | head commit's checks failed | head commit and recipient | the PR's agent |
| `conflict` | GitHub reports a conflict with the base branch | each time one begins, and per recipient | the PR's agent |
| `commit-identity` | `commit_emails` is set and an open PR by `dev` has a commit (in last 100 read) whose author or committer is not in `commit_emails`, not `maintainer`, not a bot and not `committedViaWeb` | foreign commit | the PR's agent |
| `red-main` | default branch head commit has failed checks | commit | `lead`, else PR author agent, else one owner chosen deterministically from commit and owner names (stays the same unless removed from config) |
| `workflow-red` | newest finished decisive default-branch run of a `schedule`, `workflow_dispatch` or `dynamic` workflow failed (`failure`, `timed_out`, `startup_failure`) within 40 days | failing streak and workflow | `lead` or one owner (grouped into one DM per recipient) |
| `red-reminder` | default branch, dependency update or workflow stayed red for `remind_days` without a new notice (`red-reminders.toml`) | `remind_days` from last notice (or first sighting) | current `lead` or owner (one DM per recipient) |
| `release-due` | `commits` commits since the newest release, or one and the release is `days` old (`releases.toml`) | release, then every `remind_days` | `lead`, else one owner chosen as for `red-main` (one DM per recipient) |
| `update-red` | configured bot's open, non-draft update has failed checks (`updates.toml`, `notify = true`) | head commit | `lead` or one owner |
| `update-stuck` | configured bot's open, non-draft update passed checks, has auto-merge on, and opened >= 24 hours ago (`updates.toml`, `notify = true`) | head commit | `lead` or one owner |
| `task-pickup` | waiting task listed by `tasks.toml` | task UID and recipient until removed | area recipient or triage (see [Tasks and open work](tasks-and-open-work.md)) |
| `worker-idle` / `worker-silent` | idle or silent live spore (`worker-idle.toml`) | idle/silent period | dispatching agent (see [Spores and levels](spores-and-levels.md#2-when-a-spore-stalls-stays-quiet-or-has-to-be-dropped)) |
| `stale` | PR untouched for `quiet_days`, unparked, not waiting for `maintainer` (`stale-pulls.toml`) | last update and agent, then every `quiet_days` | PR's agent (one DM per agent) |
| `no-reviewer` | review wanted but `[reviewers]` has no entry for the PR's agent | every run | nobody |
| `unclaimed` | PR in `owners` repo has no known agent | 3rd run (DM to all `owners`) | nobody until claimed (unless a retired claim routes PR findings) |

### Preview, claims and merges

- **Claims:** `slimemold pr claim` finds the caller from the single live Bellhop binding among its
  parent processes; no flag or variable can name another agent. Refused if another agent or another
  agent's dispatched attempt holds it, if the repository is not in `poll.toml`, or if `claims.json`
  or an existing `dispatch.sqlite3` is unreadable (an unreadable `claims.json` also stops `poll`).
- **GitHub review withdrawal:** GitHub withdraws a review request as soon as `maintainer` reviews or
  comments. The PR stays theirs from then on; under `alone` it never falls back to an agent review.
- **Preview state:** reads `poll.json` without changing it. Uses saved agent, selected reviewer,
  maintainer involvement and turn counters for unseen PRs (in repository order). Everything else
  prints as on a first run, even if already sent.
- **Merges:** told once to the PR's agent and `merged` agents; preview leaves past merges out.
  After a long gap the poll pages back up to about 1,000 merges or until time runs out; if it does
  not reach the last remembered merge, no merge is reported and the cursor is kept for the next run.
- **Free-form text:** titles and other GitHub text stay out of ordinary findings (except
  `commit-identity`, which includes the sanitized author/committer identity, capped at 80
  characters). Standalone messages (`red-main`, `update-red`, `update-stuck`) can include a
  validated target branch name.

### Workflow runs of a tag

GitHub attaches tag-push runs to the tagged commit's checks. To prevent a failed release tag from
turning the default branch or a PR red, the poll excludes runs started by pushing a tag (failed
releases are not reported by the poll). This requires reading check suites. If the token cannot read
check suites, tag runs cannot be told apart and the failure still counts. If the commit has 20+
check suites, a tag's workflow has over 50 check runs, or counts do not match GitHub's total, the
poll logs `status-unread` and the failure still counts.

### Commit identity check

Add `commit_emails = ["dev@example.com"]` at the top level of `poll.toml` to catch commits written
with a stray Git identity. The open-PR GraphQL query asks for the last 100 commits per open PR (up
to 50) without an extra query. Commits with `committedViaWeb`, authored/committed by `maintainer`,
or by dependency bots (`[bot]@users.noreply.github.com` or `bot@renovateapp.com`) are ignored.
Delivered commit SHAs are kept in `poll-identity.json`; PRs with over 100 commits log `commits-cut`.
Commit signatures are not checked. Remove `commit_emails` before rolling back to a build that does
not know the key.

### Leaving one commit status out

With `ignored_status = { context = "...", description = "..." }`, both strings must match exactly.
Where that status failed, the commit is judged on everything else: another failure/unknown state ->
failed; unfinished check or `push`/`pull_request` check suite -> still running; at least one check ->
passed; nothing at all -> no checks (`maintainer` is told like passed). Known limit: if only the
ignored status has registered on a new push before CI creates check runs, it reads as no checks or
passed.

If the extra query fails, is refused, lists fewer checks than GitHub counts, or the commit has 20+
check suites, affected commits stay failed and the poll logs `status-unread`. If the round ran out
of time before starting that query, checks count as unknown (like withheld checks, without storing a
fault or asking for a review) and the next round starts with that repository. Remove
`ignored_status` before rolling back to a build that does not know the key.

### Scheduled, manual and dynamic workflows

GitHub omits `schedule`, `workflow_dispatch` and `dynamic` (such as Dependabot update) runs from
`statusCheckRollup`. The poll queries GitHub's REST API separately per event on the default branch
(up to 100 runs per event): up to 3 repositories per `--apply` round (oldest checked first, at most
once per hour per repo, 15 s budget after other reads; unreached repos log `workflows-skipped`).
Preview reads every repository, 4 at a time, up to 60 s.

- `failure`, `timed_out` and `startup_failure` fail; `cancelled` and `skipped` neither start nor
  clear a streak; `success` and `neutral` end it.
- Dynamic runs strip only a trailing `- Update #<n>` suffix so ecosystems and `for <package>` runs
  keep separate streaks.
- Failures older than 40 days expire.
- A failed manual run is also cleared by a later successful tag-push run of the same workflow (up to
  100 successful push runs and 10 checks for distinct names).
- First look reports existing failures immediately (no baseline). State is in `poll-workflows.json`.
- HTTP 401, 403 (without rate-limit headers) or 404 logs `workflows-withheld` and fails once for
  that repository; rate limits (HTTP 429 or 403 with `X-RateLimit-Remaining: 0` or `Retry-After`)
  stop workflow reads for the rest of the round.
- Remove `ignored_workflows` before rolling back to a build without that key.

### Red reminders

`red-reminders.toml` beside `poll.toml` accepts one required key: `remind_days` (integer >= 1).
Without the file, reminders are off (stored receipts still settle).

- Covers `red-main`, `update-red` (when `updates.toml` has `notify = true`) and `workflow-red`,
  with no extra GitHub reads.
- Period counts from the last notice (or first sighting if never told, including baselined
  `red-main`). A new red commit sends its own first notice and resets the period while keeping the
  original red date. Never sent in the same round as the first notice, nor twice for one period.
- Unknown is not green: unreachable repos, withheld/unfinished checks, truncated open PR lists, or
  unreadable/withheld workflows keep the item and send no reminder.
- One Callboard DM per recipient per round, oldest first, up to 15 items.
- State is in `poll-red-reminders.json` under `red-reminders.lock`; an unreadable file fails the
  round with `red-reminders-error`. Older builds ignore all three files.

### Due releases

`releases.toml` beside `poll.toml` takes five keys, all required. Without the file nothing is
counted or sent (stored receipts still settle).

| Key | Meaning |
| --- | --- |
| `commits` | Integer >= 1. This many commits since the newest release make one due |
| `days` | Integer >= 1. So does one commit, once the newest release is this many full days old |
| `min_days_between` | Integer >= 1. No notice while the newest release is younger than this |
| `remind_days` | Integer >= 1. Days from one notice to the next if nothing was released |
| `repos` | Repositories it applies to, as `owner/name`. One that `poll.toml` does not watch is logged as `releases-unwatched` and skipped |

- **Counting:** commits on the default branch that the newest release's tag does not contain. The
  newest is the one published last, whatever its tag, so a repository that releases several parts
  (`go/v0.2.0`, `rust-v0.2.1`) counts from its newest release of any part. Pre-releases count as
  described under [Releases](#releases). A repository that never released is not due.
- **When:** at most one notice per release and `remind_days`. A new release ends it. It waits while
  the default branch's checks have failed, are unfinished or cannot be read; a repository without
  checks does not wait.
- **To:** the `lead`, or one owner chosen as for `red-main`, who then also gets the reminders. One
  Callboard DM per recipient and round, with a sentence for each repository, up to 15.
- **Cost:** one more GitHub query of 1 point per repository, only when the default branch or the
  newest release has changed and a notice is possible. A failed one is logged as
  `releases-uncounted`, sends nothing and is asked again in the next round. The preview has no stored
  releases, so it also asks for those of the listed repositories.
- State is in `poll-releases.json` under `releases.lock`; an unreadable file fails the round with
  `releases-due-error`. Older builds ignore all three files.

### Reviewed merge summaries

Create `reviewed-merges.toml` beside `poll.toml`:

```toml
maintainer_label = "Pat"
```

The poll reads up to the first 8 KiB of merged PR descriptions opened by `dev`, looking for an
opening `## Reviewed` heading, a blank line, and a first marked line (`✅` or `⚠️`) labelled
`**For Pat:**` beginning with literal `Yes` or `No`. A marked `**Look closer:**` line in that
same block (before the first blank line) must also begin with literal `Yes` or `No`. Example:

```markdown
## Reviewed

✅ **For Pat:** No — routine change\
✅ **What:** what changed and why it matters\
✅ **Why:** the reason for the change\
✅ **Code review:** who reviewed it and what they found\
✅ **QA:** what was checked\
✅ **Made by:** who wrote the change
```

The poll does not verify review history. If the heavier query fails for a reason other than an
unreachable GitHub, the poll falls back to the ordinary query if time remains. The parsed answers
appear in `pulls.json` (`slimemold pulls --json`). The poll no longer writes `reviewed-merges.json`,
and leaves any existing file on disk untouched.

### Pull request list

`slimemold pulls --json` prints the PRs `dev` opened per repository from `pulls.json` (written by
`poll --apply`; makes no GitHub calls). Exits `0` with JSON, `1` if poll is off or `pulls.json` is
missing/unreadable:

```json
{"schema_version": 1, "generated_at": 1766400000, "maintainer": "pat", "warnings": [],
 "repos": [{"repo": "owner/garden", "read_at": 1766399700, "complete": true, "history_since": 1765190400,
   "pulls": [{"number": 12, "url": "https://github.com/owner/garden/pull/12", "title": "Add notes",
     "state": "open", "agent": "gardener", "head": "<sha>", "checks": "passing", "conflict": false,
     "created_at": 1766300000, "updated_at": 1766390000, "closed_at": null, "closed_by": null,
     "closing_comment": null, "merged_at": null, "merged_by": null,
     "answers": {"maintainer": false, "look_closer": true},
     "maintainer_text": "No — routine", "look_closer_text": "Yes — the query",
     "waiting_for": {"kind": "reviewer", "who": "seed-clerk"}, "stale": false, "parked": null}]}]}
```

- `state` is `draft`, `open` (up to 50 most recently updated), `closed` (14 days, up to 30 most
  recently closed) or `merged` (14 days).
- `checks` is `passing`, `failing`, `running`, `none` or `unknown`; `conflict` is `true`, `false`
  or `null` (for closed/merged: `none` and `null`).
- `closing_comment` is cut to 300 characters; `closed_by` comes from the last five close/comment
  events.
- `answers`, `maintainer_text` and `look_closer_text` need `reviewed-merges.toml` (texts cut to 200
  characters).
- `history_since` marks how far back closed/merged rows are complete (up to 14 days).
- `complete` is `false` on failed/timed-out/cut reads or missing listing fields (retaining the last
  good read).
- Query fallback keeps findings working if GitHub refuses the heavier query (`listing-unread`,
  `pulls-error`). By GitHub's rate-limit formula the pull-list query costs 235 requests' worth
  instead of 204 (still 2 points per repository), and 3,321 nodes instead of 3,141. Control
  characters in text are replaced with spaces.

`waiting_for` matches the first case that holds:

| `kind` | `who` | When |
| --- | --- | --- |
| `nothing` | `null` | closed or merged |
| `maintainer` | `maintainer` | `maintainer` finding conditions hold |
| `checks` | the agent | checks failed (`red`) |
| `conflict` | the agent | conflict reported or remembered (`conflict`) |
| `author` | the agent | changes requested on head (`changes`) |
| `nobody` | `null` | no agent known (`unclaimed`) |
| `reviewer` | selected reviewer or `null` | agent review due (`review`, `no-reviewer`) |
| `checks` | `null` | checks still running or unknown |
| `merge` | the agent | non-draft, mergeable, no maintainer review outstanding |
| `author` | the agent | anything else (for example a green draft) |

### Releases

`slimemold poll --apply` also reads each repository's releases and keeps them in `releases.json`,
for the `Released` section of the
[daily digest](alerts-and-the-daily-digest.md#daily-digest-in-full). There is nothing to switch on.

- The pull-list query asks for the 20 newest releases. Drafts are left out; tags are kept as they
  are. A repository that has nothing but pre-releases among them is judged by those; as soon as it
  has one full release, only full ones count.
- Measured with GitHub's `rateLimit` field, the query costs 3 points per repository with and
  without the releases, and 8,341 nodes instead of 8,321.
- Each release keeps `published_at` and `seen_at`, the save that first had it. On the first look at
  a repository, `seen_at` is the publishing time, so older releases are not announced.
- An answer without releases is unknown, never "no release": the last good read stays, the round
  logs `releases-unread` with the repositories and goes on. If GitHub reports a fault in the
  releases alone, the poll asks once more without them, so findings and the pull request list stay
  whole.
- An unreadable `releases.json` logs `releases-error` and is rebuilt. Older builds ignore the file.

### Stale pull requests

`stale-pulls.toml` beside `poll.toml` takes one required key: `quiet_days` (integer >= 1). An open
or draft PR is **quiet** once `quiet_days` full days pass between its last GitHub update and the
poll's last read of that repository, and **stale** when quiet, unparked and not waiting for
`maintainer`.

- **Parking:** only the PR's agent (`lead` or standing claimant; never a spore) runs
  `slimemold pr park <url> --reason "<text>"` or `slimemold pr unpark <url>`. Reason is collapsed to
  one line and cut to 200 characters. Returns JSON with `status` (`parked`, `already-parked`,
  `unparked`, `not-parked`), `agent` and `parked`. No expiry; cleared when closed/merged, gone from
  a complete read, or repo leaves `poll.toml`. Stored in `parked.json`.
- **More than 50 open PRs:** the quietest are left out, never called stale, and cannot be parked
  anew; existing parkings are kept.
- **DM rules:** `slimemold poll --apply` sends one DM per agent with up to 15 stale PRs, oldest
  first (repeating every further `quiet_days` without update; update or new agent resets). Requires
  the recipient list; skips PRs on incomplete reads or with `unknown` checks. Retried on 2 more runs
  before failing on the 3rd. Tracked in `poll-stale.json` under `stale.lock` (1 MiB cap; unreadable
  fails with `stale-nudge-error`).
- **Rollback:** older builds ignore `stale-pulls.toml`, `parked.json`, `poll-stale.json` and
  `stale.lock`, but refuse a definitions commit or manifest containing `rules/stale-pulls.toml`
  (see [Updating and rolling back](updating-and-rolling-back.md#4-before-going-back-over-several-versions)).

### Dependency updates

Create `updates.toml` beside `poll.toml`:

```toml
bots = ["dependabot"]
protected = [".github/workflows/"]
notify = true
```

- `bots`: logins whose PRs count.
- `protected`: path prefixes belonging to `maintainer` (default `[".github/workflows/"]`).
- `notify` (optional, default `false`): enables `update-red` and `update-stuck` standalone DMs. An
  update reported red on a head commit is not reported stuck on that head. First observation can
  send immediately.
- Preview prints `kind: "update"` lines for non-draft bot PRs with no checks (`no checks`, even if
  auto-merge is on) or with passing checks that will not auto-merge (`maintainer path`, `major`,
  `no auto-merge`), plus `incomplete: true` when files or review requests were cut off.
- `poll --apply` reads updates for at most one repo per run (read >= 1 hour ago), storing
  `updates.json` and `poll-updates.json`. Failures reading `updates.toml`, `updates.json` or hourly
  updates log `updates-unread` without stopping ordinary findings. An unreadable `poll-updates.json`
  emits `update-notices-error` and fails the run after the ordinary round. Removing `updates.toml`
  removes `updates.json`.

### Sending, tokens, limits and delivery

- **Token lookup:** `GH_TOKEN_<OWNER>` (owner uppercased, non-alnum as `_`) or else `GH_TOKEN`.
  Never printed; errors name only the variable.
- **Concurrency and budgets:** up to 4 repos read in parallel, judged in turn order. 45 s budget to
  start new read queries (each request 0.5–10 s); unstarted repos log `skipped` and lead the next
  round. 60 s shared for receipt checks and sending (first half receipts, then sends, then
  remaining receipts). External scheduler needs its own hard deadline.
- **Query size:** 50 most recently updated open PRs, 20 review requests and 20 latest reviews per
  PR. Overflow prints `incomplete` (`more_open` or `unread`, omitting findings for `unread` PRs).
- **Check suites and cancelled checks:** a `STARTUP_FAILURE` suite on `push` or `pull_request` (not
  tag pushes, and not other triggers such as `pull_request_target`) counts as failed checks even
  with no check runs. A commit whose only unsuccessful
  checks are cancelled counts as running while a workflow runs and on the first poll after; a
  second poll still seeing it reports failed.
- **Withheld checks:** if GitHub returns `statusCheckRollup: null` with a `FORBIDDEN` error on that
  exact path, the commit gets `unknown` checks (no `red`, `red-main`, `maintainer`, `update-red`,
  `update-stuck`; `review` still proceeds). Logs `checks-withheld`, faults once in `poll.json`, and
  preview exits `1` every time.
- **Errors and unreachable:** missing/bad token, refused query, GraphQL errors (other than the two
  allowed check withholdings and optional missing PR `body` fields), missing fields, wrong commit
  SHA or unknown state logs `error` and exits `1`. Unreachable / cut / > 16 MiB body logs
  `unreachable` (does not fail; alerts room after 1 hour).
- **Memory and ordering:** `poll.json` remembers reported and waiting notices. Message is sent
  first, remembered second (a crash between can repeat one DM, never lose one). Unreadable
  `poll.json` stops the run.
- **Still-true check:** queued findings are rechecked before send; withdrawn if fixed, changed or
  removed from config. New `lead` receives open conflicts/failures on the next run (not old merges).
- **Retries and receipts:** failed sends retry twice more, then drop and fail the run on the 3rd
  try. Excluded recipients (`recipients.toml`) count as failures. Stored Callboard DMs are never
  re-sent; receipts are checked until handed/read/held. Nothing is sent while paused, during
  `slimemold restart`, or near a scheduled restart.
- **History:** each sent finding logs a row with its `trigger` ID for `slimemold trace <trigger>`
  (you run this at your terminal; see
  [Health, history and the watchdog](health-history-and-the-watchdog.md#2-what-happened)).

### A spore's own pull request

In a watched repository, author findings (`changes`, `red`, `conflict`, `commit-identity`) are
checked against the dispatch store. For Pi and Codex spores, the clock can send
`bellhop send --session-only` straight to the live session (Claude and Antigravity findings go to
the lead/claimant instead). All must hold in the same run:

- exactly one open (neither dropped nor finished) claiming attempt, dispatched by the repo `lead`
  or the claiming owner, verified ready;
- all pinned launch processes still alive with matching start times and parents;
- unique Callboard handle route matching `hooklinesinker sessions`, no colliding agent in
  `bellhop agents --read-only`, and
  `bellhop sessions --read-only --session <id>` shows it reachable and unbound on its own transport;
- dispatch store and Callboard route unchanged; not paused; within the spore share (1/4 of the 60 s
  send budget, 5 s per command).

Ledger and keys live in `poll-workers.json` (an entry goes when its finding leaves the queue, and
the file goes with the last entry).

| Bellhop says | The finding |
| --- | --- |
| `sent` or `confirmed`, to that exact session and under that key | delivered (`sent` row with `worker` handle and `key` for `slimemold trace`) |
| `sent` with detail `outcome unknown` | goes to the lead |
| `pending` or `sending` | waits without counting (`worker-waiting`); later runs poll `bellhop status <id>` and never resend |
| `failed` or other state, mismatched target/key, or conflicting key warning | goes to the lead |
| usage error (such as Bellhop without `--session-only`) | goes to the lead |
| other error with nothing stored, or no answer | counts as a doubt |

- **Immediate lead fallback (`worker-to-lead`):** another lead dispatched the holder, Claude or
  Antigravity runtime, dropped/finished attempt, exited pinned process, missing claim or another
  attempt holding the PR while Bellhop holds the message, or Bellhop no longer knows a held message.
- **Deferred doubts (`worker-deferred`):** any other doubt (including unreadable dispatch store or
  failed check) waits for the next run; the third doubt sends to the lead as `worker-to-lead`.
- **Ledger errors:** an unreadable `poll-workers.json` starts empty (`worker-ledger-unread`, so a
  finding may be offered once more or sent again under a new key). If the key cannot be saved, the
  finding goes to the lead unsent; an unwritable file at the end fails the run as
  `worker-ledger-unwritten`.
- **Limits:** both the lead and the spore may hear if the lead is told while Bellhop still holds
  the message or the holder exits around the push; a finding delivered to a spore that later ends
  without acting is not handed back to the lead; a finding withdrawn while Bellhop held its message
  can still reach the spore.

## Where to go next

- [Tasks and open work](tasks-and-open-work.md): see what every agent has open, connect your own
  task list, and notify agents about waiting, ready and stalled tasks.
- [Schedules and the clock](schedules-and-the-clock.md): install `recipients.toml` and run the
  clock service.
- [Spores and levels](spores-and-levels.md): idle/silent spores, spore claims, and the
  [Project leads](../../examples/project-leads) example with `poll.toml`.
- [Sandboxes and private projects](sandboxes-and-private-projects.md): limit what a spore can touch.
- [Secrets](secrets.md): supply `GH_TOKEN` safely through an injector.
- [Alerts and the daily digest](alerts-and-the-daily-digest.md): alerts and daily digest summaries.
- [Health, history and the watchdog](health-history-and-the-watchdog.md): read logs and trace
  triggers.
- [All guides](README.md): the complete list of user guides.
