import assert from 'node:assert/strict';
import { createConnection } from 'node:net';
import { test } from 'node:test';
import { observeLaunch, register, registerSporeClose } from '../src/slimemold/adapters/pi.ts';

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
      }, 1);
  });
  const keepAlive = setInterval(() => {}, 100);
  try {
    handlers.session_start({}, ctx);
    await polled;
    handlers.session_shutdown();
    current = 'replacement';
    handlers.session_start({}, ctx);
    finishCheck('a'.repeat(32));
    await new Promise(resolve => setTimeout(resolve, 10));
    assert.deepEqual({ checks, closed }, { checks: 1, closed: 0 });
  } finally {
    handlers.session_shutdown();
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
      }, 1);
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
    handlers.session_shutdown();
    clearInterval(keepAlive);
  }
});
