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
  isIdle: () => existsSync('idle'),
  shutdown: () => {
    queued = true;
    appendFileSync('shutdowns', session + '\n');
  },
};
const emit = event => {
  for (const handler of handlers.get(event) ?? []) handler({}, ctx);
};
const publish = (name, value) => {
  writeFileSync(name + '.tmp', JSON.stringify(value));
  renameSync(name + '.tmp', name);
};
const { default: register } = await import(pathToFileURL(adapter));
register(pi);
emit('session_start');
publish('native.json', {
  session, model, effort, role, brief, pid: process.pid,
  agent: role.split('/').at(-1).slice(0, -3),
  home: process.env.PI_CODING_AGENT_DIR,
  tty: Boolean(process.stdin.isTTY && process.stdout.isTTY),
  inherited: Object.hasOwn(process.env, 'FIXTURE_EXTRA'),
});

const expires = Date.now() + 40_000;
const timer = setInterval(() => {
  if (existsSync('stop') || (queued && existsSync('allow-exit')) || Date.now() > expires) {
    clearInterval(timer);
    emit('session_shutdown');
    return;
  }
  if (existsSync('switch')) session = readFileSync('switch', 'utf8');
  if (existsSync('command.json')) {
    renameSync('command.json', 'command.used');
    const args = JSON.parse(readFileSync('command.used', 'utf8'));
    const result = spawnSync(python, ['-I', '-m', 'slimemold', ...args], { encoding: 'utf8', timeout: 5000 });
    publish('reply.json', [result.status, result.stdout, result.stderr]);
  }
}, 25);
