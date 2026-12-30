import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { createConnection } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import loadAdapter, {
  observeLaunch,
  register,
  registerExactModel,
  registerSporeClose,
} from '../../../src/slimemold/adapters/pi.ts';

for (const outcome of ['success','wrong receipt','failed tool','rebound','session switch','cleanup before result']) {
  test(outcome, {timeout: 3000}, async () => {
    const handlers = {}, binding = {pid:process.pid,session:'one',agent:'test',start:'now'};
    let stops = 0, verifies = 0;
    const ctx = {sessionManager:{getSessionId:()=>binding.session},shutdown:()=>{ stops++; }};
    register({on:(e,fn)=>{handlers[e]=fn;}}, '/trusted/python', async () => { verifies++; return {...binding}; });
    const call={toolCallId:'call',toolName:'bash',input:{command:'slimemold exit'}};
    try {
      await handlers.tool_call(call,ctx);
      assert.match(call.input.command, /'\/trusted\/python' -I -m slimemold exit$/);
      const path=call.input.command.match(/^SLIMEMOLD_EXIT_ADAPTER=(\S+)/)[1];
      const body=await new Promise((ok,fail)=>{
        let data='';const conn=createConnection(path,()=>conn.write('{"event":"request"}\n'));
        conn.on('data',b=>{data+=b;});conn.on('error',fail);conn.on('end',()=>ok(JSON.parse(data)));
      });
      if(outcome==='cleanup before result') handlers.tool_execution_end(call);
      if(outcome==='session switch') { handlers.session_shutdown(); binding.session='two'; }
      if(outcome==='rebound') binding.agent='other';
      const result={...call,isError:outcome==='failed tool',content:[{type:'text',text:`slimemold exit: requested ${outcome==='wrong receipt'?'other':body.receipt}`}]};
      if(outcome==='rebound') assert.equal((await handlers.tool_result(result,ctx)).isError,true);
      else await handlers.tool_result(result,ctx);
      handlers.tool_execution_end(call);
      await handlers.tool_result(result,ctx);
      assert.equal(stops,outcome==='success'?1:0);
      if(outcome==='success') assert.equal(verifies,2);
    } finally { handlers.session_shutdown(); }
  });
}

test('a Pi process records one member and notes its own exit', () => {
  const handlers = {}, notes = [], exits = [];
  observeLaunch({on: (name, fn) => { handlers[name] = fn; }},
    (...args) => { notes.push(args); }, end => { exits.push(end); });
  handlers.session_start({}, {sessionManager: {getSessionId: () => 'first'}});
  handlers.session_start({}, {sessionManager: {getSessionId: () => 'changed'}});
  assert.deepEqual(notes, [['start', 'first']]);
  assert.equal(exits.length, 1);
  exits[0]();
  assert.deepEqual(notes, [['start', 'first'], ['end']]);
});

test('a session replacement during receipt verification cannot close either session', { timeout: 1000 }, async () => {
  const handlers = {};
  const session = 'a342a07c-5be6-4305-ba2a-c0109f4890ce';
  let current = session;
  let finishCheck;
  let closed = 0;
  let checks = 0;
  const ctx = {
    sessionManager: { getSessionId: () => current },
    isIdle: () => true,
    shutdown: () => { closed++; },
  };
  const polled = new Promise(resolve => {
    registerSporeClose({ on: (name, handler) => { handlers[name] = handler; } },
      'spore-' + session.replaceAll('-', ''), observed => {
        checks++;
        assert.equal(observed, session);
        return new Promise(reply => { finishCheck = reply; resolve(); });
      }, { interval: 1 });
  });
  const keepAlive = setInterval(() => {}, 100);
  try {
    handlers.session_start({}, ctx);
    await polled;
    handlers.session_shutdown({ reason: 'resume' });
    current = 'replacement';
    handlers.session_start({}, ctx);
    finishCheck('a'.repeat(32));
    await new Promise(resolve => setTimeout(resolve, 10));
    assert.deepEqual({ checks, closed }, { checks: 1, closed: 0 });
  } finally {
    handlers.session_shutdown({ reason: 'quit' });
    clearInterval(keepAlive);
  }
});

test('a Pi spore waits for idle before requesting its own shutdown', { timeout: 1000 }, async () => {
  const handlers = {};
  const session = 'a342a07c-5be6-4305-ba2a-c0109f4890ce';
  const receipt = 'b'.repeat(32);
  let observations = 0;
  let closed = 0;
  const acknowledged = new Promise(resolve => {
    registerSporeClose({ on: (name, handler) => { handlers[name] = handler; } },
      'spore-' + session.replaceAll('-', ''), async (_session, ack) => {
        if (ack) resolve({ observations, closed, ack });
        return receipt;
      }, { interval: 1 });
  });
  const keepAlive = setInterval(() => {}, 100);
  try {
    handlers.session_start({}, {
      sessionManager: { getSessionId: () => session },
      isIdle: () => ++observations > 1,
      shutdown: () => { closed++; },
    });
    assert.deepEqual(await acknowledged, { observations: 3, closed: 1, ack: receipt });
  } finally {
    handlers.session_shutdown({ reason: 'quit' });
    clearInterval(keepAlive);
  }
});

test('a managed Pi start hands its home to the launch record', {timeout: 5000}, async () => {
  const root = mkdtempSync(join(tmpdir(), 'slimemold-pi-home-'));
  const python = join(root, 'python'), seen = join(root, 'seen');
  writeFileSync(python, `#!/bin/sh\nprintf '%s' "$PI_CODING_AGENT_DIR $5" > '${seen}.part'\nmv '${seen}.part' '${seen}'\n`, {mode: 0o700});
  const before = {...process.env}, exits = process.listeners('exit');
  Object.assign(process.env, {
    SLIMEMOLD_PYTHON: python, PI_CODING_AGENT_DIR: '/homes/pi',
    SLIMEMOLD_LAUNCH_ID: '1'.repeat(32), SLIMEMOLD_LAUNCH_AGENT: 'alder',
    PRATFALL_RUN_LOG: '/fixture/runs.jsonl',
  });
  try {
    const handlers = {};
    loadAdapter({ on: (name, handler) => { (handlers[name] ??= []).push(handler); } });
    for (const start of handlers.session_start) start({}, {sessionManager: {getSessionId: () => 'one'}});
    const deadline = Date.now() + 4000;
    while (!existsSync(seen) && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 10));
    assert.equal(readFileSync(seen, 'utf8'), '/homes/pi pi');
    assert.equal(process.env.PRATFALL_RUN_LOG, '/fixture/runs.jsonl');
  } finally {
    for (const added of process.listeners('exit').filter(one => !exits.includes(one))) process.off('exit', added);
    for (const name of ['SLIMEMOLD_PYTHON', 'PI_CODING_AGENT_DIR', 'PRATFALL_RUN_LOG']) {
      if (name in before) process.env[name] = before[name]; else delete process.env[name];
    }
    rmSync(root, {recursive: true, force: true});
  }
});

test('an unmanaged Pi session can switch and fork', async () => {
  const handlers = {};
  loadAdapter({ on: (name, handler) => { handlers[name] = handler; } });
  const ctx = { sessionManager: { getSessionId: () => '8a01c911-2778-4b9e-9aaa-f6194ca9cb26' } };
  handlers.session_start?.({ reason: 'startup' }, ctx);
  for (const event of ['session_before_switch', 'session_before_fork']) {
    const verdict = await handlers[event]?.({ type: event }, ctx);
    const next = verdict?.cancel ? 'original' : 'replacement';
    assert.equal(next, 'replacement');
  }
});

for (const reason of ['quit', 'reload']) {
  test('a late native transition is still cancelled after ' + reason, () => {
    const handlers = {};
    const session = 'a342a07c-5be6-4305-ba2a-c0109f4890ce';
    const state = {};
    const ctx = { sessionManager: { getSessionId: () => session } };
    registerSporeClose({ on: (name, handler) => { handlers[name] = handler; } },
      'spore-' + session.replaceAll('-', ''), async () => '', { state });
    handlers.session_start({ reason: 'startup' }, ctx);
    handlers.session_shutdown({ reason });
    assert.deepEqual(handlers.session_before_fork({}, {
      get hasUI() { throw Error('Pi runner invalidated'); },
    }), { cancel: true });
  });
}

for (const obstacle of ['turn started during lookup', 'unreadable store']) {
  test('Pi retries a blocked receipt lookup: ' + obstacle, {timeout: 2000}, async t => {
    const handlers = {};
    const session = 'a342a07c-5be6-4305-ba2a-c0109f4890ce';
    const receipt = 'f'.repeat(32);
    let idle = true, lookups = 0, shutdowns = 0;
    const retried = new Promise(resolve => {
      registerSporeClose({on: (name, handler) => {handlers[name] = handler;}},
        'spore-' + session.replaceAll('-', ''), async (_session, ack) => {
          if (ack) {resolve(ack); return ack;}
          if (++lookups === 1) {
            if (obstacle === 'unreadable store') throw Error('unreadable');
            idle = false;
          }
          return receipt;
        }, {interval: 1});
    });
    const ctx = {
      sessionManager: {getSessionId: () => session},
      isIdle: () => { const before = idle; idle = true; return before; },
      shutdown: () => {shutdowns++;},
    };
    const keepAlive = setInterval(() => {}, 100);
    t.after(() => {
      handlers.session_shutdown({reason: 'quit'});
      clearInterval(keepAlive);
    });
    handlers.session_start({}, ctx);
    assert.equal(await retried, receipt);
    assert.deepEqual({lookups, shutdowns}, {lookups: 2, shutdowns: 1});
  });
}

test('exact-model check reads extension flags on first session_start regardless of reason and writes ready marker on match', () => {
  const dir = mkdtempSync(join(tmpdir(), 'pi-exact-'));
  try {
    const cases = [
      { name: 'match-resume', reason: 'resume', actual: { provider: 'openrouter', id: 'org/model:high' }, expected: 0 },
      { name: 'match-startup', reason: 'startup', actual: { provider: 'openrouter', id: 'org/model:high' }, expected: 0 },
      { name: 'wrong-id', reason: 'resume', actual: { provider: 'openrouter', id: 'org/model' }, expected: 1 },
      { name: 'wrong-provider', reason: 'startup', actual: { provider: 'anthropic', id: 'org/model:high' }, expected: 1 },
      { name: 'missing-model', reason: 'resume', actual: undefined, expected: 1 },
    ];
    for (const { name, reason, actual, expected } of cases) {
      const ready = join(dir, `${name}.ready`);
      const values = new Map([
        ['slimemold-exact-model', 'openrouter/org/model:high'],
        ['slimemold-fork-ready', ready],
      ]);
      const handlers = {}, flags = [], failures = [], state = { checked: false };
      registerExactModel(
        {
          registerFlag: (flagName, opts) => { flags.push([flagName, opts.type]); },
          getFlag: flagName => values.get(flagName),
          on: (eventName, fn) => { handlers[eventName] = fn; },
        },
        message => { failures.push(message); },
        state,
      );
      assert.deepEqual(flags, [
        ['slimemold-exact-model', 'string'],
        ['slimemold-fork-ready', 'string'],
      ]);
      handlers.session_start({ reason }, { model: actual });
      assert.equal(failures.length, expected);
      assert.equal(existsSync(ready), expected === 0);
      if (expected === 0) assert.equal(readFileSync(ready, 'utf8'), `${process.pid}\n`);
      // Later session_start (e.g. reload or model switch) is ignored once checked.
      handlers.session_start({ reason: 'reload' }, { model: { provider: 'other', id: 'other' } });
      assert.equal(failures.length, expected);
    }
    const target = join(dir, 'target');
    const link = join(dir, 'link.ready');
    writeFileSync(target, 'old');
    symlinkSync(target, link);
    const handlers = {}, failures = [];
    const linkValues = new Map([['slimemold-exact-model', 'p/m'], ['slimemold-fork-ready', link]]);
    registerExactModel(
      { getFlag: flagName => linkValues.get(flagName), on: (eventName, fn) => { handlers[eventName] = fn; } },
      message => { failures.push(message); },
      { checked: false },
    );
    handlers.session_start({ reason: 'startup' }, { model: { provider: 'p', id: 'm' } });
    assert.equal(failures.length, 1);
    assert.equal(readFileSync(target, 'utf8'), 'old');
    const idleHandlers = {}, idleFailures = [];
    registerExactModel(
      { getFlag: () => undefined, on: (eventName, fn) => { idleHandlers[eventName] = fn; } },
      message => { idleFailures.push(message); },
      { checked: false },
    );
    idleHandlers.session_start({ reason: 'startup' }, { model: undefined });
    assert.equal(idleFailures.length, 0);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
