import assert from 'node:assert/strict';
import { createConnection } from 'node:net';
import { test } from 'node:test';
import { register } from '../src/slimemold/adapters/pi.ts';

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
