import { execFile, spawn } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { closeSync, constants as fsConstants, mkdtempSync, openSync, rmSync, writeSync } from 'node:fs';
import { createServer } from 'node:net';
import { homedir } from 'node:os';
import { dirname, isAbsolute, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import type { ExtensionAPI, ExtensionContext } from '@earendil-works/pi-coding-agent';

type Binding = { pid: number; session: string; agent: string; start: string };
const run = promisify(execFile);

export function register(pi: ExtensionAPI, python: string, verify: () => Promise<Binding>) {
  const pending = new Map<string, { binding: Binding; receipt: string; close: () => void }>();
  let generation = 0;
  pi.on('tool_call', async (event, ctx) => {
    if (event.parentToolCallId || event.toolName !== 'bash' || event.input.command !== 'slimemold exit') return;
    const epoch = generation;
    const binding = await verify();
    if (epoch !== generation || binding.pid !== process.pid || binding.session !== ctx.sessionManager.getSessionId()) {
      throw new Error('Pi and Bellhop disagree on the current session');
    }
    const receipt = randomBytes(16).toString('hex');
    const store = resolve(process.env.XDG_STATE_HOME || join(homedir(), '.local/state'), 'bellhop/bellhop.sqlite');
    const dir = mkdtempSync('/tmp/slimemold-exit-');
    const path = join(dir, 'request');
    const server = createServer(socket => {
      socket.on('error', () => socket.destroy());
      socket.setTimeout(3000, () => socket.destroy());
      socket.once('data', () => socket.end(JSON.stringify({ session: binding.session, receipt, store }) + '\n'));
    });
    const close = () => { server.close(); rmSync(dir, { recursive: true, force: true }); };
    try {
      await new Promise<void>((ok, fail) => server.once('error', fail).listen(path, ok));
      if (epoch !== generation) throw new Error('Pi session changed');
      const timer = setTimeout(() => { pending.delete(event.toolCallId); close(); }, 120_000).unref();
      pending.set(event.toolCallId, { binding, receipt, close: () => { clearTimeout(timer); close(); } });
      event.input.command = `SLIMEMOLD_EXIT_ADAPTER=${path} '${python.replaceAll("'", "'\\''")}' -I -m slimemold exit`;
    } catch (e) {
      close();
      throw e;
    }
  });
  pi.on('tool_result', async (event, ctx) => {
    const request = pending.get(event.toolCallId);
    if (!request) return;
    pending.delete(event.toolCallId);
    request.close();
    if (event.isError || !event.content.some(c => c.type === 'text' && c.text.trim() === `slimemold exit: requested ${request.receipt}`)) return;
    const epoch = generation;
    let current: Binding;
    try { current = await verify(); } catch {
      return { isError: true, content: [{ type: 'text', text: 'slimemold exit: refused: could not recheck binding' }] };
    }
    const first = request.binding;
    if (epoch !== generation || current.pid !== first.pid || current.agent !== first.agent || current.start !== first.start ||
        current.session !== first.session || current.session !== ctx.sessionManager.getSessionId()) {
      return { isError: true, content: [{ type: 'text', text: 'slimemold exit: refused: binding changed before shutdown' }] };
    }
    ctx.shutdown();
    return { content: [{ type: 'text', text: 'slimemold exit: requested' }] };
  });
  pi.on('tool_execution_end', event => {
    pending.get(event.toolCallId)?.close();
    pending.delete(event.toolCallId);
  });
  pi.on('session_shutdown', () => {
    generation++;
    for (const request of pending.values()) request.close();
    pending.clear();
  });
}

type LaunchNote = (action: 'start' | 'end', session?: string) => void;

export function observeLaunch(pi: ExtensionAPI, note: LaunchNote, onExit: (end: () => void) => void) {
  let started = false;
  pi.on('session_start', (_event, ctx) => {
    if (started) return;
    started = true;
    note('start', ctx.sessionManager.getSessionId());
    onExit(() => note('end'));
  });
}

type SporeCloseState = {
  phase?: 'active' | 'reload' | 'ended';
  queued?: string;
  acknowledged?: boolean;
};

const sporeAgent = /^spore-[0-9a-f]{32}$/;
const sporeLaunch = Symbol.for('slimemold.pi.sporeLaunch');
const forkExactModelChecked = Symbol.for('slimemold.pi.forkExactModelChecked');
const owner = process as typeof process & {
  [sporeLaunch]?: {
    id: string;
    agent: string;
    env: { HOME?: string; XDG_STATE_HOME?: string; SLIMEMOLD_PI_RETIRE?: string };
    close: SporeCloseState;
  };
  [forkExactModelChecked]?: { checked: boolean };
};

function registerLaunch(pi: ExtensionAPI, python: string) {
  const { HOME, XDG_STATE_HOME, PI_CODING_AGENT_DIR, SLIMEMOLD_LAUNCH_ID, SLIMEMOLD_LAUNCH_AGENT } = process.env;
  delete process.env.SLIMEMOLD_LAUNCH_ID;
  delete process.env.SLIMEMOLD_LAUNCH_AGENT;
  if (SLIMEMOLD_LAUNCH_ID && SLIMEMOLD_LAUNCH_AGENT) {
    const env = { HOME, XDG_STATE_HOME, PI_CODING_AGENT_DIR, SLIMEMOLD_LAUNCH_ID, SLIMEMOLD_LAUNCH_AGENT };
    const pid = String(process.pid);
    let member: string | undefined;
    observeLaunch(pi, (action, session) => {
      try {
        if (action === 'start') member = randomBytes(16).toString('hex');
        if (!member) return;
        const args = ['-I', '-m', 'slimemold.launch_records', action, 'pi', member, pid, pid];
        if (session) args.push(session);
        const writer = spawn(python, args, { env, stdio: 'ignore', detached: true });
        writer.once('error', () => {});
        writer.unref();
      } catch { }
    }, end => { process.once('exit', end); });
    if (sporeAgent.test(SLIMEMOLD_LAUNCH_AGENT)) {
      // Pi evaluates a new extension module when it reloads the same session.
      owner[sporeLaunch] ??= {
        id: SLIMEMOLD_LAUNCH_ID, agent: SLIMEMOLD_LAUNCH_AGENT,
        env: { HOME, XDG_STATE_HOME, SLIMEMOLD_PI_RETIRE: '1' }, close: {},
      };
    }
  }
  const launch = owner[sporeLaunch];
  if (!launch) return;
  registerSporeClose(pi, launch.agent, async (session, receipt) => {
    const args = ['-I', '-m', 'slimemold.pi_shutdown', launch.agent, launch.id, session];
    if (receipt) args.push(receipt);
    const { stdout } = await run(python, args, { env: launch.env, timeout: 5000 });
    return stdout.trim();
  }, { state: launch.close });
}

type CheckClose = (session: string, receipt?: string) => Promise<string>;

export function registerSporeClose(
  pi: ExtensionAPI, agent: string, check: CheckClose,
  { state = {}, interval = 5000 }: { state?: SporeCloseState; interval?: number } = {},
) {
  if (!sporeAgent.test(agent)) return;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let original: ExtensionContext | undefined;
  let protectedSession: { id: string; manager: ExtensionContext['sessionManager'] } | undefined;
  let started = false;
  const poll = async (ctx: ExtensionContext, session: string) => {
    if (original !== ctx || ctx.sessionManager.getSessionId() !== session || state.acknowledged) return;
    try {
      if (!state.queued && ctx.isIdle()) {
        const receipt = await check(session);
        if (original === ctx && ctx.sessionManager.getSessionId() === session &&
            ctx.isIdle() && /^[0-9a-f]{32}$/.test(receipt)) {
          ctx.shutdown();
          state.queued = receipt;
        }
      }
      const queued = state.queued;
      if (original === ctx && queued && await check(session, queued) === queued) {
        state.acknowledged = true;
        return;
      }
    } catch { }
    if (original === ctx) timer = setTimeout(() => { void poll(ctx, session); }, interval).unref();
  };
  pi.on('session_start', (event, ctx) => {
    if (started || state.phase === 'active' || state.phase === 'ended') return;
    started = true;
    const manager = ctx.sessionManager;
    const session = manager.getSessionId();
    if (session.replaceAll('-', '') !== agent.slice(6) ||
        (state.phase === 'reload' && event.reason !== 'reload')) {
      state.phase = 'ended';
      return;
    }
    state.phase = 'active';
    protectedSession = { id: session, manager };
    original = ctx;
    timer = setTimeout(() => { void poll(ctx, session); }, interval).unref();
  });
  // An earlier before hook can resume after Pi invalidates this runner.
  const preventReplacement = (_event: unknown, ctx: ExtensionContext) => {
    if (!protectedSession || protectedSession.manager.getSessionId() !== protectedSession.id) return;
    try {
      if (ctx.hasUI) ctx.ui.notify('A dispatched Pi spore must stay in its original native session.', 'warning');
    } catch { }
    return { cancel: true };
  };
  pi.on('session_before_switch', preventReplacement);
  pi.on('session_before_fork', preventReplacement);
  pi.on('session_shutdown', (event) => {
    if (!original) return;
    state.phase = event.reason === 'reload' ? 'reload' : 'ended';
    original = undefined;
    clearTimeout(timer);
  });
}

type JoinReply = {
  schema_version?: number;
  status?: string;
  participant?: { handle?: string; kind?: string; route?: string };
  error?: { code?: string };
  requested_route?: string;
};

async function joinCallboard(
  pi: ExtensionAPI, handle: string, session: string, claim = ['--native-session', session],
): Promise<string> {
  const failed = (reason: string) => `Automatic registration ${reason}. Tell the dispatcher.`;
  let code: number;
  let stdout: string;
  try {
    ({ code, stdout } = await pi.exec(
      'callboard', ['join', handle, ...claim, '--json'], { timeout: 8000 },
    ));
  } catch {
    return failed('could not run Callboard');
  }
  let reply: JoinReply | null;
  try { reply = JSON.parse(stdout); } catch {
    return failed('failed (invalid or missing Callboard reply)');
  }
  const participant = reply?.participant;
  if (code === 0 && reply?.schema_version === 1 && reply.status === 'ok' &&
      participant?.handle === handle && participant.kind === 'agent' && participant.route === session) {
    return `This session joined as \`${handle}\`. Wait for the startup challenge.`;
  }
  const error = reply?.schema_version === 1 && reply.status === 'error' ? reply.error?.code : undefined;
  // The refusal names our route only after Callboard matched it to this process, so another
  // extension joined this very session first. A plain join moves it to its handle.
  if (claim.length && error === 'handle_taken' && reply?.requested_route === session) {
    return joinCallboard(pi, handle, session, []);
  }
  if (code === 2 && error === 'usage') {
    return failed('failed because this Callboard CLI rejected --native-session');
  }
  const reason = typeof error === 'string' && /^[a-z0-9_]{1,64}$/.test(error) ? error : 'unverified Callboard reply';
  return failed(`failed (${reason})`);
}

export function registerJoin(pi: ExtensionAPI) {
  const { SLIMEMOLD_SPORE_HANDLE: handle, SLIMEMOLD_SPORE_SESSION: expected } = process.env;
  delete process.env.SLIMEMOLD_SPORE_HANDLE;
  delete process.env.SLIMEMOLD_SPORE_SESSION;
  if (!handle) return;
  let startup: boolean | undefined;
  pi.on('session_start', event => {
    startup = startup === undefined && event.reason === 'startup';
  });
  pi.on('before_agent_start', async (_event, ctx) => {
    if (startup !== true) return;
    startup = false;
    const session = ctx.sessionManager.getSessionId();
    const note = !expected || session !== expected || handle !== `spore-${expected.replaceAll('-', '')}`
      ? 'Automatic registration could not match the assigned Pi session. Tell the dispatcher.'
      : await joinCallboard(pi, handle, session);
    return { message: { customType: 'callboard', content: `Callboard: ${note}`, display: true } };
  });
}

function writeForkReady(path: string, pid: number) {
  const flags = fsConstants.O_WRONLY | fsConstants.O_CREAT | fsConstants.O_EXCL | fsConstants.O_NOFOLLOW;
  const fd = openSync(path, flags, 0o600);
  try {
    writeSync(fd, `${pid}\n`);
  } finally {
    closeSync(fd);
  }
}

export function registerExactModel(
  pi: ExtensionAPI,
  fail: (message: string) => void = message => {
    if (process.stdout.isTTY) {
      process.stdout.write('\x1b[?1049l\x1b[?25h\r\n');
      process.stderr.write(`${message}\r\n`);
    } else {
      process.stderr.write(`${message}\n`);
    }
    process.exit(1);
  },
  // Pi copies flag values onto the new runner and re-evaluates the module on /reload.
  state: { checked: boolean } = (owner[forkExactModelChecked] ??= { checked: false }),
) {
  if (typeof pi.registerFlag === 'function') {
    pi.registerFlag('slimemold-exact-model', {
      type: 'string',
      description: 'Exit if Pi resolved a different provider/model than requested',
    });
    pi.registerFlag('slimemold-fork-ready', {
      type: 'string',
      description: 'Path to write the Pi PID once the exact-model check passes',
    });
  }
  pi.on('session_start', (_event, ctx) => {
    if (state.checked) return;
    state.checked = true;
    const expected = typeof pi.getFlag === 'function' ? pi.getFlag('slimemold-exact-model') : undefined;
    if (typeof expected !== 'string' || !expected) return;
    const actual = ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : 'none';
    if (actual !== expected) {
      fail(`slimemold: Pi resolved model ${actual} instead of ${expected}`);
      return;
    }
    const ready = typeof pi.getFlag === 'function' ? pi.getFlag('slimemold-fork-ready') : undefined;
    if (typeof ready === 'string' && ready) {
      try {
        writeForkReady(ready, process.pid);
      } catch (error) {
        const detail = error instanceof Error ? error.message : String(error);
        fail(`slimemold: could not write fork readiness marker: ${detail}`);
      }
    }
  });
}

export default function (pi: ExtensionAPI) {
  const python = process.env.SLIMEMOLD_PYTHON || resolve(dirname(fileURLToPath(import.meta.url)), '../../../../../bin/python');
  if (!isAbsolute(python)) throw new Error('SLIMEMOLD_PYTHON must be absolute');
  registerExactModel(pi);
  registerLaunch(pi, python);
  registerJoin(pi);
  register(pi, python, async () => {
    const { stdout } = await run(python, ['-I', '-m', 'slimemold.pi_confirm'], { timeout: 5000 });
    const binding = JSON.parse(stdout);
    if (binding.pid !== process.pid || !binding.session || !binding.agent || !binding.start) throw new Error('invalid Pi binding');
    return binding;
  });
}
