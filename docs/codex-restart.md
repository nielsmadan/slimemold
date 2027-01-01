# Codex restart isolation

**Restart one steward launch, not one conversation thread.** In Bellhop 0.1.1, a new Codex launch constructs `codex-{agent.name}-{token()}.sock`. The server receives `--listen` and the terminal receives `--remote` with that same endpoint. An already-live named agent is reused rather than launched again. Slime Mold's generated Codex entry supplies a companion `server_command`; the fleet launcher passes the endpoint through rather than selecting a shared server. These are normal-launch guarantees, not access control against a client explicitly pointed at someone else's socket.

## Enable the adapter at launch

At the point where a launcher would execute `codex`, execute the Slime Mold interpreter with `-I -m slimemold.codex_host` followed by the same arguments. Do this after applying the launch environment and model settings, for **both** Bellhop roles. A bare private-board definition, for example, can use:

```toml
[agents.example]
harness = "codex"
command = ["/path/to/slimemold-env/bin/python", "-I", "-m", "slimemold.codex_host"]
server_command = ["/path/to/slimemold-env/bin/python", "-I", "-m", "slimemold.codex_host", "app-server"]
```

Before Bellhop's arguments the adapter accepts `-c`/`--config` pairs. Any other option is refused, with one exception: a standalone `--dangerously-bypass-hook-trust` on the terminal invocation, which the adapter passes to Codex unchanged.

**That option is a trust decision by the operator, not a convenience.** It is accepted only on the terminal's arguments, but its effect is not limited to the terminal: Codex 0.172.0 sends it to the paired app-server as an override for the thread, and the server then runs every enabled hook without the persisted trust it normally requires. Codex warns at startup: "Enabled hooks may run without review for this invocation." A hook that is new or has changed since it was last reviewed runs as it is. Opt a launcher in only where the hook sources are vetted another way, for example hooks generated from a reviewed repository into a home the session cannot edit, and check the enabled hooks before adding the option. Without it, a new or changed hook stops an unattended start at Codex's review screen until a person approves it.

Keep the real `codex` on the launcher's PATH. A running session does not acquire the adapter retroactively. The adapter is tested with `codex-cli 0.172.0`, `codex-cli 0.179.0`, and `codex-cli 0.180.0` on macOS. It starts any version whose numeric `MAJOR.MINOR.PATCH` is at or above the oldest tested version (`codex-cli 0.172.0`); pre-release or build suffixes on such a version count as that base version. When the detected version is not in the tested list, the server writes one line to stderr (`slimemold: untested Codex version: <detected>; tested: ...`) and starts without an alert. An older version or a failed/unreadable version probe refuses the explicit adapter launch before starting Codex. The refusal identifies the detected version when readable (or `unavailable`), the minimum version, and the tested versions. Ordinary direct Codex invocations are unaffected. The adapter expects a private Bellhop runtime directory and an absolute tmux socket in the Bellhop binding (schema 3 or 4).

When upgrading Codex to a newer release, no Slime Mold change is needed first: the adapter starts it and logs one untested-version line to the server log. Newer releases have not been run against the private-board check until recorded below; if a newer Codex does not join or answer as expected, the dispatch readiness deadline ends the start with a failure (`no verified join by deadline`, `startup reply timed out`, or `startup delivery was not confirmed by deadline`). An older installed runtime still applies its own compatibility policy. A session's `managed` inventory field describes configured ownership, not whether the self-exit adapter is available or approved.

A dispatched start reports a version refusal in its startup result when the private failure record matches the attempt and observed server generation. If that evidence is unavailable, the result stays generic. A named wake can report only that its pane closed before it was ready. The detected version, minimum version, and tested versions (or the untested-version line) are in Bellhop's `$XDG_STATE_HOME/bellhop/codex-<agent>.log` when its server log was written; the wake result does not name that log. The clock uses the wake result and cannot identify the version mismatch.

The app-server registers a stdio MCP server named `slimemold`, with one tool, `exit`, and no target argument. Codex supplies the calling thread ID on its native tool transport. The owner checks the transport process's ancestry and pipe endpoints, its bound PID and start time, the matching root thread and socket in Bellhop, and the paired terminal under the same pane. A different thread on the same server cannot initiate shutdown. A repeated accepted request does not send another signal.

Use the native tool, **not an escalated shell command**. Normal Codex tool approvals apply. For unattended restarts, the operator must authorize this specific tool (for example **Always allow** on the `slimemold` server's `exit` prompt). The launcher does not grant that approval or weaken shell sandboxing. If unapproved, unavailable or refused, defer. `requested` is an acknowledgment, not proof of exit.

## Private-board check (Codex 0.172.0)

| What was checked | Server drain only | Drain, then close that launch's terminal |
| --- | --- | --- |
| A and B launched independently with the same Codex home | Distinct server PIDs, sockets and loaded thread sets | Same |
| A had an active turn when its server received the graceful drain request | Server waited, persisted the final assistant reply and exited with status 0 | Same |
| Replacement of A | One fresh binding and a fired record, but **the old terminal remained open**, displaying “Reconnecting to server…” | Old pane and socket gone; one replacement pane and one fired record |
| B after replacement | Same thread ID, server PID and socket; answered a new prompt | Same |
| Overlapping scheduler tick | Zero due | Zero due |

The check used real Codex servers and terminals, Bellhop, Callboard, tmux and an applying Slime Mold tick. Model responses were scripted over loopback. A fixture reported session inventory from the private servers' actual loaded threads in place of HooklineSinker. The initial drain-only comparison used a fixture trigger. In the adapter acceptance run, an actual model tool call checked the pending record and saved both state files, then another native tool call requested exit. The old server waited for the held final response. A secondary thread's real call to `exit` was refused before the successful restart. The clock recorded one replacement and the original witness answered a new prompt.

## Private-board check (Codex 0.179.0)

An isolated launch with a local scripted model reached dispatch readiness on its original thread and recorded both launch members with matching live process generations. A synthetic finished-worker record then drove the managed close from request through exit of all four pinned processes. The fixture supplied that finish record; it did not exercise the worker's finish-report path.

A separate private board ran two named sessions. A native `slimemold.exit` call on the first returned `requested`; its server, socket and pane disappeared. The witness retained its server generation and answered on its original thread. The provider responses were scripted over loopback, and the fixture closed only its own board.

## Private-board check (Codex 0.180.0)

An isolated launch with a local scripted model reached dispatch readiness on its original thread (`startup reply verified`) and recorded both launch members with all four matching live process generations. The server logged one `untested Codex version` line (under the build before `0.180.0` was added to `TESTED`), and the terminal pane showed none. A synthetic finished-spore record then drove the managed close from `requested` through exit of all four pinned processes.

A separate private board ran two named sessions with Bellhop 0.7.0, Callboard 0.8.0, Hooklinesinker 1.10.0, and tmux 3.8. A native `slimemold.exit` call on the first (exposed as tool `exit` in namespace `mcp__slimemold`) returned `slimemold exit: requested`; its server, socket, and pane disappeared. The witness retained its server generation and thread ID and answered a new challenge in its pane. Each launch logged one transient `terminal does not belong to this launch` refusal before pairing on retry. The provider responses were scripted over loopback, and the fixture closed only its own board.

## Repeating the check

1. Isolate the home, board, tmux socket, runtime, schedule and journal. Launch two differently named stewards with a shared test `CODEX_HOME`. Record each binding, verify the peer PID at each socket, and compare the loaded thread sets. Expect disjoint sets, not necessarily a single thread on each server.
2. Schedule a restart of A. Have A save state and call `slimemold.exit` through Codex. Hold its final model response open. Wait for the server to report that it is waiting for the active turn before releasing the response.
3. Check A's old transcript for the actual final assistant message. Compare the old and new server PID, socket, thread ID and terminal pane. Record pane inventory even if the scheduler reports `fired`: the binding alone cannot reveal an abandoned terminal.
4. On a fresh board, repeat with an owner for A's terminal too. Only after A's server exits cleanly, have that owner send one `SIGTERM` to its own old terminal child. No pane input or force escalation. Require exactly one A pane and the original B pane after replacement.
5. Send B a new challenge and verify its answer on the **original B thread**, not just a successful delivery. Run an overlapping tick and verify no duplicate launch. Tear down only the private board.

Before issuing the notice, the clock queries the paired host for A's terminal, checks the process tree independently, and journals the server, terminal and pane process IDs and start times along with the pane target. Unmanaged launches require an unambiguous terminal in the pane. Polling shares one tmux inventory per socket per round; final reconciliation checks afresh. On the first tick and on recovery it verifies that the old processes and pane have disappeared; a changed Bellhop binding cannot substitute for that evidence. The clock never signals the steward.
