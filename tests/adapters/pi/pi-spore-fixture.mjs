import { spawnSync } from 'node:child_process';
import { appendFileSync, existsSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

const [adapter, python, model, effort, role, flag, id, brief] = process.argv.slice(2);
if (flag !== '--session-id') throw Error('missing Pi session ID');
const handlers = new Map();
const pi = {
  on(event, handler) {
    handlers.set(event, [...handlers.get(event) ?? [], handler]);
  },
};
let session = id;
let queued = false;
const ctx = {
  sessionManager: { getSessionId: () => session },
  hasUI: true,
  ui: { notify: message => appendFileSync('notifications', message + '\n') },
  isIdle: () => existsSync('idle'),
  shutdown: () => {
    queued = true;
    appendFileSync('shutdowns', session + '\n');
  },
};
const emit = (event, reason) => {
  for (const handler of handlers.get(event) ?? []) handler({ type: event, reason }, ctx);
};
const publish = (name, value) => {
  writeFileSync(name + '.tmp', JSON.stringify(value));
  renameSync(name + '.tmp', name);
};
const adapterUrl = pathToFileURL(adapter);
let instance = 0;
const loadAdapter = async (reason) => {
  adapterUrl.searchParams.set('instance', String(++instance));
  const { default: register } = await import(adapterUrl);
  register(pi);
  emit('session_start', reason);
};
await loadAdapter('startup');
publish('native.json', {
  session, model, effort, role, brief, pid: process.pid,
  agent: role.split('/').at(-1).slice(0, -3),
  home: process.env.PI_CODING_AGENT_DIR,
  tty: Boolean(process.stdin.isTTY && process.stdout.isTTY),
  inherited: Object.hasOwn(process.env, 'FIXTURE_EXTRA'),
});

const advanceTransition = async () => {
  renameSync('transition.json', 'transition.used');
  const { event, target } = JSON.parse(readFileSync('transition.used', 'utf8'));
  const earlierHook = async () => {
    publish('before.json', { event, session });
    while (!existsSync('allow-transition') && !existsSync('stop') && Date.now() <= expires) {
      await new Promise(resolve => setTimeout(resolve, 25));
    }
    return { cancel: !existsSync('allow-transition') };
  };
  for (const handler of [earlierHook, ...handlers.get(event) ?? []]) {
    if ((await handler({ type: event }, ctx))?.cancel) {
      publish('transition-result.json', { cancelled: true, session });
      return;
    }
  }
  emit('session_shutdown', 'resume');
  handlers.clear();
  session = target;
  await loadAdapter('resume');
  publish('transition-result.json', { cancelled: false, session });
};

const expires = Date.now() + 180_000;
const timer = setInterval(async () => {
  if (existsSync('stop') || (queued && existsSync('allow-exit')) || Date.now() > expires) {
    clearInterval(timer);
    emit('session_shutdown', 'quit');
    return;
  }
  if (existsSync('reload')) {
    renameSync('reload', 'reload.used');
    if (existsSync('legacy-reload')) delete process[Symbol.for('slimemold.pi.sporeLaunch')].env.SLIMEMOLD_PI_RETIRE;
    emit('session_shutdown', 'reload');
    handlers.clear();
    await loadAdapter('reload');
    publish('reloaded.json', {
      session,
      agentInEnv: Object.hasOwn(process.env, 'SLIMEMOLD_LAUNCH_AGENT'),
      launchIdInEnv: Object.hasOwn(process.env, 'SLIMEMOLD_LAUNCH_ID'),
    });
  }
  if (existsSync('switch')) {
    renameSync('switch', 'switch.used');
    session = readFileSync('switch.used', 'utf8');
  }
  if (existsSync('transition.json')) await advanceTransition();
  if (existsSync('command.json')) {
    renameSync('command.json', 'command.used');
    const args = JSON.parse(readFileSync('command.used', 'utf8'));
    const result = spawnSync(python, ['-I', 'worker-command.py', ...args], { encoding: 'utf8', timeout: 25000 });
    const error = result.error ? (result.error.code ?? result.error.name ?? 'error') : null;
    publish('reply.json', [
      result.status,
      result.stdout ?? '',
      result.stderr ?? '',
      { signal: result.signal ?? null, error },
    ]);
  }
}, 25);
