import { execFile, spawn } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { mkdtempSync, rmSync } from 'node:fs';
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

function launchNotes(pi: ExtensionAPI, python: string) {
  const { HOME, XDG_STATE_HOME, SLIMEMOLD_LAUNCH_ID, SLIMEMOLD_LAUNCH_AGENT } = process.env;
  delete process.env.SLIMEMOLD_LAUNCH_ID;
  delete process.env.SLIMEMOLD_LAUNCH_AGENT;
  if (!SLIMEMOLD_LAUNCH_ID || !SLIMEMOLD_LAUNCH_AGENT) return;
  const env = { HOME, XDG_STATE_HOME, SLIMEMOLD_LAUNCH_ID, SLIMEMOLD_LAUNCH_AGENT };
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
  registerSporeClose(pi, SLIMEMOLD_LAUNCH_AGENT, async (session, receipt) => {
    const args = ['-I', '-m', 'slimemold.pi_shutdown', SLIMEMOLD_LAUNCH_AGENT, SLIMEMOLD_LAUNCH_ID, session];
    if (receipt) args.push(receipt);
    const { stdout } = await run(python, args, { env: { HOME, XDG_STATE_HOME }, timeout: 5000 });
    return stdout.trim();
  });
}

type CheckClose = (session: string, receipt?: string) => Promise<string>;

export function registerSporeClose(pi: ExtensionAPI, agent: string, check: CheckClose, interval = 5000) {
  if (!/^spore-[0-9a-f]{32}$/.test(agent)) return;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let original: ExtensionContext | undefined;
  let started = false;
  let queued: string | undefined;
  const poll = async (ctx: ExtensionContext, session: string) => {
    if (original !== ctx || ctx.sessionManager.getSessionId() !== session) return;
    try {
      if (queued) {
        if (await check(session, queued) === queued) return;
      } else if (ctx.isIdle()) {
        const receipt = await check(session);
        if (original === ctx && ctx.sessionManager.getSessionId() === session &&
            ctx.isIdle() && /^[0-9a-f]{32}$/.test(receipt)) {
          ctx.shutdown();
          queued = receipt;
          if (await check(session, queued) === queued) return;
        }
      }
    } catch { }
    if (original === ctx) timer = setTimeout(() => { void poll(ctx, session); }, interval).unref();
  };
  pi.on('session_start', (_event, ctx) => {
    if (started) return;
    started = true;
    const session = ctx.sessionManager.getSessionId();
    if (session.replaceAll('-', '') !== agent.slice(6)) return;
    original = ctx;
    timer = setTimeout(() => { void poll(ctx, session); }, interval).unref();
  });
  pi.on('session_shutdown', () => {
    original = undefined;
    clearTimeout(timer);
  });
}

export default function (pi: ExtensionAPI) {
  const python = process.env.SLIMEMOLD_PYTHON || resolve(dirname(fileURLToPath(import.meta.url)), '../../../../../bin/python');
  if (!isAbsolute(python)) throw new Error('SLIMEMOLD_PYTHON must be absolute');
  launchNotes(pi, python);
  register(pi, python, async () => {
    const { stdout } = await run(python, ['-I', '-m', 'slimemold.pi_confirm'], { timeout: 5000 });
    const binding = JSON.parse(stdout);
    if (binding.pid !== process.pid || !binding.session || !binding.agent || !binding.start) throw new Error('invalid Pi binding');
    return binding;
  });
}
