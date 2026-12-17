import { expect, test } from 'claude-code/testing';

// Kept apart from subagent-routing.test.ts: the harness caps each file's run at 30 seconds.
// The mod passes the router's reason through unchanged.
const reason = 'an installed skill is directing this session; use its own agents or general-purpose';
const originalInput = { prompt: 'inspect the parser', description: 'Inspect parser', subagent_type: 'Explore', model: 'sonnet' };

async function drainParentTurn($: any, turnId: string, index = 1): Promise<void> {
  const stream = $.turn.step({
    turnId, index, model: 'parent-model', messageCount: 3, agentId: undefined,
  });
  while (!(await stream.next()).done) { /* the rewrite routes the calls as the stream drains */ }
}

test('a router refusal denies the spawn without running it', async ($, on) => {
  const calls: any[] = [];
  on('session.id', () => ({ value: 'session-1' }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ deny: reason }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('ui.render', () => ({ type: 'Text', props: {}, children: ['original Agent row'] }));
  on('tool.call', ($, e) => { calls.push(e); return { result: 'ok' }; });
  const answer = await $.tool.call({ tool: 'Agent', tool_use_id: 'call-refused', ...originalInput, subagent_type: 'ug-smart-router:sonnet' });
  expect(answer).toEqual({ deny: reason });
  expect(calls.length).toBe(0);
});

test('a refusal recorded on the stream rewrite path still denies the spawn at tool.call', async ($, on) => {
  const call = { prompt: 'Check the parser.', description: 'Check parser', subagent_type: 'ug-smart-router:sonnet' };
  let routerCalls = 0;
  let hostCalls = 0;
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', ($, e) => ({ value: e.name === 'UCODE_AGENT_LABELS_DIR' ? '/plugin-data' : undefined }));
  on('process.run', () => { routerCalls += 1; return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ deny: reason }) } }; });
  on('ui.log', () => ({ value: undefined }));
  on('tool.call', () => { hostCalls += 1; return { result: 'launched' }; });
  on('turn.step', async function* ($, e) {
    yield { kind: 'tool', index: 0, id: 'refused-stream-0', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(call) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await drainParentTurn($, 'refused-stream', 0);
  expect(routerCalls).toBe(1);
  expect(await $.tool.call({ tool: 'Agent', tool_use_id: 'refused-stream-0', ...call })).toEqual({ deny: reason });
  expect(routerCalls).toBe(1);
  expect(hostCalls).toBe(0);
});

test('a refusal without a tool_use_id still denies the spawn', async ($, on) => {
  let hostCalls = 0;
  on('session.id', () => ({ value: 'session-1' }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ deny: reason }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('tool.call', () => { hostCalls += 1; return { result: 'launched' }; });
  expect(await $.tool.call({ tool: 'Agent', ...originalInput, subagent_type: 'ug-smart-router:sonnet' })).toEqual({ deny: reason });
  expect(hostCalls).toBe(0);
});

test('an aborted turn drops its refusal, and the retried call is routed again', async ($, on) => {
  const call = { prompt: 'Check the parser.', description: 'Check parser', subagent_type: 'ug-smart-router:sonnet' };
  let routerCalls = 0;
  let hostCalls = 0;
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', ($, e) => ({ value: e.name === 'UCODE_AGENT_LABELS_DIR' ? '/plugin-data' : undefined }));
  on('process.run', () => { routerCalls += 1; return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ deny: 'refused' }) } }; });
  on('ui.log', () => ({ value: undefined }));
  on('turn.complete', () => ({ text: '' }));
  on('tool.call', () => { hostCalls += 1; return { result: 'launched' }; });
  on('turn.step', async function* ($, e) {
    yield { kind: 'tool', index: 0, id: 'aborted-0', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(call) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await drainParentTurn($, 'aborted-refusal', 0);
  await $.turn.complete({ answer: '', isAborted: true });
  // The refusal and its attempted mark are evicted together, so the retry consults the router.
  expect(await $.tool.call({ tool: 'Agent', tool_use_id: 'aborted-0', ...call })).toEqual({ deny: 'refused' });
  expect(routerCalls).toBe(2);
  expect(hostCalls).toBe(0);
});

test('a repeated tool.call for a refused spawn stays refused', async ($, on) => {
  const call = { prompt: 'Check the parser.', description: 'Check parser', subagent_type: 'ug-smart-router:sonnet' };
  let routerCalls = 0;
  let hostCalls = 0;
  on('session.id', () => ({ value: 'session-1' }));
  on('process.run', () => { routerCalls += 1; return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ deny: 'refused' }) } }; });
  on('ui.log', () => ({ value: undefined }));
  on('tool.call', () => { hostCalls += 1; return { result: 'launched' }; });
  expect(await $.tool.call({ tool: 'Agent', tool_use_id: 'repeat-0', ...call })).toEqual({ deny: 'refused' });
  expect(await $.tool.call({ tool: 'Agent', tool_use_id: 'repeat-0', ...call })).toEqual({ deny: 'refused' });
  expect(routerCalls).toBe(1);
  expect(hostCalls).toBe(0);
});

test('a child agent that aborts keeps its parent\'s pending refusal', async ($, on) => {
  const call = { prompt: 'Check the parser.', description: 'Check parser', subagent_type: 'ug-smart-router:sonnet' };
  let routerCalls = 0;
  let hostCalls = 0;
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', ($, e) => ({ value: e.name === 'UCODE_AGENT_LABELS_DIR' ? '/plugin-data' : undefined }));
  on('process.run', () => { routerCalls += 1; return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ deny: 'refused' }) } }; });
  on('ui.log', () => ({ value: undefined }));
  on('turn.complete', () => ({ text: '' }));
  on('tool.call', () => { hostCalls += 1; return { result: 'launched' }; });
  on('turn.step', async function* ($, e) {
    yield { kind: 'tool', index: 0, id: 'parent-0', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(call) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await drainParentTurn($, 'parent-refusal', 0);
  await $.turn.complete({ answer: '', isAborted: true, agentId: 'child-1' });
  expect(await $.tool.call({ tool: 'Agent', tool_use_id: 'parent-0', ...call })).toEqual({ deny: 'refused' });
  expect(routerCalls).toBe(1);
  expect(hostCalls).toBe(0);
});

test('a completed turn drops its refusals, and a later call with that id is routed again', async ($, on) => {
  const call = { prompt: 'Check the parser.', description: 'Check parser', subagent_type: 'ug-smart-router:sonnet' };
  let routerCalls = 0;
  let hostCalls = 0;
  on('session.id', () => ({ value: 'session-1' }));
  on('process.run', () => { routerCalls += 1; return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ deny: 'refused' }) } }; });
  on('ui.log', () => ({ value: undefined }));
  on('turn.complete', () => ({ text: '' }));
  on('tool.call', () => { hostCalls += 1; return { result: 'launched' }; });
  expect(await $.tool.call({ tool: 'Agent', tool_use_id: 'done-0', ...call })).toEqual({ deny: 'refused' });
  await $.turn.complete({ answer: '', isAborted: false });
  expect(await $.tool.call({ tool: 'Agent', tool_use_id: 'done-0', ...call })).toEqual({ deny: 'refused' });
  expect(routerCalls).toBe(2);
  expect(hostCalls).toBe(0);
});
