# Original native session handoff

The Antigravity startup handoff binds the first native root to a dispatch attempt and an independently observed CLI process. It does not by itself prove current liveness or a Callboard join. A Bellhop logical message ID, its delivery receipt and a keyed startup answer remain separate evidence.

## Configured startup

On Darwin, define a disposable Antigravity profile in `spores/profiles.toml`.

```toml
[native-diagnosis]
harness = "antigravity"
model = "gemini-3.6-flash-medium"
effort = "medium"
```

In the same `slimemold/config.toml` used by `spore start`, set `launcher_file` and add the
`antigravity_spore` table. An empty table enables these workers and uses the existing home.

```toml
[homes]
antigravity = "/path/to/private/harness/antigravity"

[antigravity_spore]
```

The home must already exist, be canonical, owned by the caller and have mode 0700. Prepare it
with the managed startup hook and the Antigravity spore settings. Use the same private state
and configuration roots for Slime Mold, Bellhop, Callboard and HooklineSinker.

At startup Slime Mold uses its own Python executable for the bootstrap and reads the running
interpreter's image from macOS. It finds `agy` on the launch PATH and follows symlinks to the
native image. The observer checks both images against the running process.

You can set any of these paths in `[antigravity_spore]`:

- `home` overrides `[homes].antigravity`.
- `bootstrap_python` selects a Python installation with Slime Mold. With this pin, the default
  `python_image` is the resolved bootstrap path. Set `python_image` if it execs another image.
- `native_entry` must resolve to the same executable as `agy` on the launch PATH. Set
  `native_image` for a script or an entry that execs another image.
- With `wrapper_dir`, Python runs the ack-capable `fleet-antigravity` wrapper. It must resolve
  to `launcher_source`, which defaults to `../fleet/launch` relative to the wrapper directory.
  For an unsandboxed wrapper, the observer looks up `agy` with `wrapper_dir` first on PATH.
  If the wrapper calls `slimemold.launch`, make sure its `path_first` and `path_last` select
  the same `agy`, or pin `native_image` to the final executable. See
  [Antigravity worker wrappers](launcher.md#antigravity-worker-wrappers).

An Antigravity profile selected for sandboxing uses the managed launcher in the installed runtime.
The observer still verifies the injected Python stage and the configured native image in the same
process. Set `python_image` to the image of the installed runtime's interpreter if it differs
from the configured bootstrap Python. The launcher passes `enableTerminalSandbox=false` through
Antigravity's `--settings` option for that worker so its tools run under the outer policy.
[Sandbox dispatched workers](launcher.md#sandbox-dispatched-workers)

From the dispatching lead's bound session, use `--profile` as below when the fleet has no
`spores/levels.toml`. For [dispatch by level](user/commands.md#dispatch) use `--level`
and give the level a single entry `google = "native-diagnosis"` for this profile.

```sh
slimemold dispatch --project example --task check-input --profile native-diagnosis --brief brief.md
slimemold spore start RECEIPT --wait
```

`spore start` reserves exactly one launch after start policy admits it. This uses the private terminal observer and the acknowledgment barrier below. Retrying with the same receipt uses the original deadline and reservation, even when launcher configuration went away. A lost native witness cannot be recovered from a later receipt alone. Once the root is bound, the controller sends a keyed check and verifies the warning-free Bellhop receipt and the exact native reply in the original root's transcript. The worker replies in plain text as instructed. Workers on Pi, Claude, Codex and [OpenCode](user/spores-and-levels.md#opencode-workers) run `spore answer`.

Once `spore start RECEIPT --wait` reports ready, Slime Mold sends the worker one keyed start notice through the same verified native session route, telling it to send its plan to its lead and begin with the brief, along with the model ID and reasoning effort stored when the attempt was started (omitted for older attempts that lack stored values). If `detail` says the worker was not told to begin, retrying `spore start` with the same receipt helps only if Bellhop, Callboard, or Hooklinesinker could not be reached or read; after a Bellhop rejection, the lead writes to the worker directly. Slime Mold also calls `hooklinesinker sessions retain <binding-id> --json` at `ready` (while the attempt has not ended) for that worker's verified Hooklinesinker binding so the idle record survives past 24 hours; if the call is refused, fails, is missing, times out, or runs against an older Hooklinesinker without `sessions retain`, the attempt stays `ready` (exit `0`), `detail` reports the reason, and retrying `spore start` with the same receipt safely tries again.

If `spore start --wait` reports a native observation timeout, retry with the same dispatch receipt. The retry checks the existing attempt; it does not relaunch the worker, extend its original deadline, or resend a startup check whose Bellhop message ID was saved.

When Callboard, Bellhop, or HooklineSinker cannot be relied on (warnings, problems, an error, or no answer), no failure is recorded even if the deadline has passed: without `--wait` `spore start` exits `1`, and `--wait` keeps retrying for a short grace window past the deadline before exiting `3` with a message naming what could not be read. In both cases the attempt stays `waiting`, so retry `spore start` with the same dispatch receipt once the service clears; a late reliable join or late delivery confirmation grants a short window to answer. A reliable mismatch or dead process past the deadline still fails immediately with exit `1`.

Before rolling back to a build that predates configured Antigravity startup, remove `[antigravity_spore]` from `slimemold/config.toml`. Older builds reject the section and cannot resume a configured Antigravity attempt.

## Configured diagnosis and exit

Run these commands from the original named dispatch lead's session after startup is ready:

```sh
slimemold spore finish --attempt "$attempt"
slimemold spore accept "$attempt" --diagnosed "$finding_id" "$result" "$source"
slimemold spore finish --attempt "$attempt"
slimemold spore close "$finish_receipt"
```

Poll `finish --attempt` until it shows a staged worker report. If the worker is [busy](#busy-workers), repeat the same command once it is idle. Check its findings independently before recording acceptance. Poll again to recover the finish receipt. A staged report does not expire while the lead checks it. An expired unanswered exchange can be replaced explicitly using `--retry OLD_CHALLENGE`. See [Observed finish](#observed-finish) for the receipt checks.

## Configured code task

A worker on this path does not run `slimemold spore claim` or `spore finish` itself. The dispatching lead runs each command from its own bound session, and the worker answers the controller's prompt in plain text. The prompt says what to reply, so the worker needs no extra role text. `slimemold spore start` comes first, as above.

1. The worker builds the change, opens its pull request and tells the lead.
2. Before the merge (or afterwards if the pull request was already merged), the lead records the claim. The command takes no URL.

   ```sh
   slimemold spore claim --attempt "$attempt"
   ```

   Repeat it until `state` is `claimed`. `waiting` means the reply or GitHub is not available yet. For a [busy](#busy-workers) worker, repeat the same command once it is idle. For `failed`, correct the reported cause and run `slimemold spore claim --attempt "$attempt" --retry CHALLENGE` with that result's `challenge`.
3. The lead and the independent reviewer accept the exact head, as for any code task. The worker merges that head with `gh pr merge --match-head-commit`. Slime Mold does not record the reviewed head.
4. After the merge, the lead accepts every claimed pull request. This reads each merge commit with the lead's `gh` login.

   ```sh
   slimemold spore accept "$attempt" --merged "$pull_url"
   ```

5. The lead asks for the worker's report, repeating until `state` is `finished`, then closes with the receipt.

   ```sh
   slimemold spore finish --attempt "$attempt"
   slimemold spore close "$finish_receipt"
   ```

### Busy workers

Before opening or replacing a claim or finish exchange, the command checks the original session's phase in HooklineSinker. If the worker is busy, the command returns JSON with `state: "busy"`, a reason and a null `challenge`, and exits with status 3. The reason includes the phase's last observation time when available. It saves no exchange and sends no prompt. If HooklineSinker cannot confirm the phase, the command warns on stderr and continues with the usual exchange and original-session checks. Polling an open exchange skips the activity check.

A missed Stop hook can leave HooklineSinker reporting `working` after the worker finishes a turn. If the worker is already idle, send it one message asking for a one-line reply to record a fresh Stop. Run the same command once the worker is idle.

Each exchange lasts 60 seconds. If the worker becomes busy after the activity check, the prompt can wait for delivery. Earlier queued messages also use up part of that time, and the reply to the prompt still counts. Every call takes one step, sending the prompt or reading the reply. A reply the worker's transcript dates before the deadline still counts when the next call comes later, as long as nothing else was said in that conversation since. An exchange without such a reply expires and can be replaced with `--retry`.

### Claim evidence

A pull request is recorded only when both of these hold.

- **The original conversation named it.** The controller sends a keyed challenge to the saved session and reads the next completed, tool-free reply after that exact input in the original root's transcript, one line of `CLAIM_REPORT <attempt> <challenge> {"pulls": [URL, ...]}` with up to 8 distinct URLs (opened or taken over by this attempt). It needs the confirmed receipt for that session and process generation and a fresh Callboard and HooklineSinker binding. Another running root on the PID, a changed session, a URL in user or tool text, a URL without the challenge and a URL from the lead all record nothing.
- **GitHub agrees.** The controller asks GitHub with the lead's poll token. Each pull request not yet recorded must be in the watched repository whose name matches the task's project, opened by the configured `dev` account no earlier than the observed native process birth (the start-time check is skipped for a pull request transferred from an eligible ended holder, while still running on any fresh pull request in the same report), and either open or merged (merely closed pull requests are refused). It must not belong to another agent or an ineligible attempt, and the claiming attempt must not be finished, dropped, retired or accepted.

GitHub cannot tell two pull requests from the `dev` account in the same repository apart. Which one belongs to this attempt rests on the worker's own statement, as it does for `spore claim` from the other harnesses. The first claim of a pull request wins while its holder is active, accepted, or finished without a verified drop. A successor attempt can take over a pull request from a previous holder that has no acceptance and either has a non-failed retirement request or a drop decision (with no finish, or a verified dropped finish matching that drop decision). Transfers delete and re-insert the row in `attempt_pulls` (so existing `BEFORE INSERT` acceptance and retirement triggers apply to the successor) and append to `attempt_pull_transfers`; on rollback to an earlier build, the earlier build sees the successor on `attempt_pulls` and reads prior drop, finish, and acceptance records cleanly (without showing the superseded holder's earlier claim).

A finished, dropped or retired attempt is never sent a claim prompt. A call that would send one for a finished or dropped attempt fails with `this attempt …; it cannot claim another pull request` and saves no new exchange, so after a refused `--retry` a plain `claim` still returns the earlier result. An accepted, unfinished attempt is still asked and then refused.

GitHub answers a number that has no pull request with `data.repository.pullRequest` null and one error of type `NOT_FOUND` at path `["repository", "pullRequest"]`. Only that answer fails the claim with `GitHub found no pull request <owner>/<repo>#<number>`, and `--retry` works at once. Any other incomplete answer, including a null pull request without that error and `NOT_FOUND` for the repository (which can mean the token cannot see it), leaves the report staged as `GitHub returned an incomplete answer; try again`.

The controller checks the whole set before it records any of it. A later exchange adds to the claims and never removes one, and a pull request already recorded stays claimed after it merges. A pull request that was already merged when claimed can still be claimed and accepted if all checks above hold, while a pull request that is closed without merging is refused (and a previously claimed pull request closed without merging still blocks merged acceptance, because acceptance needs every claim merged).

If GitHub is unreachable or `poll.toml` changed during the check, the report stays staged and the next plain `claim` checks it again without sending a message. In a repository with `owners`, an open pull request's claim is stored in `dispatch.sqlite3` and then in `claims.json`. If the command stops between the two, run it again: it checks GitHub and completes `claims.json` for pull requests still open, with or without the worker. A pull request that was already merged when claimed is stored only in `dispatch.sqlite3` and not written to `claims.json`, so the poll sends no notices about it unless the lead had claimed it there before; `slimemold pr claim` checks `dispatch.sqlite3` under the same lock and refuses a pull request held by another agent's ineligible attempt (allowing `claims.json` to be claimed after a transferable retired or dropped attempt without modifying `attempt_pulls` or `attempt_pull_transfers`).

### Transcript size

Claim and finish both read the original transcript and stop at 64 MiB. Past that limit neither exchange can complete and `--retry` does not help; the lead can only drop or retire the attempt. The longest worker transcripts seen so far were just under 4 MiB after one evening of work.

## Ending a configured worker

`slimemold spore close "$finish_receipt"` ends a finished worker. `slimemold spore retire "$attempt"` ends one without a finish and does not settle the task. Both send `Ctrl-D` twice into an idle worker's own terminal (each press in its own guarded tmux command, never sending Enter or text), then verify that the saved server, supervisor and native process generations are gone. Neither signals a process. Run the same command again to retry or to recover the result.

| Field | Meaning |
| --- | --- |
| `state` | `exited` once all three saved generations were seen gone, otherwise `pending`. |
| `submission` | `pending`: nothing was sent. `submitting`: a send was started and its result is unknown. `submitted`: tmux accepted the keys. |
| `queued` | `true` when `submission` is `submitted`. It stays `false` when a person ended the worker in its terminal. |
| `processes` | `live`, `gone` or `unverified` for each of the three generations. |
| `detail` | Why the request is still pending and what to do about it. |

A refusal before the first `Ctrl-D` leaves `submission` at `pending`, so the same command sends later. A refusal between the first and second `Ctrl-D` leaves `submission` at `submitting` and sends nothing further. The other exception is a refusal between the claim and the keys that cannot be saved because another process holds the store for more than five seconds: `submission` then stays `submitting`, and `detail` gives the refusal and says that nothing (or no `Ctrl-D`) was sent. If an error occurs after the exit was claimed or sent (for example, the calling lead changed or the store could not be updated), the command exits `1` with the error on stderr and still prints its JSON (`state: "pending"`, `submission`, `queued`, `processes` and `detail`) so the caller learns whether keys were sent. After `submitting` or `submitted` the command never sends again: if the worker stays open, press `Ctrl-D` twice in its terminal and run the command to verify the exit. A person can press `Ctrl-D` twice in its terminal at any time, whatever the state.

The worker's terminal is on its own tmux socket, `agy-<attempt>.tmux` in the Bellhop runtime directory (`BELLHOP_RUNTIME_DIR`, or `runtime_dir` in Bellhop's config, by default `/tmp/bellhop-<uid>`). To type into it, run `tmux -S <runtime directory>/agy-<attempt>.tmux attach`. Detach before running the command again, because an attached client blocks the send.

### When it sends

Both commands use the same evidence.

- **The worker is idle.** HooklineSinker lists the original conversation as the only running one on the saved PID and start time, with the transcript path of that conversation, and its last event is `Stop` with phase `idle` (Antigravity's `fullyIdle: true`). The transcript file has not been written since that `Stop`, and the `Stop` time is not in the future. The command checks this before it opens the terminal and again after reading the input line and confirming the calling lead, immediately before it claims the send.
- **The input line is empty.** The screen shows matching top and bottom rules around a bare `>`, with a visible cursor (`cursor_flag = 1`) directly behind the `>`, no quota-limit dialog body on screen, and no line starting with `Keyboard:` below the box. Nothing else below the closing rule is read, because a configured status line replaces the footer, may span several lines with arbitrary text, and changes by itself every minute. In `agy 1.6.2`, `Ctrl-D` deletes forward inside a draft (before the first character or before a line break), so this empty-box guard is what protects a draft before each press. The screen and prompt are captured and checked again after claiming the send, and tmux checks the visible cursor and its position again in the same command that sends each `Ctrl-D` press; before the second press, the command rechecks ownership, idleness and a fresh screen showing the same empty box in the same row with the exact same input-row bytes (colours included, catching grey text that appears between presses; if anything changes or the process ended, nothing further is sent and `submission` stays `submitting`). As the single dialog exception, if Antigravity's quota-limit dialog (`Antigravity CLI  quota limit reached` directly below an empty input box, `> Add AI credits` selected, `Not now` listed, `Keyboard: ↑/↓ Navigate  enter Select  esc Close`, and `cursor_flag = 0`) is open after ownership, idleness and the claim pass, the command sends `Escape` once under the same tmux guard plus the hidden cursor position, polls briefly for the empty input box to return, rechecks ownership, idleness and the prompt, and only then sends `Ctrl-D` twice; if refused before the first `Ctrl-D` (including a draft, a mismatched cursor or a dialog that stays open), no second `Escape` or `Ctrl-D` is sent, `submission` returns to `pending` so a retry works, and `detail` records when the quota dialog was closed. A busy worker shows the same empty line, so this protects a draft and open dialogs (in agy 1.6.2, modal dialogs hide and move the cursor; a hypothetical dialog that kept a visible cursor at column 2 inside matching `─` rules around a bare `>` could still match) and says nothing about idleness.
- **The terminal is the original one.** The socket, server, session, pane, process births and native image match the saved witness. No client is attached and the pane is not in copy mode. tmux checks the session, pane, client, mode and cursor again in the same command that types the keys.

The transcript check compares the file's modification time with `observedAt`, which has whole seconds, and does not read the file, so the 64 MiB limit does not apply. On agy 1.6.2 the last write came 33 to 189 ms before the `Stop` hook in 93 native turns (30 plain replies, 30 with a tool call and 33 failed model calls), so there is no extra margin.

### When it stays pending

| `detail` mentions | What helps |
| --- | --- |
| `HooklineSinker reports the worker as working` | Retry after the turn. A turn interrupted with Esc, a model that is unavailable or out of allowance, or a child conversation that reported early can leave it this way although nothing runs. Another completed turn settles it, or press `Ctrl-D` twice in its terminal. |
| `report cannot be relied on` | HooklineSinker recorded a problem on this machine in the last ten minutes, possibly from another agent, or its report has another format. `hooklinesinker sessions --json` lists the problems. Retry after ten minutes for recent problems. An unsupported protocol or missing problem list does not clear by itself, and `detail` says directly to press `Ctrl-D` twice in its terminal. |
| `the transcript check` | Retry after the turn. If it stays this way, press `Ctrl-D` twice in its terminal. |
| `the only one in the worker's process` | Another conversation was opened in the same terminal, or HooklineSinker lost the original. Retry; if it stays this way, press `Ctrl-D` twice in its terminal. |
| `never identified` | Startup failed before the conversation was bound. Press `Ctrl-D` twice in its terminal. |
| `holds a draft, a dialog is open, or the prompt is not recognized` | Clear the draft or close the open dialog and retry, or press `Ctrl-D` twice in its terminal. The command never clears a draft and dismisses only Antigravity's quota-limit dialog (with one guarded `Escape`), never any other dialog. |
| `sent Escape to close the quota dialog, but the dialog stayed open` | Close the dialog in the worker's terminal and retry, or press `Ctrl-D` twice in its terminal. `submission` returned to `pending`, so a retry can send again. |
| `a client is attached`, `copy mode` | Detach, or leave copy mode. |
| `another pane, window or session` | Close the extra pane, window or session. |
| `was replaced` | The saved terminal is gone or is another one. Nothing is sent to it. Retry; if it stays this way, press `Ctrl-D` twice in the worker's own terminal. |
| `process exited but its terminal has not` | Retry. If the terminal stays open, close it by hand. |
| `no original terminal is saved` | The start never recorded a terminal, so the command cannot verify an exit. Look for a leftover worker by hand. |
| `could not be read`, `could not be prepared`, `could not be verified`, `did not answer in time` | A check failed before anything was sent. Retry; if it stays this way, press `Ctrl-D` twice in its terminal. |

The evidence cannot show a turn that starts between the last check and the keys, a turn that starts in the same second as the `Stop` when its own hook was also lost, or a descendant process that was not saved. The send turns off the hook that deletes the terminal's socket, so a dead `agy-<attempt>.tmux` file stays in the Bellhop runtime directory. Its name is never used again.

The preceding build `b7e117a` reads the same records and verifies the exit, but sends nothing.

## Launcher inputs

Before launching, the dispatcher reserves the attempt and chooses these four per-invocation values:

| Variable | Value |
| --- | --- |
| `SLIMEMOLD_ATTEMPT_ID` | The 32 lowercase hex digits of the dispatch attempt ID. |
| `SLIMEMOLD_LAUNCH_ID` | The dispatcher-assigned launch ID, currently the full attempt token. |
| `SLIMEMOLD_LAUNCH_AGENT` | The assigned handle, matching the role file stem (`spore-<attempt_id>`). |
| `SLIMEMOLD_ORIGIN_FILE` | The exact absolute path `<dispatch state>/attempt-origins/<attempt_id>.json`. Its directory is private (0700). |

The installing launcher calls `fleet-antigravity MODEL EFFORT ROLE -- INITIAL_MESSAGE` with those four values. The wrapper must fail closed on partial or incoherent metadata, and carry the complete tuple into its private startup record before exec. A standalone wrapper invocation with none of the fields does not publish to dispatch state. The wrapper must not discover its attempt by searching a profile home. No change to how the wrapper injects its credentials is part of this interface.

## Producer receipt

After the wrapper validates the first self-root `SessionStart` against its initial marker and a committed local Hooklinesinker row, it publishes this UTF-8 JSON object at `SLIMEMOLD_ORIGIN_FILE`, **before** trying to claim the handle:

```json
{
  "schema_version": 1,
  "attempt_id": "6045fe13028a488e85859302e88e175a",
  "handle": "spore-6045fe13028a488e85859302e88e175a",
  "harness": "antigravity",
  "launch_id": "6045fe13028a488e85859302e88e175a",
  "process": {"pid": 845, "started_at": 1800000000},
  "native_session_id": "37eb86ad-5d06-423f-9ffa-33fc26925d64"
}
```

The process fields are positive integers (start time is Unix seconds); the native session is a canonical lowercase UUID. Write and `fsync` a 0600 temporary file in the same directory, call `os.link(temp_name, origin_path)` to publish the complete file without replacing an earlier one, then unlink the temporary name. Treat an existing destination as a refusal to publish again. Do not remove the receipt if Callboard refuses the claim. A first root without corroboration does not authorize either publication or a later claim for a different root.

## Dispatcher recovery

Configured startup passes `OriginObserver` as `FleetLauncher.observe_origin(argv, environment, deadline)`. Ordinary startup and direct readiness checks refuse an origin reservation before creating an exchange, launching, or consulting messaging services. Origin startup refuses attempts reserved for ordinary startup. The reservation records the transcript home.

### Ready/ack barrier

The observer passes `--require-origin-ack` between the role and `--`, and `SLIMEMOLD_ORIGIN_DEADLINE` as the original positive Unix deadline in decimal. The ack-enabled launcher publishes `<attempt>.ready.json` alongside the assigned receipt, then waits for `<attempt>.ack.json` before native exec. Both files are private 0600 regular files with the same v1 object: `schema_version`, `attempt_id`, `handle`, `harness`, `launch_id`, `deadline` (integer), `process` (`pid` and `started_at` integers), and `phase_nonce` (32 lowercase hex digits). Neither file is the native receipt or a source of process identity.

The observer finds the injected Python stage from the owned tmux pane and checks its executable, launcher, model, effort and role without matching the task text. It attaches a Darwin kqueue exec/exit watch and checks the ready process against that independently observed birth generation before echoing the record atomically without replacement. The watcher stays open through exec, including any in-place intermediate images, and requires the same birth generation, the owned pane and the independently supplied native executable before returning a process. It does not reattach after losing this evidence. Linux and other platforms are refused before spawning.

If the live observer starts a terminal but fails to obtain a generation, it makes one bounded cleanup attempt before returning. The observer checks the socket and the launch pane's process birth and parent. If observation failed before the first pane probe succeeded, cleanup uses the launch-time pane PID for that check within its own deadline; it does not extend the handoff deadline. The tmux server then checks its own PID and that the launch pane is its only pane before closing it. The controller does not signal a PID, and does not let a background waiter reap the original server before this check. It checks server exit and the witnessed pane process separately. If ownership or exit cannot be confirmed, it reports unverified cleanup to stderr. This can happen when the pane and server exit before the observer can witness the pane's birth. A confirmed exit does not establish that other processes descended from the pane exited. Failure cleanup disables the socket-removal hook so it cannot unlink at a path that might have been replaced during shutdown. A stale socket entry can remain in the runtime directory. Cleanup ends at handoff: a returned generation leaves the terminal running even if later persistence fails. An abruptly lost controller does not perform this cleanup.

A retry uses the same dispatch receipt and database. The launch key, original deadline and observed PID/start seconds survive restart. The live kernel attachment does not. After a durable native observation, a valid file at the assigned path can bind the original UUID exactly once. A missing file or clearly transient read error, such as interruption or descriptor exhaustion, waits for the next controller call within the original deadline. An invalid, conflicting, or unsafe file is refused. Other read errors finalize with an unreadable-record diagnostic, not a claim about the contents; losing the original launch witness before it is durable leaves the origin unknown even if a later record appears to match PID and seconds. A finalized failure rejects late evidence and a committed original survives expiry, process or conversation replacement, and an unsuccessful claim. No retry relaunches. This historical evidence is in an additive table: it is not a legacy process pin or a readiness exchange, and older snapshot readers still read the database.

### Terminal ownership after restart

The observer saves a terminal witness in the same transaction as the first observed native generation. The witness is tied to the origin reservation and records the socket path and device/inode, the server's PID and birth in microseconds, the session and pane IDs, the supervisor's PID and birth, and the native PID, parent, birth and executable image. Neither the producer receipt nor the ack can supply missing ownership evidence. A generation-only record from an older controller can still bind the historical UUID but cannot verify terminal ownership.

`origin_terminal.probe` compares the live terminal with that witness within a short budget of its own. A bound native UUID is not required: the question is whether the terminal still matches the observation, not which conversation is calling.

| Result | Meaning |
| --- | --- |
| `owned` | The reservation, socket, server generation, one-session/one-pane topology, original supervisor and native generation, parent and image matched during this probe. |
| `mismatch` | A checked identity or topology no longer matches, for example if the native process is still running but the socket is gone. |
| `native-exited` | A direct process lookup confirmed the pinned native PID is gone, including if it exited during the topology probe. This says nothing about the server, supervisor or other descendants. |
| `unverified` | The evidence was missing, incomplete, unreadable, or the check did not finish in budget. Failed process reads do not prove native exit. |

The result is a snapshot, not permission to close. Close and retire establish the caller and action authorization separately, reload the attempt witness, and check the socket, exact process births, parent relationships, image and topology again at the point of action. They then verify the pinned process generations independently; a vanished socket is not proof of process exit.

## Close and retire records

`spore close` requires the attempt's committed [origin finish receipt](#observed-finish); `spore retire` is for an attempt without one. Both check the dispatching lead, reuse the receipt on a retry and follow [Ending a configured worker](#ending-a-configured-worker).

The legacy close/exit records require `attempt_finishes`, which requires `attempt_readiness`. Origin recovery refuses a legacy readiness reservation even when it is marked failed. A synthetic readiness row would therefore break recovery on the preceding controller. Instead, the origin finish and shutdown controllers each write an additive table. Close checks the origin finish store directly. Retirement uses the existing per-harness retirement shape and write guards, with the origin reservation in place of legacy readiness. It does not record host acceptance just because tmux delivered keys. The dispatch database version is unchanged. The controller probes caller identity and process generations outside the dispatch writer, then checks the stored attempt and witness again before committing.

The controller uses a single bounded control connection to the recorded private socket, with a guarded attach to the original pane. It never reconnects to send input, signals a recorded PID, kills a pane, or falls back to a different server. This scopes the action to the original terminal, not to whichever conversation was bound when it first started. As with failed handoff cleanup, the action disables the socket-removal hook: checking an inode and then unlinking the path would race with path replacement. It explicitly enables exit on an empty server instead.

`Ctrl-D` is ordinary terminal input, not a native close RPC, and `submitted` does not mean that the app interpreted it. A screen read and hooks do not atomically establish native editor state. `exited` is true only after the server, supervisor and native generations were each directly observed gone (missing PID or different precise birth, including when another account reuses the PID). A missing or replaced socket, disappearance from HooklineSinker, a timeout, an unreadable process, and a matching birth with a different account owner are not exit evidence. Other descendants were not pinned and are not covered.

## Disposable QA

Run `timeout 90 uv run --locked pytest -q tests/spores/test_attempt_origin.py tests/spores/test_attempt_origin_shutdown.py tests/spores/test_managed_origin_exit.py tests/spores/test_origin_control.py tests/spores/test_origin_observer*.py tests/spores/test_origin_quota_dialog.py tests/spores/test_origin_terminal.py` for the consumer, barrier, lifecycle, restart ownership and failed-observation cleanup tests. No installed native CLI, sign-in or live hooks are needed. Exec continuity, native terminal ownership and handoff cleanup cases need Darwin; the unsupported-platform refusal has a separate test. The guarded-input regressions use a private tmux and a scripted prompt in both macOS and Linux tests. On Linux only the tests substitute procfs process reads; this does not add Linux native support.

For native QA, use a private 0700 synthetic home (short enough for a tmux socket), fake credential injection and provisioning, a local loopback model, the native CLI and its independently resolved image, and tmux 3.2 or newer. Create the home under a trusted parent and use a `PATH` of trusted tool directories. A synthetic home limits test state; it is not an OS sandbox. Keep the same `XDG_STATE_HOME` across calls and use a new home for each fault case. Never point native QA at a personal home, an installed fleet wrapper, or a live worker.

## Receipt checks

The controller stores a challenge and the first valid Bellhop ID in the additive `attempt_receipt_exchanges` table. It reads the original UUID, harness, independent PID/start seconds and deadline from the existing origin reservation and cannot extend the deadline.

In a Bellhop send or status envelope, receipt target kind, native UUID, harness and key must match the attempt. The first accepted send fixes the logical message ID even if the generation is absent. A confirmed receipt counts only with a matching generation from `message.target.process_generation`: positive integer PID, UTC RFC3339 start time, and exact match to the saved UTC second. All-zero fractional seconds match; any nonzero fraction differs, even beyond six digits. Explicit mismatches fail; warnings do not supply evidence. An explicitly null, known never-submitted `pending` row can later report its first pre-push pin for the same ID. This relies on the producer persisting that pin with the transcript boundary before transport. Missing pin in `sending` or a later state, omitted legacy pin, or loss of a previously captured pin cannot gain credit from a later receipt. A known-unwritten retry back to `pending` must retain the pin. Missing evidence cannot authorize readiness after the original deadline.

## Observed answer

The controller queries Callboard and Hooklinesinker, requiring the exact handle and the unique local running root at the saved native UUID and independently observed PID/start second. It opens only that root's canonical `transcript_full.jsonl` under the saved transcript home, which must be the path Hooklinesinker reports. It does not infer a root from the latest event or a process from the Bellhop receipt.

Bellhop's public send/status JSON does not expose its transcript cursor. Before sending, the controller commits its own cursor: canonical path, device/inode, length and SHA-256 of the entire newline-terminated prefix. It only accepts a stable regular file of at most 64 MiB. It commits the exact prompt and expected reply with the challenge; neither is regenerated on recovery.

The controller puts the answer on its own line at the end of the prompt (`STARTUP_ANSWER <challenge>`). An in-flight check uses its stored prompt and expected line, including the handle in checks created by earlier builds. The original turn can finish after the cursor: completed non-user rows and the observed native failed-tool record (`GENERIC` / `MODEL` / `ERROR`) can precede the startup input. Native `CANCELED` semantics are unverified and not accepted. The suffix must end with the only explicit user input, with the controller's Bellhop ID, sender and exact prompt, immediately followed by one completed model planner response whose entire content is that line. Tool calls within that exchange, including native `tool_calls` on a planner response, errors, echoes, partial rows and competing turns do not count.

A warning-free, confirmed status for the exact saved ID and target generation is required in the same step as the answer. The controller rechecks the live binding and transcript outside the dispatch write transaction. A short transaction then compares the saved origin, exchange and cursor and checks the original clock before recording readiness. If another controller changed the state, the observer returns that state instead of writing stale evidence. A confirmed receipt on its own remains waiting. Ready is a historical startup proof, not continued evidence of liveness.

If a verified model reply differs from the expected line, the controller records that it saw a wrong reply. At expiry, `spore start` reports `deadline-expired: incorrect startup reply` when it saved that evidence, and `deadline-expired` for a timeout without such evidence. Run `uv run --locked pytest tests/spores/test_managed_origin_start.py -q -k startup_answer_line_and_deadline_detail` from a checkout to exercise the exact, miscopied and silent cases with synthetic transcripts.

Run the synthetic matrix:

```sh
timeout 90 uv run --locked pytest -q tests/spores/test_attempt_observed.py tests/spores/test_attempt_receipt.py
```

If a controller dies before saving the send result, the next call uses the original cursor, exact message text and same Bellhop key to recover the stored receipt without a second push. Once the ID is durable, the controller only calls status for it. This relies on reusing the same Bellhop store and its idempotency contract. A valid ID returned just after the deadline is retained for diagnosis without crediting its delivery or answer. A missing or replaced transcript or changed prefix cannot establish an answer; the controller never moves the boundary forward. This is intentionally specific to the tested native transcript format. It is not authentication against a local writer who can forge the harness transcript or edit controller state. The startup exchange alone establishes neither settlement nor finish, exit, or production admission.

## Observed finish

`spore finish --attempt` requires the observed startup exchange, not legacy readiness. The dispatching lead starts a separate 60-second exchange. The controller pins another transcript boundary before sending one keyed Bellhop message to the saved session. The prompt asks the worker for `FINISH_REPORT <attempt> <challenge> <json>` on one line. It gives the format, not a finding, result, summary or decision. There is no input for a caller-supplied report. The controller reads the completed, tool-free reply after the exact Bellhop input in the original root's transcript, checks a warning-free confirmed receipt, and rechecks the binding and transcript outside the dispatch writer. Bellhop can append ``(bellhop: N more waiting; run `bellhop inbox`)`` on its own line when held mail is waiting. The controller accepts that exact positive-count trailer, not arbitrary extra text. Line breaks at the end of the worker's own startup, claim or finish reply are ignored; text after a line break is refused. A second running root on that PID, a changed session, or a replaced transcript does not authorize a finish. The live observations and database commit are not an atomic native operation.

The controller saves the first verified report and the transcript prefix through that reply, even if lead evidence has not arrived. It returns the staged report for the lead to inspect. The lead separately checks each diagnosis result and its source. `spore accept --diagnosed` records those findings for the same task and attempt; a dropped report instead requires the existing lead drop decision, and a merged or diagnosis report on a dropped attempt is refused with a message naming `slimemold spore retire <attempt>` to end the worker. Finalizing later requires a fresh original-root observation and an intact report prefix. Later transcript appends do not invalidate a staged report. In a short transaction, the controller rechecks the saved exchange and retirement and applies the same report/evidence comparison used for ordinary finishes. Diagnosis cannot stand in for dropped or claimed work. A merged report maps each pull request URL to its full merge commit and must equal the lead's verified acceptance and the recorded claims ([Configured code task](#configured-code-task)). One attempt takes a diagnosis acceptance or a merged acceptance, not both. The claim, merge acceptance and finish exchange are stored in additive tables; an origin attempt never gains legacy readiness. The other harnesses keep their existing claim and finish behavior.

A missing or mismatched acceptance cannot issue a receipt. Another plain `finish` call keeps the challenge and cursor, and can recover a lost send via the same Bellhop key. A late send ID is kept for diagnosis, without counting its report. If the exchange failed or expired, the lead can explicitly run `finish --retry CHALLENGE` with the last result's `challenge` to replace that unfinished exchange with a fresh challenge and cursor. Repeating the same reissue picks up the same successor; a token from an older exchange cannot replace the current one. The old report and challenge no longer count. A valid report already staged before expiry can instead finish later with matching lead evidence. Ambiguous turns never move the cursor or silently start a replacement. The controller issues one receipt against the stored worker report; an identical concurrent finish returns that receipt and a conflict cannot replace it. A fresh lead controller can recover that receipt with no live transport. The receipt is for close only; a retirement recorded first prevents finish, and a committed finish prevents later drops even from older drop writers. Neither operation creates legacy readiness.

Use `tests/spores/test_attempt_origin_finish.py` for synthetic cases including unconfirmed delivery, deadline races, explicit retry, dropped and merged reports and retirement during observation.

This path stops at the 64 MiB native transcript limit, including when a staged report awaits lead evidence; retry does not fix it.
