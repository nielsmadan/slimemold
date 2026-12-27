import assert from 'node:assert/strict';
import { test } from 'node:test';
import { registerJoin } from '../../../src/slimemold/adapters/pi.ts';

const session = 'fc0813c6-0581-4add-a42b-2841da123f04';
const handle = `spore-${session.replaceAll('-', '')}`;
const other = '469f0aad-3969-46d4-b597-90e5ca959024';
const joinCall = ['callboard', ['join', handle, '--native-session', session, '--json']];
const moveCall = ['callboard', ['join', handle, '--json']];

const joined = (route = session) => ({ code: 0, stdout: JSON.stringify(
  { schema_version: 1, status: 'ok', participant: { handle, kind: 'agent', route } }) });
const refused = (code, error, route) => ({ code, stdout: JSON.stringify(
  { schema_version: 1, status: 'error', error: { code: error }, requested_route: route }) });
const aliased = refused(1, 'handle_taken', session);

function launch({ reply = joined(), assigned = handle, expected = session } = {}) {
  const handlers = new Map(), calls = [];
  process.env.SLIMEMOLD_SPORE_SESSION = expected;
  if (assigned) process.env.SLIMEMOLD_SPORE_HANDLE = assigned;
  registerJoin({
    on: (event, handler) => { handlers.set(event, handler); },
    exec: async (command, args) => {
      calls.push([command, args]);
      if (reply instanceof Error) throw reply;
      return Array.isArray(reply) ? reply[calls.length - 1] : reply;
    },
  });
  assert.deepEqual(Object.keys(process.env).filter(name => name.startsWith('SLIMEMOLD_SPORE_')), []);
  return {
    calls,
    listeners: handlers.size,
    start: reason => handlers.get('session_start')({ reason }),
    turn: async id => (await handlers.get('before_agent_start')(
      {}, { sessionManager: { getSessionId: () => id } }))?.message.content,
  };
}

test('the first turn of the original session joins once', async () => {
  const run = launch();
  run.start('startup');
  assert.match(await run.turn(session), /joined as .* Wait for the startup challenge/);
  assert.equal(await run.turn(session), undefined);
  assert.deepEqual(run.calls, [joinCall]);
});

test('a session that already joined under another name moves to its handle', async () => {
  const run = launch({ reply: [aliased, joined()] });
  run.start('startup');
  assert.match(await run.turn(session), /joined as .* Wait for the startup challenge/);
  assert.deepEqual(run.calls, [joinCall, moveCall]);
});

test('a handle that another session holds is reported after one try to move', async () => {
  for (const second of [aliased, joined(other)]) {
    const run = launch({ reply: [aliased, second] });
    run.start('startup');
    assert.match(await run.turn(session), /Automatic registration failed/);
    assert.deepEqual(run.calls, [joinCall, moveCall]);
  }
});

test('another session, or a handle of another launch, is reported and not joined', async () => {
  for (const [options, id] of [[{}, other], [{}, ''], [{ expected: other }, other]]) {
    const run = launch(options);
    run.start('startup');
    assert.match(await run.turn(id), /could not match the assigned Pi session/);
    assert.deepEqual(run.calls, []);
  }
});

test('a session after the first start never joins', async () => {
  for (const reason of ['new', 'resume', 'fork', 'reload', 'startup']) {
    const run = launch();
    run.start('startup');
    run.start(reason);
    assert.equal(await run.turn(session), undefined);
    assert.deepEqual(run.calls, []);
  }
});

test('a session that is not a dispatched worker is left alone', () => {
  assert.equal(launch({ assigned: '' }).listeners, 0);
});

test('a failed join is explained once', async () => {
  for (const [reply, expected] of [
    [refused(1, 'identity_not_found'), /identity_not_found/],
    [refused(1, 'handle_taken'), /handle_taken/],
    [refused(1, 'handle_taken', other), /handle_taken/],
    [refused(2, 'usage'), /rejected --native-session/],
    [refused(1, 'Not a code!'), /unverified Callboard reply/],
    [joined(other), /unverified Callboard reply/],
    [{ code: 1, stdout: '' }, /invalid or missing Callboard reply/],
    [new Error('fixture'), /could not run Callboard/],
  ]) {
    const run = launch({ reply });
    run.start('startup');
    assert.match(await run.turn(session), expected);
    await run.turn(session);
    assert.deepEqual(run.calls, [joinCall]);
  }
});
