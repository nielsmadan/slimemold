# Original native session handoff

The Antigravity startup handoff binds the first native root to a dispatch attempt and an independently observed CLI process. It does not by itself prove current liveness or a Callboard join. A Bellhop logical message ID, its delivery receipt and a keyed startup answer remain separate evidence.

## Configured startup

On Darwin, a dispatcher can explicitly select a disposable Antigravity profile in the usual `spores/profiles.toml`:

```toml
[native-diagnosis]
harness = "antigravity"
model = "gemini-3.6-flash-medium"
effort = "medium"
```

In the same `slimemold/config.toml` used by `spore start`, set `wrapper_dir` to the installation's ack-capable wrapper directory and configure:

```toml
[antigravity_spore]
home = "/path/to/private/harness/antigravity"
bootstrap_python = "/path/to/python3"
launcher_source = "/path/to/installed-wrapper/launch"
native_entry = "/path/to/agy"
```

The home must already exist, be canonical, owned by the caller and have mode 0700. Prepare it with the managed startup hook and the Antigravity spore settings. These settings do not register an Antigravity fleet agent or install a provider. The public `fleet-antigravity` alias must resolve to the pinned `launcher_source`, which defaults to `../fleet/launch` relative to the wrapper directory for legacy layouts. Set `python_image` or `native_image` explicitly when the respective entry execs into a different executable image. See [Antigravity worker wrappers](launcher.md#antigravity-worker-wrappers) for the installed core and exact inner argv. These pins are chosen by the operator, not inferred from a receipt. The configured `agy` entry must resolve on the launch PATH and the observer checks the actual image separately. Use the same private state and configuration roots for Slime Mold, Bellhop, Callboard and HooklineSinker.

From the dispatching lead's bound session:

```sh
slimemold dispatch --project example --task check-input --profile native-diagnosis --brief brief.md
slimemold spore start RECEIPT --wait
```

`spore start` reserves exactly one launch after start policy admits it. This uses the private terminal observer and the acknowledgment barrier below. Retrying with the same receipt uses the original deadline and reservation, even when launcher configuration went away. A lost native witness cannot be recovered from a later receipt alone. Once the root is bound, the controller sends a keyed check and verifies the warning-free Bellhop receipt and the exact native reply in the original root's transcript. The worker replies in plain text as instructed; `spore answer` remains the startup path for Pi, Claude and Codex.

Once `spore start RECEIPT --wait` reports ready, the dispatching lead sends the worker a direct message that confirms readiness and asks for its plan. The worker ends its turn after its plain-text reply and has no command result that would tell it to go on.

If `spore start --wait` reports a native observation timeout, retry with the same dispatch receipt. The retry checks the existing attempt; it does not relaunch the worker, extend its original deadline, or resend a startup check whose Bellhop message ID was saved.

Before rolling back to a build that predates configured Antigravity startup, remove `[antigravity_spore]` from `slimemold/config.toml`. Older builds reject the section and cannot resume a configured Antigravity attempt.

## Configured diagnosis and exit

Run these commands from the original named dispatch lead's session after startup is ready:

```sh
slimemold spore finish --attempt "$attempt"
slimemold spore accept "$attempt" --diagnosed "$finding_id" "$result" "$source"
slimemold spore finish --attempt "$attempt"
slimemold spore close "$finish_receipt"
```

Poll `finish --attempt` until it shows a staged worker report. Check its findings independently before recording acceptance. Poll again to recover the finish receipt; a staged report does not expire while the lead checks it. An expired unanswered exchange can be replaced explicitly using `--retry OLD_CHALLENGE`. See [Observed finish](#observed-finish) for the receipt checks.

## Configured code task

A worker on this path does not run `slimemold spore claim` or `spore finish` itself. The dispatching lead runs each command from its own bound session, and the worker answers the controller's prompt in plain text. The prompt says what to reply, so the worker needs no extra role text. `slimemold spore start` comes first, as above.

1. The worker builds the change, opens its pull request and tells the lead.
2. Before the merge, the lead records the claim. The command takes no URL.

   ```sh
   slimemold spore claim --attempt "$attempt"
   ```

   Repeat it until `state` is `claimed`. `waiting` means the reply or GitHub is not available yet. `failed` names the refusal; correct the cause and run `slimemold spore claim --attempt "$attempt" --retry CHALLENGE` with that result's `challenge`.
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

Each exchange lasts 60 seconds, so ask when the worker is idle. An expired exchange is replaced with `--retry`.

### Claim evidence

A pull request is recorded only when both of these hold.

- **The original conversation named it.** The controller sends a keyed challenge to the saved session and reads the next completed, tool-free reply after that exact input in the original root's transcript, one line of `CLAIM_REPORT <attempt> <challenge> {"pulls": [URL, ...]}` with up to 8 distinct URLs. It needs the confirmed receipt for that session and process generation and a fresh Callboard and HooklineSinker binding. Another running root on the PID, a changed session, a URL in user or tool text, a URL without the challenge and a URL from the lead all record nothing.
- **GitHub agrees.** The controller asks GitHub with the lead's poll token. Each pull request not yet recorded must be in the task's own repository under the dispatching lead, opened by the configured `dev` account no earlier than the observed native process birth, and open. It must not belong to another attempt or agent, and the attempt must not be finished, dropped, retired or accepted.

GitHub cannot tell two pull requests from the `dev` account in the same repository apart. Which one belongs to this attempt rests on the worker's own statement, as it does for `spore claim` from the other harnesses. The first claim of a pull request wins.

A finished, dropped or retired attempt is never sent a claim prompt. A call that would send one for a finished or dropped attempt fails with `this attempt …; it cannot claim another pull request` and saves no new exchange, so after a refused `--retry` a plain `claim` still returns the earlier result. An accepted, unfinished attempt is still asked and then refused.

GitHub answers a number that has no pull request with `data.repository.pullRequest` null and one error of type `NOT_FOUND` at path `["repository", "pullRequest"]`. Only that answer fails the claim with `GitHub found no pull request <owner>/<repo>#<number>`, and `--retry` works at once. Any other incomplete answer, including a null pull request without that error and `NOT_FOUND` for the repository (which can mean the token cannot see it), leaves the report staged as `GitHub returned an incomplete answer; try again`.

The controller checks the whole set before it records any of it. A later exchange adds to the claims and never removes one, and a pull request already recorded stays claimed after it merges. A claim that was not made while the pull request was open cannot be made later, so the attempt can then only be dropped. The same holds for a claimed pull request that is closed without merging, because acceptance needs every claim merged.

If GitHub is unreachable or `poll.toml` changed during the check, the report stays staged and the next plain `claim` checks it again without sending a message. In a repository with `owners`, the claim is stored in `dispatch.sqlite3` and then in `claims.json`. If the command stops between the two, run it again: it completes `claims.json` from the staged report, with or without the worker.

### Transcript size

Claim and finish both read the original transcript and stop at 8 MiB. A long code task can pass that limit, after which neither exchange can complete and `--retry` does not help; the lead can only drop or retire the attempt. Keep these tasks small until the limit is raised.

## Ending a configured worker

`slimemold spore close "$finish_receipt"` ends a finished worker. `slimemold spore retire "$attempt"` ends one without a finish and does not settle the task. Both type `/quit` once into an idle worker's own terminal, then verify that the saved server, supervisor and native process generations are gone. Neither signals a process. Run the same command again to retry or to recover the result.

| Field | Meaning |
| --- | --- |
| `state` | `exited` once all three saved generations were seen gone, otherwise `pending`. |
| `submission` | `pending`: nothing was sent. `submitting`: a send was started and its result is unknown. `submitted`: tmux accepted the keys. |
| `queued` | `true` when `submission` is `submitted`. It stays `false` when a person typed `/quit`. |
| `processes` | `live`, `gone` or `unverified` for each of the three generations. |
| `detail` | Why the request is still pending and what to do about it. |

A refusal before the send leaves `submission` at `pending`, so the same command sends later. The one exception is a refusal between the claim and the keys that cannot be saved because another process holds the store for more than five seconds: `submission` then stays `submitting`, and `detail` gives the refusal and says that nothing was sent. After `submitting` or `submitted` the command never sends again: if the worker stays open, type `/quit` in its terminal and run the command to verify the exit. A person can type `/quit` at any time, whatever the state.

The worker's terminal is on its own tmux socket, `agy-<attempt>.tmux` in the Bellhop runtime directory (`BELLHOP_RUNTIME_DIR`, or `runtime_dir` in Bellhop's config, by default `/tmp/bellhop-<uid>`). To type into it, run `tmux -S <runtime directory>/agy-<attempt>.tmux attach`. Detach before running the command again, because an attached client blocks the send.

### When it sends

Both commands use the same evidence.

- **The worker is idle.** HooklineSinker lists the original conversation as the only running one on the saved PID and start time, with the transcript path of that conversation, and its last event is `Stop` with phase `idle` (Antigravity's `fullyIdle: true`). The transcript file has not been written since that `Stop`, and the `Stop` time is not in the future. The command checks this before it opens the terminal and again after reading the input line and confirming the calling lead, immediately before it claims the send.
- **The input line is empty.** The screen shows a rule, a bare `>` and another rule, with the cursor directly behind the `>`. The footer and model name are not read, because a configured status line replaces them. A busy worker shows the same empty line, so this protects a draft and says nothing about idleness.
- **The terminal is the original one.** The socket, server, session, pane, process births and native image match the saved witness. No client is attached and the pane is not in copy mode. tmux checks the session, pane, client, mode and cursor again in the same command that types the keys.

The transcript check compares the file's modification time with `observedAt`, which has whole seconds, and does not read the file, so the 8 MiB limit does not apply. On agy 1.6.2 the last write came 33 to 189 ms before the `Stop` hook in 93 native turns (30 plain replies, 30 with a tool call and 33 failed model calls), so there is no extra margin.

### When it stays pending

| `detail` mentions | What helps |
| --- | --- |
| `HooklineSinker reports the worker as working` | Retry after the turn. A turn interrupted with Esc, a model that is unavailable or out of allowance, or a child conversation that reported early can leave it this way although nothing runs. Another completed turn settles it, or type `/quit`. |
| `report cannot be relied on` | HooklineSinker recorded a problem on this machine in the last ten minutes, possibly from another agent, or its report has another format. `hooklinesinker sessions --json` lists the problems. Retry after ten minutes. A damaged session record or another report format does not clear by itself; type `/quit` then. |
| `the transcript check` | Retry after the turn. If it stays this way, type `/quit`. |
| `the only one in the worker's process` | Another conversation was opened in the same terminal, or HooklineSinker lost the original. Retry; if it stays this way, type `/quit`. |
| `never identified` | Startup failed before the conversation was bound. Type `/quit`. |
| `holds a draft or is not recognized` | Clear the input line or leave the open dialog. The command never clears it. |
| `a client is attached`, `copy mode` | Detach, or leave copy mode. |
| `another pane, window or session` | Close the extra pane, window or session. |
| `was replaced` | The saved terminal is gone or is another one. Nothing is sent to it. Retry; if it stays this way, type `/quit` in the worker's own terminal. |
| `process exited but its terminal has not` | Retry. If the terminal stays open, close it by hand; `/quit` has nothing left to end. |
| `no original terminal is saved` | The start never recorded a terminal, so the command cannot verify an exit. Look for a leftover worker by hand. |
| `could not be read`, `could not be prepared`, `could not be verified`, `did not answer in time` | A check failed before anything was sent. Retry. |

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

The process fields are positive integers (start time is Unix seconds); the native session is a canonical lowercase UUID. Write and `fsync` a 0600 temporary file in the same directory, call `os.link(temp_name, origin_path)` to publish the complete file without replacing an earlier one, then unlink the temporary name. Treat an existing destination as a refusal to publish again. Do not remove the receipt if Callboard refuses the claim. A first root without corroboration does not authorize either publication or a later claim for a different root. The fixture models that one-shot behavior; it does not implement a real Hooklinesinker or Callboard call.

## Dispatcher recovery

The fixture calls `start_for_readiness(..., origin_only=True)` with `OriginObserver` as `FleetLauncher.observe_origin(argv, environment, deadline)`. Ordinary startup and direct readiness checks refuse an origin reservation before creating an exchange, launching, or consulting messaging services. Origin startup refuses attempts reserved for ordinary startup. Configured startup records its transcript home with the reservation; the installed route will not adopt a fixture-only origin reservation.

### Ready/ack barrier

The observer passes `--require-origin-ack` between the role and `--`, and `SLIMEMOLD_ORIGIN_DEADLINE` as the original positive Unix deadline in decimal. The ack-enabled launcher publishes `<attempt>.ready.json` alongside the assigned receipt, then waits for `<attempt>.ack.json` before native exec. Both files are private 0600 regular files with the same v1 object: `schema_version`, `attempt_id`, `handle`, `harness`, `launch_id`, `deadline` (integer), `process` (`pid` and `started_at` integers), and `phase_nonce` (32 lowercase hex digits). Neither file is the native receipt or a source of process identity.

The observer finds the injected Python stage from the owned tmux pane and checks its executable, launcher, model, effort and role without matching the task text. It attaches a Darwin kqueue exec/exit watch and checks the ready process against that independently observed birth generation before echoing the record atomically without replacement. The watcher stays open through exec, including any in-place intermediate images, and requires the same birth generation, the owned pane and the independently supplied native executable before returning a process. It does not reattach after losing this evidence. Linux and other platforms are refused before spawning; the earlier synthetic pidfd tests do not establish support for this observer.

If the live observer starts a terminal but fails to obtain a generation, it makes one bounded cleanup attempt before returning. The observer checks the socket and the launch pane's process birth and parent. If observation failed before the first pane probe succeeded, cleanup uses the launch-time pane PID for that check within its own deadline; it does not extend the handoff deadline. The tmux server then checks its own PID and that the launch pane is its only pane before closing it. The controller does not signal a PID, and does not let a background waiter reap the original server before this check. It checks server exit and the witnessed pane process separately. If ownership or exit cannot be confirmed, it reports unverified cleanup to stderr. This can happen when the pane and server exit before the observer can witness the pane's birth. A confirmed exit does not establish that other processes descended from the pane exited. Failure cleanup disables the socket-removal hook so it cannot unlink at a path that might have been replaced during shutdown. A stale socket entry can remain in the disposable home. Cleanup ends at handoff: a returned generation leaves the terminal running even if later persistence fails. An abruptly lost controller does not perform this cleanup.

A retry uses the same dispatch receipt and database. The launch key, original deadline and observed PID/start seconds survive restart. The live kernel attachment does not. After a durable native observation, a valid file at the assigned path can bind the original UUID exactly once. A missing file or clearly transient read error, such as interruption or descriptor exhaustion, waits for the next controller call within the original deadline. An invalid, conflicting, or unsafe file is refused. Other read errors finalize with an unreadable-record diagnostic, not a claim about the contents; losing the original launch witness before it is durable leaves the origin unknown even if a later record appears to match PID and seconds. A finalized failure rejects late evidence and a committed original survives expiry, process or conversation replacement, and an unsuccessful claim. No retry relaunches. This historical evidence is in an additive table: it is not a legacy process pin or a readiness exchange, and older snapshot readers still read the database.

### Terminal ownership after restart

The observer saves a terminal witness in the same transaction as the first observed native generation. The witness is tied to the origin reservation and records the socket path and device/inode, the server's PID and birth in microseconds, the session and pane IDs, the supervisor's PID and birth, and the native PID, parent, birth and executable image. Neither the producer receipt, the ack, nor the fixture's `terminal.json` can supply missing ownership evidence. A generation-only record from an older controller can still bind the historical UUID but cannot verify terminal ownership.

The fixture's `ownership` action uses a read-only database transaction and read-only tmux queries with `-N`. It never launches, closes, advances origin recovery, or calls a messenger. It has its own short probe budget and does not change the original handoff deadline. A bound native UUID is not required: the question is whether the terminal still matches the observation, not which conversation is calling.

| Result | Meaning |
| --- | --- |
| `owned` | The reservation, socket, server generation, one-session/one-pane topology, original supervisor and native generation, parent and image matched during this probe. |
| `mismatch` | A checked identity or topology no longer matches, for example if the native process is still running but the socket is gone. |
| `native-exited` | A direct process lookup confirmed the pinned native PID is gone, including if it exited during the topology probe. This says nothing about the server, supervisor or other descendants. |
| `unverified` | The evidence was missing, incomplete, unreadable, or the check did not finish in budget. Failed process reads do not prove native exit. |

The result is a snapshot, not permission to close. Close and retire establish the caller and action authorization separately, reload the attempt witness, and check the socket, exact process births, parent relationships, image and topology again at the point of action. They then verify the pinned process generations independently; a vanished socket is not proof of process exit.

## Disposable lifecycle

The fixture's `close` action requires the attempt's committed [origin finish receipt](#observed-finish); `retire` is for an attempt without one. Both check the dispatching lead and reuse the receipt on a retry. The fixture's lead identity is synthetic. The installed commands run the same controller with the evidence in [Ending a configured worker](#ending-a-configured-worker); the fixture supplies its own activity log instead.

The legacy close/exit records require `attempt_finishes`, which requires `attempt_readiness`. Origin recovery refuses a legacy readiness reservation even when it is marked failed. A synthetic readiness row would therefore break recovery on the preceding controller. Instead, the origin finish and shutdown controllers each write an additive table. Close checks the origin finish store directly. Retirement uses the existing per-harness retirement shape and write guards, with the origin reservation in place of legacy readiness. It does not record host acceptance just because tmux delivered keys. The dispatch database version is unchanged. The controller probes caller identity and process generations outside the dispatch writer, then checks the stored attempt and witness again before committing.

The controller reloads the attempt's witness. It uses a single bounded control connection to the recorded private socket, with a guarded attach to the original pane. Before acting it checks the saved socket identity, server, supervisor and native process births, parent relationships, native image and topology on that connection. A tmux condition checks the server, exact session and pane, one-pane topology and that no other client is attached again in the command queue. It never reconnects to send input, signals a recorded PID, kills a pane, or falls back to a different server. This scopes the action to the original terminal, not to whichever conversation was bound when it first started. As with failed handoff cleanup, the action disables the socket-removal hook: checking an inode and then unlinking the path would race with path replacement. It explicitly enables exit on an empty server instead. A stale socket can remain for the disposable fixture owner to clean up.

`/quit` is ordinary terminal input, not a native close RPC. The fixture has no concurrent input writer and must see a current self-root `Stop` with `fullyIdle: true` after that root's `PreInvocation`, on the same binding and observed generation. It also checks the whole activity log for any unfinished turn on that terminal, regardless of the event offset used to check the latest settlement. The controller checks the empty prompt and cursor; the server checks the cursor again before sending. With an active turn, a visible draft, an unrecognized prompt or missing activity evidence, it leaves the request pending. It does not clear a draft, send Escape, or try a different keystroke. A screen read and hooks do not atomically establish native editor state.

A fresh controller reports submission and exit independently:

| `submission` | Meaning on retry |
| --- | --- |
| `pending` | The request is saved, but no submission is known to have been attempted. Retry the same request if its exact target and native input are verifiable. |
| `submitting` | The claim was saved before terminal input, but the durable result is unknown (for example after interruption, a lost reply, or a busy store preventing a known refusal from being saved). Verify exit without replaying the keystroke. If it stays live, the fixture owner must exit it separately. |
| `submitted` | tmux acknowledged sending keys to the guarded pane. The app did not acknowledge interpreting `/quit`. Retry verifies exit without sending it again. |

`processes` reports the pinned server, supervisor and native generations separately. `exited` is true only after each was directly observed gone (missing PID or different precise birth). A missing or replaced socket, disappearance from Hooklinesinker, a timeout and an inaccessible process are not exit evidence. Other descendants were not pinned and are not covered. `original_settlement` separately describes the original self-root's relevant invocation, scoped by the fixture event offset. A different self-root on the same PID can support safe input to the entire owned terminal after **its** turn settles; it cannot settle the original invocation. Child stops, stale idle rows and timeouts cannot settle it either.

## Disposable QA

Run `timeout 90 uv run --locked pytest -q tests/test_attempt_origin.py tests/test_attempt_origin_shutdown.py tests/test_managed_origin_exit.py tests/test_origin_control.py tests/test_origin_observer*.py tests/test_origin_terminal.py` for the consumer, barrier, lifecycle, restart ownership and failed-observation cleanup tests. No installed native CLI, sign-in or live hooks are needed. Exec continuity, native terminal ownership and handoff cleanup cases need Darwin; the unsupported-platform refusal has a separate test. The guarded-input regressions use a private tmux and a scripted prompt in both macOS and Linux tests. On Linux only the tests substitute procfs process reads; this does not add Linux native support.

For paired native QA, the fixture owner supplies a private 0700 synthetic home (short enough for a tmux socket), fake SOPS and provisioning, a local loopback model, the native CLI and its independently resolved image. Create the home under a trusted parent and use a `fixture_path` of trusted tool directories, with tmux 3.2 or newer. A synthetic home limits fixture state; it is not an OS sandbox. Use the ack-enabled ac source at `d14437a8746b600f2ba9061b327129c1fd841a77`; the dispatcher base is `dfff2a419f6ca76e99cd4785b0822297814e7e66`. From the observer checkout with `uv sync --locked` already run and a `timeout` utility on the caller's PATH:

```sh
deadline=$(($(date +%s) + 35))
timeout 45 env -i HOME="$case_home" PATH="$fixture_path" \
  .venv/bin/python tests/origin_observer_fixture.py start --home "$case_home" \
  --app-home "$app_home" --launcher "$pinned_ac/fleet/launch" --python "$outer_python" \
  --native "$expected_image" --role "$role_template" --brief-file "$brief_file" \
  --model "$model" --effort "$effort" --deadline "$deadline"
timeout 5 env -i HOME="$case_home" PATH="$fixture_path" \
  .venv/bin/python tests/origin_observer_fixture.py recover --home "$case_home" \
  --deadline "$((deadline + 60))"
timeout 5 env -i HOME="$case_home" PATH="$fixture_path" \
  .venv/bin/python tests/origin_observer_fixture.py ownership --home "$case_home"
```

The role template, brief, app home, and optional XDG/runtime directories must be inside the synthetic home. If the launcher interpreter re-execs into a different Python image, pass its independently resolved image as `--python-image`. Keep the same `XDG_STATE_HOME` (default: `state` in the fixture home) across calls. `start` can return while the native receipt is pending; call `recover` after the native hook records the first root and before the original deadline. Compare the observed PID/start seconds and recovered UUID with the producer receipt and native SessionStart evidence. An early tool-free provider request is not evidence that the CLI received the role-bearing task. Claim and delivery shims do not prove a real join or delivery.

Use a new fixture home for each fault case. Check `origin-evidence/` and the assigned records:

| `start --mode` | Expected before recovery |
| --- | --- |
| `missing-ack` | Ready, no ack or native exec; the saved deadline expires and the live observer attempts cleanup. |
| `invalid-ack` | Ready, deliberately invalid ack, no native exec; the live observer attempts cleanup. |
| `loss-before-ack` | Controller exits 41; ready, no ack or native exec. |
| `loss-after-ack` | Controller exits 42 after valid ack; the native CLI can publish a receipt, but no independently observed generation was saved. |

All four must end without a bound UUID, even with a later requested deadline and, after ack, a valid producer receipt. Recovery must not create another terminal. Only the fixture owner starts or cleans up its own disposable processes. Never point this entry at a personal home, installed fleet wrapper, or live worker.

## Receipt replay

Run `timeout 90 uv run --locked pytest -q tests/test_attempt_receipt.py` for the synthetic replay, including separate Python processes for send, recovery and answer. No tool transport runs. The fixture stores a challenge and the first valid Bellhop ID in the additive `attempt_receipt_exchanges` table. It reads the original UUID, harness, independent PID/start seconds and deadline from the existing origin reservation. It cannot extend the deadline, allocate another attempt, launch a process or call a provider. The original origin-only mode and dispatch readers still use the same schema version and interfaces.

For paired replay, use a **new disposable fixture home** for each case. Reuse the `HOME` and `XDG_STATE_HOME` of the pinned ac origin fixture above, and take `attempt` from `origin-evidence/request.json` after binding the origin. Do not copy records from a live fleet session. For an entirely synthetic origin instead, call `receipt_replay_fixture.py --home "$case_home" seed` in an empty private home with the same clean environment as below. The seed produces JSON with the attempt, session and `origin: synthetic`.

```sh
step() {
  timeout 5 env -i HOME="$case_home" PATH="$fixture_path" \
    .venv/bin/python tests/receipt_replay_fixture.py --home "$case_home" \
    step --attempt "$attempt" --board "$case_home/board.json" "$@"
}
step
# Record the pinned Bellhop build's exact send response in send.json.
step --receipt "$case_home/send.json"
# Fresh consumer process, same original deadline and `bellhop status <id> --json`.
step
# Record the pinned build's status response for that ID in status.json.
step --receipt "$case_home/status.json"
step --answer "$case_home/answer.json"
```

If the origin fixture set a non-default `XDG_STATE_HOME`, set it to the same in-home directory in `env -i` above. Each input must be a private `0600` regular file under a private `0700` directory inside `case_home`. Use `umask 077` when creating files. Inputs:

- `board.json`: a complete v1 Callboard `who --json` envelope with one agent participant for the assigned handle and exactly one participant on the original UUID. For stubs use `{"schema_version":1,"status":"ok","warnings":[],"participants":[{"handle":"spore-<attempt>","kind":"agent","route":"<original UUID>"}]}`. A missing route waits; an explicit different or ambiguous route fails. The board is separate from the Bellhop response.
- `send.json` and `status.json`: the full producer envelopes, not extracted message objects. The fixture prints the exact **argv** in `command` but does not execute it. Use only a pinned Bellhop scratch-path build and isolated endpoint/stub for paired capture, never the installed command against fleet state. Before the first accepted send the same argv/key is offered on retry; after it, only status for the saved ID is offered. Neither replay nor recovery re-pushes an uncertain submission. To see the status leg, capture a non-confirmed initial send and a subsequent status. A warning-free exact confirmed send can itself establish delivery.
- `answer.json`: separately supplied caller evidence: `{"challenge":"<saved challenge>","handle":"spore-<attempt>","harness":"antigravity","session":"<original UUID>","process":{"pid":845,"started_at":1800000000}}`. Use the caller observation's PID and Unix seconds; do not infer them from the Bellhop receipt. To try answer first, submit it before the confirmed receipt. Neither evidence alone makes the fixture ready.

The fixture labels steps `fixture-replay` and identifies which input was supplied. Supplied board and caller data are assertions for this replay, not live join or live caller verification. Synthetic envelopes exercise the consumer only; captured producer envelopes exercise wire compatibility, not installed or native end-to-end confirmation. Keep those results distinct.

In either envelope, receipt target kind, native UUID, harness and key must match the attempt. The first accepted send fixes the logical message ID even if the generation is absent. A confirmed receipt counts only with a matching generation from `message.target.process_generation`: positive integer PID, UTC RFC3339 start time, and exact match to the saved UTC second. All-zero fractional seconds match; any nonzero fraction differs, even beyond six digits. Explicit mismatches fail; warnings do not supply evidence. An explicitly null, known never-submitted `pending` row can later report its first pre-push pin for the same ID. This relies on the producer persisting that pin with the transcript boundary before transport. Missing pin in `sending` or a later state, omitted legacy pin, or loss of a previously captured pin cannot gain credit from a later receipt. A known-unwritten retry back to `pending` must retain the pin. Missing evidence cannot authorize readiness after the original deadline.

## Native lifecycle replay

For lifecycle QA, start and recover a fresh paired native fixture per case. Configure synthetic `PreInvocation` and `Stop` hooks after Hooklinesinker ingestion to append to `origin-evidence/activity.jsonl`: `event`, `session` (native conversation UUID), `root` (native root UUID), `idle` (`fullyIdle`), `binding` (Hooklinesinker binding ID), `pid` and `started_at` (generation seconds). Keep the fixture the sole input writer. The hooks must not alter model behavior or include conversation text. Pass `--after-event N` with the count of rows before the relevant invocation; use `0` only when testing the original fixture input. Keep the earlier rows: an offset cannot hide an unfinished turn. Each command below runs in a new controller with the same explicit fixture environment as `recover`:

```sh
lifecycle() {
  timeout 10 env -i HOME="$case_home" PATH="$fixture_path" \
    .venv/bin/python tests/origin_observer_fixture.py "$@" --home "$case_home"
}
# After the observed finish, use the worker's committed receipt:
lifecycle close --finish-receipt "$receipt" --after-event "$before"
# In another fresh case, without a committed finish:
lifecycle retire --after-event "$before"
```

Retry the same action and check that the receipt is unchanged. For the changed-root case, send `/new` in the fixture, run a second loopback invocation, and check its self-root `Stop(true)` uses a different UUID and binding on the same native PID/birth. Verify terminal exit without crediting its stop to the original root. For negative cases, hold the loopback response, type without pressing Enter, or move the original socket out of the way. Each must leave the witnessed processes live and the request pending. The fixture driver can release the response, remove its own draft or restore its socket, then retry. To exercise interruption, stop the fixture controller after it saves `submitting` but before the key write and verify a fresh controller does not resend. After the fixture owner exits that terminal separately, retry verifies its processes gone without changing the submission result. To test action-time refusal, enter copy mode after the controller checks the pane but before its guarded tmux command; all three processes should remain live. A lost tmux reply can instead leave all three gone and submission still unverified. Run the prior controller's `recover` command against the same state and compare the bound UUID and generation.

## Observed answer

The isolated `receipt_replay_fixture.py observe` controller doesn't take board, receipt or answer files. It queries Callboard and Hooklinesinker, requiring the exact handle and the unique local running root at the saved native UUID and independently observed PID/start second. It opens only that root's canonical `transcript_full.jsonl` under the fixture app home, which must be the path Hooklinesinker reports. It does not infer a root from the latest event or a process from the Bellhop receipt.

Bellhop's public send/status JSON does not expose its transcript cursor. Before sending, the controller commits its own cursor: canonical path, device/inode, length and SHA-256 of the entire newline-terminated prefix. It only accepts a stable regular file of at most 8 MiB. It commits the exact prompt and expected reply with the challenge; neither is regenerated on recovery. Old `step` exchanges keep their original wording and cannot acquire a cursor retroactively. Observed exchanges refuse supplied replay evidence.

The controller asks for one plain-text line (`STARTUP_ANSWER <handle> <challenge>`). The original turn can finish after the cursor: completed non-user rows and the observed native failed-tool record (`GENERIC` / `MODEL` / `ERROR`) can precede the startup input. Native `CANCELED` semantics are unverified and not accepted. The suffix must end with the only explicit user input, with the controller's Bellhop ID, sender and exact prompt, immediately followed by one completed model planner response whose entire content is that line. Tool calls within that exchange, including native `tool_calls` on a planner response, errors, echoes, partial rows and competing turns do not count.

A warning-free, confirmed status for the exact saved ID and target generation is required in the same step as the answer. The controller rechecks the live binding and transcript outside the dispatch write transaction. A short transaction then compares the saved origin, exchange and cursor and checks the original clock before recording readiness. If another controller changed the state, the observer returns that state instead of writing stale evidence. A confirmed receipt on its own remains waiting. Ready is a historical startup proof, not continued evidence of liveness.

Run the independent synthetic matrix (including a subprocess fixture with separate controllers):

```sh
timeout 90 uv run --locked pytest -q tests/test_attempt_observed.py tests/test_attempt_receipt.py
```

For paired native QA, use the same disposable origin home as above with agy 1.6.2 and a loopback-only model. Use isolated Callboard and Hooklinesinker state and the Bellhop build with the generation pin (`537563e53af05decd12e7ddd727073b5d8698315` was used for scratch QA; this is not a production pairing). Put the matching fixture commands on an absolute `fixture_path`. Keep the same environment, app home, and private Bellhop state on every call. If the paired fixture uses a separate Bellhop state, let it read the disposable Hooklinesinker registry there as well. After the native origin binds and Callboard joins, run repeatedly from the checkout:

```sh
timeout 15 env -i HOME="$case_home" PATH="$fixture_path" XDG_STATE_HOME="$case_home/state" \
  .venv/bin/python tests/receipt_replay_fixture.py --home "$case_home" observe \
  --attempt "$attempt" --app-home "$app_home" --bellhop-state "$bellhop_state"
```

Hold the loopback model's first task reply until the cursor is durable and verify that it lands after the cursor. Hold the startup answer separately until a call reports `delivered: true` and `state: waiting`. Then release the exact line and use a new controller process; it should report `ready` for the same ID and deadline. In a separate fresh home, return the wrong challenge and confirm that the completed reply leaves the controller waiting. Do not copy data from a live session. Capture before/after progress and the loopback model/effort with synthetic data only.

If a controller dies before saving the send result, the next call uses the original cursor, exact message text and same Bellhop key to recover the stored receipt without a second push. Once the ID is durable, the controller only calls status for it. This relies on reusing the same Bellhop store and its idempotency contract. A valid ID returned just after the deadline is retained for diagnosis without crediting its delivery or answer. A missing or replaced transcript or changed prefix cannot establish an answer; the controller never moves the boundary forward. This is intentionally specific to the tested native transcript format and a private fixture home. It is not authentication against a local writer who can forge the harness transcript or edit controller state. The startup exchange alone establishes neither settlement nor finish, exit, or production admission.

## Observed finish

`receipt_replay_fixture.py finish` requires the observed startup exchange, not a supplied-evidence replay or legacy readiness. The dispatching lead starts a separate 60-second exchange. The controller pins another transcript boundary before sending one keyed Bellhop message to the saved session. The prompt asks the worker for `FINISH_REPORT <attempt> <challenge> <json>` on one line. It gives the format, not a finding, result, summary or decision. There is no input for a caller-supplied report. The controller reads the completed, tool-free reply after the exact Bellhop input in the original root's transcript, checks a warning-free confirmed receipt, and rechecks the binding and transcript outside the dispatch writer. The Bellhop build named above can append ``(bellhop: N more waiting; run `bellhop inbox`)`` on its own line when held mail is waiting. The controller accepts that exact positive-count trailer, not arbitrary extra text. A second running root on that PID, a changed session, or a replaced transcript does not authorize a finish. The fixture must remain the sole terminal input writer; the live observations and database commit are not an atomic native operation.

The controller saves the first verified report and the transcript prefix through that reply, even if lead evidence has not arrived. It returns the staged report for the lead to inspect. The lead separately checks each diagnosis result and its source. `accept-diagnosis` records those findings for the same task and attempt; a dropped report instead requires the existing lead drop decision. Finalizing later requires a fresh original-root observation and an intact report prefix. Later transcript appends do not invalidate a staged report. In a short transaction, the controller rechecks the saved exchange and retirement and applies the same report/evidence comparison used for ordinary finishes. Diagnosis cannot stand in for dropped or claimed work. A merged report maps each pull request URL to its full merge commit and must equal the lead's verified acceptance and the recorded claims ([Configured code task](#configured-code-task)). One attempt takes a diagnosis acceptance or a merged acceptance, not both. The claim, merge acceptance and finish exchange are stored in additive tables; an origin attempt never gains legacy readiness. The other harnesses keep their existing claim and finish behavior.

A missing or mismatched acceptance cannot issue a receipt. Another plain `finish` call keeps the challenge and cursor, and can recover a lost send via the same Bellhop key. A late send ID is kept for diagnosis, without counting its report. If the exchange failed or expired, the lead can explicitly run `finish --retry CHALLENGE` with the last result's `challenge` to replace that unfinished exchange with a fresh challenge and cursor. Repeating the same reissue picks up the same successor; a token from an older exchange cannot replace the current one. The old report and challenge no longer count. A valid report already staged before expiry can instead finish later with matching lead evidence. Ambiguous turns never move the cursor or silently start a replacement. The controller issues one receipt against the stored worker report; an identical concurrent finish returns that receipt and a conflict cannot replace it. A fresh lead controller can recover that receipt with no live transport. The receipt is for close only; a retirement recorded first prevents finish, and a committed finish prevents later drops even from older drop writers. Neither operation creates legacy readiness.

In a private paired fixture with `observe` reporting `ready`, keep the same HOME, state and transport as above. Capture the activity offset before asking for finish. Run each command in a new interpreter:

```sh
exchange() {
  timeout 15 env -i HOME="$case_home" PATH="$fixture_path" XDG_STATE_HOME="$case_home/state" \
    .venv/bin/python tests/receipt_replay_fixture.py --home "$case_home" "$@"
}
exchange finish --attempt "$attempt" --app-home "$app_home" --bellhop-state "$bellhop_state"
# After the fixture lead independently inspects the task source:
exchange accept-diagnosis --attempt "$attempt" --finding "$id" "$result" "$source"
exchange finish --attempt "$attempt" --app-home "$app_home" --bellhop-state "$bellhop_state"
```

Hold the loopback finish response to distinguish a sent challenge from a completed reply. Poll `finish` without acceptance until the staged report is returned, then record the independent finding and poll again. Recover the same receipt in another interpreter, use it for `lifecycle close`, and verify the original invocation's settlement and all three process exits separately. For a replacement-root test, stage the original's report but withhold acceptance, use `/new` and complete a loopback turn on a different native UUID at the same PID and birth, then accept the diagnosis. Finish must not issue a receipt; retirement verifies only the owned terminal's exit. Use `tests/test_attempt_origin_finish.py` for synthetic cases including unconfirmed delivery, deadline races, explicit retry, dropped and merged reports, conflicting replay, and retirement during observation.

This path still stops at the 8 MiB native transcript limit, including when a staged report awaits lead evidence. Long-running tasks can hit that limit; retry does not fix it. Resolve this before enabling any production finish. The private fixture simulates the lead and model and does not authenticate against local state writers.
