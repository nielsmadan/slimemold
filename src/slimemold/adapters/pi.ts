import { execFile } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { mkdtempSync, rmSync } from 'node:fs';
import { createServer } from 'node:net';
import { homedir } from 'node:os';
import { dirname, isAbsolute, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';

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

export default function (pi: ExtensionAPI) {
  const python = process.env.SLIMEMOLD_PYTHON || resolve(dirname(fileURLToPath(import.meta.url)), '../../../../../bin/python');
  if (!isAbsolute(python)) throw new Error('SLIMEMOLD_PYTHON must be absolute');
  register(pi, python, async () => {
    const { stdout } = await run(python, ['-I', '-m', 'slimemold.pi_confirm'], { timeout: 5000 });
    const binding = JSON.parse(stdout);
    if (binding.pid !== process.pid || !binding.session || !binding.agent || !binding.start) throw new Error('invalid Pi binding');
    return binding;
  });
}
