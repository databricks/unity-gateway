import { expect, mock, test } from 'claude-code/testing';
import { registerSubagentRouting, rememberSessionUserPrompt, routeAgentStream, servingRootModel } from '../hooks/subagent-routing.ts';
import { carriesInspectionText } from '../hooks/background-wait.ts';
import { canReviewRewrittenSpawn, hasReviewGate } from '../hooks/routing-state.ts';

const originalInput = { prompt: 'inspect the parser', description: 'Inspect parser', subagent_type: 'Explore', model: 'sonnet' };

async function reviewedStreamInput(engine: any, input: Record<string, unknown>, id: string): Promise<any> {
  async function* source() {
    yield { kind: 'tool', index: 0, id, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(input) };
    yield { kind: 'stop' };
  }
  const routing = { ...engine, reviewableSpawn: async () => true, reviewableRewrite: engine.reviewableRewrite ?? (async () => true), routingEnabled: async () => true };
  const chunks: any[] = [];
  for await (const chunk of routeAgentStream(routing, {}, source())) chunks.push(chunk);
  return JSON.parse(chunks.find((chunk) => chunk.kind === 'input').json);
}

async function registeredStreamInput($: any, turnId: string): Promise<any> {
  const stream = $.turn.step({ turnId, index: 0, model: 'claude-opus-4-8', messageCount: 1, agentId: undefined });
  const chunks: any[] = [];
  let step = await stream.next();
  while (!step.done) { chunks.push(step.value); step = await stream.next(); }
  return JSON.parse(chunks.find((chunk) => chunk.kind === 'input').json);
}

test('an incomplete or absent review guard fails closed and opt-outs normalize', () => {
  expect(canReviewRewrittenSpawn({ serverReview: undefined } as any)).toBe(false);
  expect(canReviewRewrittenSpawn(undefined)).toBe(false);
  const absent = { serverReview: undefined, nonessentialTraffic: undefined, telemetry: undefined, doNotTrack: undefined };
  expect(canReviewRewrittenSpawn(absent)).toBe(true);
  expect(canReviewRewrittenSpawn({ ...absent, doNotTrack: ' Yes ' })).toBe(false);
});

test('a missing review guard leaves the original stream unchanged', async () => {
  const chunks = [
    { kind: 'tool', index: 0, id: 'guard-missing', name: 'Agent' },
    { kind: 'input', index: 0, json: JSON.stringify(originalInput) },
  ];
  async function* original() { for (const chunk of chunks) yield chunk; }
  const received = [];
  for await (const chunk of routeAgentStream({}, {}, original())) received.push(chunk);
  expect(received).toEqual(chunks);
});

test('a missing review guard preserves a source stream failure', async () => {
  async function* original() { throw new Error('source failed'); }
  let message = '';
  try {
    for await (const _chunk of routeAgentStream({}, {}, original())) { /* consume */ }
  } catch (error) {
    message = String(error);
  }
  expect(message).toContain('source failed');
});

test('an unavailable review environment keeps the original prompt', async () => {
  const handlers: Record<string, any> = {};
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'tool.call') handlers[event] = args.at(-1);
  }) as any;
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '0' } as any);
  rememberSessionUserPrompt('fix the parser');
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    env: { get: async (name: string) => {
      if (['CLAUDE_CODE_AUTO_MODE_SERVER', 'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC',
        'DISABLE_TELEMETRY', 'DO_NOT_TRACK'].includes(name)) {
        throw new Error('environment unavailable');
      }
      return undefined;
    } },
    process: { run: async () => ({ exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
      prompt: 'fix the parser\n\nParent note: inspect the parser',
    }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  let forwarded: any;
  await handlers['tool.call'](engine,
    { tool: 'Agent', tool_use_id: 'guard-error', ...originalInput },
    async (event: any) => { forwarded = event; return { result: 'ok' }; });
  expect(forwarded.prompt).toBe(originalInput.prompt);
});

test('the local review receives the composed brief from the stream', async () => {
  const handlers: Record<string, any> = {};
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'tool.call') handlers[event] = args.at(-1);
  }) as any;
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' } as any);
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    env: { get: async () => undefined },
    process: { run: async () => ({ exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
      prompt: 'fix the parser\n\nParent note: inspect the parser',
    }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  rememberSessionUserPrompt('fix the parser');
  const reviewed = await reviewedStreamInput(engine, originalInput, 'approved-brief');
  expect(reviewed.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  let forwarded: any;
  await handlers['tool.call'](engine, { tool: 'Agent', tool_use_id: 'approved-brief', ...reviewed },
    async (event: any) => { forwarded = event; return { result: 'ok' }; });
  expect(forwarded.prompt).toBe(reviewed.prompt);
});

test('the reviewed stream rejects a brief from an earlier user prompt', async () => {
  const capture = (() => {}) as any;
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' } as any);
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    env: { get: async () => undefined },
    process: { run: async () => ({ exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
      prompt: 'fix the parser\n\nParent note: inspect the parser',
    }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  rememberSessionUserPrompt('a different request');
  const reviewed = await reviewedStreamInput(engine, originalInput, 'stale-brief');
  expect(reviewed.prompt).toBe(originalInput.prompt);
});

test('an approved stream brief reaches the permission decision and child', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  const calls: any[] = [];
  const spawns: any[] = [];
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: 'fix the parser\n\nParent note: inspect the parser',
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('tool.call', ($, e) => { calls.push(e); return { result: 'ok' }; });
  on('agent.spawn', ($, e) => { spawns.push(e); return { agentId: 'child-1', model: e.model }; });
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: 'approved-brief', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify({ ...originalInput, model: undefined }) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const reviewed = await registeredStreamInput($, 'brief-turn');
  expect(reviewed.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  await $.tool.call({ tool: 'Agent', tool_use_id: 'approved-brief', ...reviewed });
  expect(calls.length).toBe(1);
  expect(calls[0].prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  await $.agent.spawn({
    tool_use_id: 'approved-brief', prompt: calls[0].prompt, description: originalInput.description,
    subagentType: originalInput.subagent_type, parentModel: 'claude-opus-4-8',
    provider: { plugin: 'engine', tier: 'core' }, background: false, fork: false,
    name: 'caller-address', permissionMode: 'default', parentAgentId: 'main', cwd: '/workspace',
  });
  expect(spawns[0].prompt).toBe(calls[0].prompt);
  expect(spawns[0].prompt.endsWith(originalInput.prompt)).toBe(true);
  expect(spawns[0].model).toBe('system.ai.claude-sonnet-5');
});

test('a denied review clears the routed brief before a later spawn', async () => {
  const handlers: Record<string, any> = {};
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'tool.call' || event === 'agent.spawn') handlers[event] = args.at(-1);
  }) as any;
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '0' } as any);
  rememberSessionUserPrompt('fix the parser');
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    env: { get: async () => undefined },
    process: { run: async () => ({ exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
      prompt: 'fix the parser\n\nParent note: inspect the parser',
    }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const result = await handlers['tool.call'](engine,
    { tool: 'Agent', tool_use_id: 'denied-brief', ...originalInput },
    async () => ({ deny: 'not approved' }));
  expect(result.deny).toBe('not approved');
  let spawned: any;
  await handlers['agent.spawn'](engine,
    { tool_use_id: 'denied-brief', prompt: originalInput.prompt },
    async (event: any) => { spawned = event; return { agentId: 'child-1', model: event.model }; });
  expect(spawned.prompt).toBe(originalInput.prompt);
  let later: any;
  await handlers['tool.call'](engine, { tool: 'Agent', tool_use_id: 'denied-brief', ...originalInput },
    async (event: any) => { later = event; return { result: 'ok' }; });
  expect(later.prompt).toBe(originalInput.prompt);
});

test('a denied spawn clears its brief before another attempt', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  const spawns: any[] = [];
  on('session.id', () => ({ value: 'session-1' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: 'fix the parser\n\nParent note: inspect the parser',
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  const calls: any[] = [];
  on('tool.call', ($, e) => { calls.push(e); return { result: 'ok' }; });
  on('agent.spawn', ($, e) => {
    spawns.push(e);
    return spawns.length === 1 ? { deny: 'not approved' } : { agentId: 'child-1', model: e.model };
  });
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: 'denied-spawn', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const reviewed = await registeredStreamInput($, 'deny-turn');
  expect(reviewed.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  const spawn = {
    tool_use_id: 'denied-spawn', prompt: reviewed.prompt, description: originalInput.description,
    subagentType: originalInput.subagent_type, parentModel: 'claude-opus-4-8',
    provider: { plugin: 'engine', tier: 'core' as const }, background: false, fork: false,
    name: 'caller-address', permissionMode: 'default' as const, parentAgentId: 'main', cwd: '/workspace',
  };
  await $.agent.spawn(spawn);
  await $.tool.call({ tool: 'Agent', tool_use_id: 'denied-spawn', ...originalInput });
  expect(calls.at(-1).prompt).toBe(originalInput.prompt);
  await $.agent.spawn({ ...spawn, prompt: originalInput.prompt });
  expect(spawns[0].prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  expect(spawns[1].prompt).toBe(originalInput.prompt);
});

test('a downstream restoration of the original prompt stays restored', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  const spawns: any[] = [];
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: 'fix the parser\n\nParent note: inspect the parser',
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('tool.call', () => ({ result: 'ok' }));
  on('agent.spawn', ($, e) => { spawns.push(e); return { agentId: 'child-1', model: e.model }; });
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: 'call-brief', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify({ ...originalInput, model: undefined }) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const reviewed = await registeredStreamInput($, 'restore-turn');
  expect(reviewed.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  await $.tool.call({ tool: 'Agent', tool_use_id: 'call-brief', ...reviewed, prompt: originalInput.prompt });
  await $.agent.spawn({
    tool_use_id: 'call-brief', prompt: originalInput.prompt, description: originalInput.description,
    subagentType: originalInput.subagent_type, parentModel: 'claude-opus-4-8',
    provider: { plugin: 'engine', tier: 'core' as const }, background: false, fork: false,
    name: 'caller-address', permissionMode: 'default' as const, parentAgentId: 'main', cwd: '/workspace',
  });
  // The spawn carries the restored original prompt; the routed model still applies,
  // but the brief the guard reviewed never overwrites the effective input again.
  expect(spawns[0].prompt).toBe(originalInput.prompt);
  expect(spawns[0].model).toBe('system.ai.claude-sonnet-5');
});
test('a call without usable routed brief text keeps its own prompt', async ($, on) => {
  mock.clock(on);
  const calls: any[] = [];
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', () => ({ value: undefined }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model }));
  on('tool.call', ($, e) => { calls.push(e); return { result: 'ok' }; });
  const bad: Record<string, unknown>[] = [{}, { prompt: '' }, { prompt: 7 }, { prompt: 'unrelated text' }, { prompt: 'other task\n\nParent note: inspect the parser' }];
  const shapes = bad.length;
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task', ...bad.shift(),
  }) } }));
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  await $.prompt.submit({ text: 'fix the parser' });
  for (let call = 0; call < shapes; call += 1) {
    await $.tool.call({ tool: 'Agent', tool_use_id: `call-kept-${call}`, ...originalInput });
    await $.agent.spawn({
      tool_use_id: `call-kept-${call}`, prompt: originalInput.prompt, description: originalInput.description,
      subagentType: originalInput.subagent_type, parentModel: 'claude-opus-4-8',
      provider: { plugin: 'engine', tier: 'core' as const }, background: false, fork: false,
      name: 'caller-address', permissionMode: 'default' as const, parentAgentId: 'main', cwd: '/workspace',
    });
  }
  // The spawn never substitutes the prompt, so the forwarded call is the delivery:
  // per bad shape it carries the parent's own prompt, never a broken brief.
  expect(calls.map((c) => c.prompt)).toEqual(Array(shapes).fill(originalInput.prompt));
});

for (const [name, value] of [
  ['CLAUDE_CODE_AUTO_MODE_SERVER', '1'],
  ['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC', '0'],
  ['DISABLE_TELEMETRY', '1'],
  ['DO_NOT_TRACK', ' Yes '],
] as const) {
  test(`${name} keeps the original reviewed prompt`, {
    options: { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
  }, async ($, on) => {
    mock.clock(on);
    let routed = 0;
    on('env.get', ($, e) => ({ value: e.name === name ? value : undefined }));
    on('session.id', () => ({ value: 'session-1' }));
    on('session.model', () => ({ value: 'root' }));
    on('process.run', () => { routed += 1; return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'sonnet', rationale: '', prompt: 'fix the parser\n\nParent note: inspect the parser',
    }) } }; });
    on('turn.step', async function* ($, e) {
      yield { kind: 'tool', index: 0, id: `optout-${name}`, name: 'Agent' };
      yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
      yield { kind: 'stop', stopReason: 'tool_use', usage: null };
      return { turnId: e.turnId, index: e.index, answer: '', toolUses: [{ name: 'Agent', input: originalInput }], stopReason: 'tool_use', usage: null };
    });
    const chunks: any[] = [];
    for await (const chunk of $.turn.step({ turnId: `optout-${name}`, index: 0, model: 'root', messageCount: 1 })) chunks.push(chunk);
    expect(JSON.parse(chunks.find((chunk) => chunk.kind === 'input').json).prompt).toBe(originalInput.prompt);
    expect(routed).toBe(0);
  });
}

test('an intervening hook edit is not replaced by the recorded brief', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  const spawns: any[] = [];
  on('session.id', () => ({ value: 'session-1' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: 'fix the parser\n\nParent note: inspect the parser',
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('tool.call', () => ({ result: 'ok' }));
  on('agent.spawn', ($, e) => { spawns.push(e); return { agentId: 'child-1', model: e.model }; });
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: 'edited-brief', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const reviewed = await registeredStreamInput($, 'edit-turn');
  expect(reviewed.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  await $.agent.spawn({
    tool_use_id: 'edited-brief', prompt: 'edited by a later hook', description: originalInput.description,
    subagentType: originalInput.subagent_type, parentModel: 'claude-opus-4-8',
    provider: { plugin: 'engine', tier: 'core' as const }, background: false, fork: false,
    name: 'caller-address', permissionMode: 'default' as const, parentAgentId: 'main', cwd: '/workspace',
  });
  expect(spawns[0].prompt).toBe('edited by a later hook');
  expect(spawns[0].model).toBe('system.ai.claude-sonnet-5');
});

test('a queued prompt does not displace the running turn request', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  const briefs = [
    'fix the parser\n\nParent note: inspect the parser',
    'write the docs\n\nParent note: inspect the parser',
  ];
  on('session.id', () => ({ value: 'session-1' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('session.model', () => ({ value: 'root' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task', prompt: briefs.shift(),
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model }));
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.complete', () => ({ text: '' }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: e.turnId === 'one' ? 'turn-one-spawn' : 'turn-two-spawn', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    // The second request is submitted while turn one still runs, so it is queued for
    // the next turn rather than displacing the request turn one's briefs quote.
    if (e.turnId === 'one') await $.prompt.submit({ text: 'write the docs' });
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const reviewed = await registeredStreamInput($, 'one');
  expect(reviewed.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  await $.turn.complete({ answer: '', isAborted: false });
  const next = await registeredStreamInput($, 'two');
  expect(next.prompt).toBe('write the docs\n\nParent note: inspect the parser');
});
test('an untaken queued prompt does not displace a later request', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  const briefs = [
    'fix the parser\n\nParent note: inspect the parser',
    'rename the module\n\nParent note: inspect the parser',
  ];
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task', prompt: briefs.shift(),
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model }));
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.complete', () => ({ text: '' }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: e.turnId === 'one' ? 'stale-one-spawn' : 'stale-three-spawn', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    // A queued prompt that never gets its turn must not go stale over a later request.
    if (e.turnId === 'one') await $.prompt.submit({ text: 'write the docs' });
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const first = await registeredStreamInput($, 'one');
  expect(first.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  await $.turn.complete({ answer: '', isAborted: false });
  await $.prompt.submit({ text: 'rename the module' });
  const next = await registeredStreamInput($, 'three');
  expect(next.prompt).toBe('rename the module\n\nParent note: inspect the parser');
});

test('only a prompt carrying the inspection text is the inspection turn', () => {
  const inspection = 'Background work has made no observed progress within its inactivity window: child-1. Inspect these existing agents once.';
  expect(carriesInspectionText(inspection, inspection)).toBe(true);
  // A wrapped or merged copy still carries the inspection, so it is not a user request.
  expect(carriesInspectionText(`First: ${inspection} Then continue.`, inspection)).toBe(true);
  expect(carriesInspectionText('fix the parser', inspection)).toBe(false);
  expect(carriesInspectionText('fix the parser', undefined)).toBe(false);
  expect(carriesInspectionText(undefined, inspection)).toBe(false);
});


test('skipped submissions leave the remembered request in place', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: 'fix the parser\n\nParent note: inspect the parser',
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model }));
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.complete', () => ({ text: '' }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: 'skip-rules-spawn', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  // A meta expansion never reaches the model, and the routed spawn's completion
  // notice answers this turn rather than starting a request of its own, so neither
  // displaces the remembered request.
  await $.prompt.submit({ text: 'a meta expansion', isMeta: true });
  const reviewed = await registeredStreamInput($, 'skip-turn');
  await $.prompt.submit({ text: '<task-notification><task-id>task-1</task-id><tool-use-id>skip-rules-spawn</tool-use-id>done</task-notification>' });
  expect(reviewed.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  expect(reviewed.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
});
test('a blocked submission never displaces the request', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  const briefs = [
    'fix the parser\n\nParent note: inspect the parser',
    'fix the parser\n\nParent note: inspect the parser',
  ];
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task', prompt: briefs.shift(),
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model }));
  on('prompt.submit', (_$, e) => {
    if (e.text === 'block this one') throw new Error('submission blocked');
    return { text: e.text };
  });
  on('turn.complete', () => ({ text: '' }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: `${e.turnId}-spawn`, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const first = await registeredStreamInput($, 'one');
  expect(first.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  await $.turn.complete({ answer: '', isAborted: false });
  // The blocked submission never reached the model, so the task file never saw it
  // and the next turn still answers the earlier request.
  await expect($.prompt.submit({ text: 'block this one' })).rejects.toThrow();
  const next = await registeredStreamInput($, 'two');
  expect(next.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
});

test('a completion notice holds the queue without displacing the request', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  const briefs = [
    'fix the parser\n\nParent note: inspect the parser',
    'fix the parser\n\nParent note: inspect the parser',
    'write the docs\n\nParent note: inspect the parser',
  ];
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task', prompt: briefs.shift(),
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model }));
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.complete', () => ({ text: '' }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: e.turnId === 'one' ? 'note-turn-spawn' : `${e.turnId}-spawn`, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const first = await registeredStreamInput($, 'one');
  expect(first.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  // While turn one still runs, its routed spawn's completion notice and a queued
  // user request both wait, in the order the engine will take them.
  await $.prompt.submit({ text: '<task-notification><task-id>task-1</task-id><tool-use-id>note-turn-spawn</tool-use-id>done</task-notification>' });
  await $.prompt.submit({ text: 'write the docs' });
  await $.turn.complete({ answer: '', isAborted: false });
  // The completion notice's own turn still answers the request that spawned it.
  const notice = await registeredStreamInput($, 'note');
  expect(notice.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  await $.turn.complete({ answer: '', isAborted: false });
  const next = await registeredStreamInput($, 'two');
  expect(next.prompt).toBe('write the docs\n\nParent note: inspect the parser');
});

test('a command submission is the request the task file saves', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: '/fix the parser now\n\nParent note: inspect the parser',
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model }));
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: 'command-turn-spawn', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  // The task file's UserPromptSubmit saves command submissions like any other, so a
  // brief quoting the command's text routes even when no plain prompt was submitted.
  await $.prompt.submit({ text: '/fix the parser now', command: 'fix' });
  const reviewed = await registeredStreamInput($, 'command-turn');
  expect(reviewed.prompt).toBe('/fix the parser now\n\nParent note: inspect the parser');
});

test('a pasted notification is a new request, and no submission keeps briefs closed', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  let routed: string | undefined;
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: routed ?? '<task-notification><task-id>t</task-id><tool-use-id>unrouted-id</tool-use-id>x</task-notification>\n\nParent note: inspect the parser',
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model }));
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: `${e.turnId}-spawn`, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  // With no submission at all, a brief cannot be pinned to any request, so the
  // stream keeps the parent's own prompt.
  const closed = await registeredStreamInput($, 'closed-turn');
  expect(closed.prompt).toBe(originalInput.prompt);
  // Notification text that names no routed spawn is text a person pasted: the task
  // file treats it as a new request, so a brief quoting it routes.
  await $.prompt.submit({ text: '<task-notification><task-id>t</task-id><tool-use-id>unrouted-id</tool-use-id>x</task-notification>' });
  routed = '<task-notification><task-id>t</task-id><tool-use-id>unrouted-id</tool-use-id>x</task-notification>\n\nParent note: inspect the parser';
  const pasted = await registeredStreamInput($, 'pasted-turn');
  expect(pasted.prompt).toBe(routed);
});





test('Auto keeps the original call prompt under local review', async () => {
  const handlers: Record<string, any> = {};
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'tool.call') handlers[event] = args.at(-1);
  }) as any;
  const auto = {
    models: [{ autoModel: 'ug-auto-test', model: 'root', label: 'Root' }],
    model: 'ug-auto-test', mainModel: 'root', storeKey: 'model', description: 'Auto',
  };
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '0' } as any, auto);
  rememberSessionUserPrompt('fix the parser');
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'ug-auto-test' },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    process: { run: async () => ({ exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'sonnet', rationale: '', prompt: 'fix the parser\n\nParent note: inspect the parser',
    }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  let forwarded: any;
  await handlers['tool.call'](engine,
    { tool: 'Agent', tool_use_id: 'auto-reviewed', ...originalInput },
    async (event: any) => { forwarded = event; return { result: 'ok' }; });
  expect(forwarded.prompt).toBe(originalInput.prompt);
  expect(forwarded.model).toBe(originalInput.model);
});

test('the shared review predicate honors every control', () => {
  const guard = { serverReview: '', nonessentialTraffic: '', telemetry: '', doNotTrack: '' };
  expect(canReviewRewrittenSpawn(guard)).toBe(true);
  expect(canReviewRewrittenSpawn({ ...guard, serverReview: '1' })).toBe(false);
  expect(canReviewRewrittenSpawn({ ...guard, nonessentialTraffic: '1' })).toBe(false);
  expect(canReviewRewrittenSpawn({ ...guard, telemetry: '1' })).toBe(false);
  expect(canReviewRewrittenSpawn({ ...guard, doNotTrack: 'yes' })).toBe(false);
  expect(canReviewRewrittenSpawn(undefined)).toBe(false);
});

async function routedRoot(selected: string, auto?: any): Promise<unknown> {
  const handlers: Record<string, any> = {};
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'tool.call') handlers[event] = args.at(-1);
  }) as any;
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '0' } as any, auto);
  rememberSessionUserPrompt('fix the parser');
  let payload: any;
  const engine = {
    session: { id: async () => 'session-1', model: async () => selected },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    process: { run: async (_argv: readonly string[], init: {stdin: string}) => {
      payload = JSON.parse(init.stdin);
      return { exitCode: 0, stderr: '', stdout: JSON.stringify({ model: 'child', rationale: '' }) };
    } },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  await handlers['tool.call'](engine, {tool:'Agent', tool_use_id:'root-test', prompt:'work', subagent_type:'worker'}, async () => ({}));
  return payload.root_model;
}

test('a spawn passes the current native root to routing', async () => {
  expect(await routedRoot('current-root')).toBe('current-root');
});

test('an Auto spawn passes the saved serving root to routing', async () => {
  const auto = { staticModel:'ug-auto-row', variant:'saved-main', models:[{autoModel:'ug-auto-row', model:'default-main'}] };
  expect(await routedRoot('ug-auto-row', auto)).toBe('saved-main');
});


test('unresolved Auto aliases are never used as serving roots', () => {
  const auto = { model: 'ug-auto-known', mainModel: 'real', storeKey: 'main', description: 'Auto', models: [{ autoModel: 'ug-auto-known', model: 'real', label: 'Real' }] };
  expect(servingRootModel('ug-auto-known', auto)).toBe('real');
  expect(servingRootModel('ug-auto-unknown', auto)).toBe(null);
  expect(servingRootModel('ug-auto-unknown')).toBe(null);
  expect(servingRootModel('real', auto)).toBe('real');
});

test('a brief must end with the complete delimited parent assignment', async () => {
  const handlers: Record<string, any> = {};
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'tool.call') handlers[event] = args.at(-1);
  }) as any;
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' } as any);
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    env: { get: async () => undefined },
    process: { run: async () => ({ exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'sonnet', rationale: '', prompt: 'please fix it elsewhere\n\nParent note: unrelated',
    }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const reviewed = await reviewedStreamInput(engine, { prompt: 'fix it', subagent_type: 'worker' }, 'boundary');
  expect(reviewed.prompt).toBe('fix it');
});

test('the permission input is never changed after review', async () => {
  const handlers: Record<string, any> = {};
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'tool.call' || event === 'agent.spawn') handlers[event] = args.at(-1);
  }) as any;
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '0' } as any);
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    env: { get: async () => undefined },
    process: { run: async () => ({ exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'opus', rationale: 'Small task',
      prompt: 'fix the parser\n\nParent note: inspect the parser',
    }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  let forwarded: any;
  await handlers['tool.call'](engine,
    { tool: 'Agent', tool_use_id: 'already-reviewed', ...originalInput },
    async (event: any) => { forwarded = event; return { result: 'ok' }; });
  expect(forwarded.prompt).toBe(originalInput.prompt);
  let launched: any;
  await handlers['agent.spawn'](engine, { tool_use_id: 'already-reviewed', model: 'sonnet' },
    async (event: any) => { launched = event; return { agentId: 'child-1', model: event.model }; });
  expect(launched.model).toBe('opus');
});

test('a routed call with no visible change keeps its original JSON', async () => {
  registerSubagentRouting((() => {}) as any, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '0' } as any);
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    reviewableSpawn: async () => true, routingEnabled: async () => true,
    process: { run: async () => ({ exitCode: 0, stderr: '', stdout: JSON.stringify({ model: 'sonnet', rationale: '' }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const original = '{ "prompt": "inspect", "subagent_type": "worker" }';
  async function* source() {
    yield { kind: 'tool', index: 0, id: 'unchanged', name: 'Agent' };
    yield { kind: 'input', index: 0, json: original };
    yield { kind: 'stop' };
  }
  const chunks: any[] = [];
  for await (const chunk of routeAgentStream(engine, {}, source())) chunks.push(chunk);
  expect(chunks.find((chunk) => chunk.kind === 'input').json).toBe(original);
});

test('review gate requires both permission decisions to ask', () => {
  expect(hasReviewGate('ask', 'ask')).toBe(true);
  expect(hasReviewGate('allow', 'ask')).toBe(false);
  expect(hasReviewGate('ask', 'allow')).toBe(false);
  expect(hasReviewGate('allow', 'allow')).toBe(false);
  expect(hasReviewGate(undefined, undefined)).toBe(false);
});

test('the registered stream checks and launches the reviewed brief', {
  options: { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  const checks: any[] = [];
  const spawns: any[] = [];
  const brief = 'fix the parser\n\nParent note: inspect the parser';
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('env.get', () => ({ value: undefined }));
  on('tool.check', ($, e) => { checks.push(e.input); return { decision: 'ask' }; });
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'sonnet', rationale: '', prompt: brief,
  }) } }));
  on('tool.call', () => ({ result: 'ok' }));
  on('agent.spawn', ($, e) => { spawns.push(e); return { agentId: 'child-1', model: e.model }; });
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.step', async function* ($, e) {
    yield { kind: 'tool', index: 0, id: 'reviewed-native', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [{ name: 'Agent', input: originalInput }], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const chunks: any[] = [];
  for await (const chunk of $.turn.step({ turnId: 'reviewed-native', index: 0, model: 'root', messageCount: 1 })) chunks.push(chunk);
  const reviewed = JSON.parse(chunks.find((chunk) => chunk.kind === 'input').json);
  expect(checks.map((input) => input.prompt).sort()).toEqual([brief, originalInput.prompt].sort());
  expect(reviewed.prompt).toBe(brief);
  await $.tool.call({ tool: 'Agent', tool_use_id: 'reviewed-native', ...reviewed });
  await $.agent.spawn({
    tool_use_id: 'reviewed-native', prompt: reviewed.prompt, description: reviewed.description,
    subagentType: reviewed.subagent_type, parentModel: 'root', provider: { plugin: 'engine', tier: 'core' },
    background: false, fork: false, permissionMode: 'auto', cwd: '/workspace',
  });
  expect(spawns[0].prompt).toBe(brief);
});


test('description-only routing keeps its heading without permission checks', async () => {
  registerSubagentRouting((() => {}) as any, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' } as any);
  let checks = 0;
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    reviewableRewrite: async () => { checks += 1; return false; },
    process: { run: async () => ({ exitCode: 0, stderr: '', stdout: JSON.stringify({ model: 'sonnet', rationale: '' }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }) }, ui: { invalidate() {}, log() {} },
  };
  const result = await reviewedStreamInput(engine, originalInput, 'description-only');
  expect(result.prompt).toBe(originalInput.prompt);
  expect(result.description).not.toBe(originalInput.description);
  expect(checks).toBe(0);
});

test('permission checks for parallel briefs run concurrently', async () => {
  registerSubagentRouting((() => {}) as any, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' } as any);
  rememberSessionUserPrompt('user request');
  const events: string[] = [];
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    reviewableSpawn: async () => true, routingEnabled: async () => true,
    reviewableRewrite: async (_tool: string, input: any) => { events.push(input.prompt + ':start'); await Promise.resolve(); events.push(input.prompt + ':end'); return true; },
    process: { run: async (_command: string[], init: {stdin: string}) => {
      const input = JSON.parse(init.stdin).tool_input;
      return { exitCode: 0, stderr: '', stdout: JSON.stringify({ model: 'sonnet', rationale: '', prompt: `user request\n\nParent note: ${input.prompt}` }) };
    } },
    clock: { now: () => 0, every: () => ({ cancel() {} }) }, ui: { invalidate() {}, log() {} },
  };
  async function* source() {
    for (let i = 0; i < 2; i += 1) {
      yield { kind: 'tool', index: i, id: `parallel-${i}`, name: 'Agent' };
      yield { kind: 'input', index: i, json: JSON.stringify({ prompt: `work${i}`, subagent_type: 'worker' }) };
    }
    yield { kind: 'stop' };
  }
  for await (const _chunk of routeAgentStream(engine, {}, source())) { /* consume */ }
  expect(events).toEqual(['work0:start', 'work1:start', 'work0:end', 'work1:end']);
});

test('resuming a child does not wait for a pending root publication', async () => {
  const handlers: Record<string, any> = {};
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'tool.call') handlers[event] = args.at(-1);
  }) as any;
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'] } as any, undefined, () => new Promise(() => {}));
  let forwarded = false;
  const call = handlers['tool.call']({}, { tool: 'Agent', tool_use_id: 'resume', resume: 'child', prompt: 'continue' },
    async () => { forwarded = true; return { result: 'ok' }; });
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(forwarded).toBe(true);
  await call;
});

const legacyHook = { type: 'command', command: '/bin/ug claude-router-hook route-subagent --host example' };
for (const [label, settings, registered] of [
  ['absent', { hooks: { PreToolUse: [] } }, false],
  ['matching', { hooks: { PreToolUse: [{ matcher: 'Agent|Task', hooks: [legacyHook] }] } }, true],
  ['unrelated matcher', { hooks: { PreToolUse: [{ matcher: 'Bash', hooks: [legacyHook] }] } }, false],
  ['disabled', { disableAllHooks: true, hooks: { PreToolUse: [{ matcher: 'Agent|Task', hooks: [legacyHook] }] } }, false],
  ['mod command', { hooks: { PreToolUse: [{ matcher: 'Agent|Task', hooks: [{ type: 'command', command: '/bin/ug claude-router-hook route-subagent-mod' }] }] } }, false],
] as const) {
  test(`only a registered legacy routing hook requests deduplication (${label})`, async () => {
    let hook: any;
    let request: any;
    registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
      { routeCommand: ['/bin/ug'] } as any);
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' }, env: { get: async () => undefined },
      settings: { read: async () => settings },
      process: { run: async (_command: string[], init: {stdin: string}) => {
        request = JSON.parse(init.stdin);
        return { exitCode: 0, stderr: '', stdout: JSON.stringify({ model: 'sonnet', rationale: '' }) };
      } },
      clock: { now: () => 0, every: () => ({ cancel() {} }) }, ui: { invalidate() {}, log() {} },
    };
    await hook(engine, { tool: 'Agent', tool_use_id: 'tool-1', prompt: 'inspect', subagent_type: 'worker' }, async () => ({ result: 'ok' }));
    expect(request._legacy_hook_registered).toBe(registered);
  });
}

test('a registered stream reports its matching legacy hook', {
  options: { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  let request: any;
  on('session.id', () => ({ value: 's1' }));
  on('session.model', () => ({ value: 'root' }));
  on('env.get', () => ({ value: undefined }));
  on('settings.read', () => ({ value: { hooks: { PreToolUse: [{ matcher: 'Agent|Task', hooks: [legacyHook] }] } } }));
  on('process.run', (_$, e) => { request = JSON.parse(e.init?.stdin as string); return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ model: 'sonnet', rationale: '' }) } }; });
  on('ui.log', () => ({ value: undefined }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: 'legacy-stream', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  for await (const _chunk of $.turn.step({ turnId: 'legacy-stream', index: 0, model: 'root', messageCount: 1 })) { /* consume */ }
  expect(request._legacy_hook_registered).toBe(true);
});

test('the same call routes once while root publication is pending', async () => {
  let hook: any;
  let release!: () => void;
  const barrier = new Promise<void>((resolve) => { release = resolve; });
  let requests = 0;
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'] } as any, undefined, () => barrier);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' }, env: { get: async () => undefined },
    process: { run: async () => { requests += 1; return { exitCode: 0, stderr: '', stdout: JSON.stringify({ model: 'sonnet', rationale: '' }) }; } },
    clock: { now: () => 0, every: () => ({ cancel() {} }) }, ui: { invalidate() {}, log() {} },
  };
  const input = { tool: 'Agent', tool_use_id: 'same', prompt: 'inspect', subagent_type: 'worker' };
  const calls = [hook(engine, input, async () => ({ result: 'ok' })), hook(engine, input, async () => ({ result: 'ok' }))];
  release();
  await Promise.all(calls);
  expect(requests).toBe(1);
});

test('an Auto call skipped while routing is off can route after enable', async () => {
  let hook: any;
  let requests = 0;
  let enabled = '0';
  const auto = { models: [{ autoModel: 'ug-auto-test', model: 'root', label: 'Root' }], model: 'ug-auto-test', mainModel: 'root', storeKey: 'model', description: 'Auto' };
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'] } as any, auto);
  const engine = {
    session: { id: async () => 's1', model: async () => 'ug-auto-test' },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? enabled : undefined },
    process: { run: async () => { requests += 1; return { exitCode: 0, stderr: '', stdout: JSON.stringify({ model: 'sonnet', rationale: '' }) }; } },
    clock: { now: () => 0, every: () => ({ cancel() {} }) }, ui: { invalidate() {}, log() {} },
  };
  const input = { tool: 'Agent', tool_use_id: 'same', prompt: 'inspect', subagent_type: 'worker' };
  await hook(engine, input, async () => ({ result: 'ok' }));
  expect(requests).toBe(0);
  enabled = '1';
  await hook(engine, input, async () => ({ result: 'ok' }));
  expect(requests).toBe(1);
});

test('a composed brief preserves the call model and overrides the spawn model', async () => {
  const handlers: Record<string, any> = {};
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'tool.call' || event === 'agent.spawn') handlers[event] = args.at(-1);
  }) as any;
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' } as any);
  rememberSessionUserPrompt('fix the parser');
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    env: { get: async () => undefined },
    process: { run: async () => ({ exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'opus', rationale: '', prompt: 'fix the parser\n\nParent note: inspect the parser',
    }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const reviewed = await reviewedStreamInput(engine, originalInput, 'explicit-reviewed');
  let forwarded: any;
  await handlers['tool.call'](engine,
    { tool: 'Agent', tool_use_id: 'explicit-reviewed', ...reviewed },
    async (event: any) => { forwarded = event; return { result: 'ok' }; });
  expect(forwarded.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  expect(forwarded.model).toBe('sonnet');
  let launched: any;
  await handlers['agent.spawn'](engine, { tool_use_id: 'explicit-reviewed', model: 'sonnet' },
    async (event: any) => { launched = event; return { agentId: 'child-1', model: event.model }; });
  expect(launched.model).toBe('opus');
});

test('a route without a decision keeps its original JSON', async () => {
  registerSubagentRouting((() => {}) as any, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' } as any);
  let calls = 0;
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    reviewableSpawn: async () => true, routingEnabled: async () => true,
    process: { run: async () => { calls += 1; return { exitCode: 0, stderr: '', stdout: '' }; } },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const original = '{ "prompt": "inspect", "subagent_type": "worker" }';
  async function* source() {
    yield { kind: 'tool', index: 0, id: 'unchanged', name: 'Agent' };
    yield { kind: 'input', index: 0, json: original };
    yield { kind: 'stop' };
  }
  const chunks: any[] = [];
  for await (const chunk of routeAgentStream(engine, {}, source())) chunks.push(chunk);
  expect(chunks.find((chunk) => chunk.kind === 'input').json).toBe(original);
  expect(calls).toBe(1);
});


test('malformed routed briefs keep the reviewed stream prompt', async () => {
  registerSubagentRouting((() => {}) as any, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' } as any);
  const bad: Record<string, unknown>[] = [{}, { prompt: '' }, { prompt: 7 }, { prompt: 'unrelated text' }];
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    env: { get: async () => undefined },
    process: { run: async () => ({ exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'sonnet', rationale: '', ...bad.shift(),
    }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  for (let i = 0; i < 4; i++) {
    const reviewed = await reviewedStreamInput(engine, originalInput, `malformed-${i}`);
    expect(reviewed.prompt).toBe(originalInput.prompt);
  }
  expect(bad.length).toBe(0);
});

for (const [name, value] of [
  ['CLAUDE_CODE_AUTO_MODE_SERVER', '1'],
  ['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC', '0'],
  ['DISABLE_TELEMETRY', '1'],
  ['DO_NOT_TRACK', ' Yes '],
] as const) {
  test(`${name} keeps the original reviewed prompt`, {
    options: { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
  }, async ($, on) => {
    mock.clock(on);
    let routed = 0;
    on('env.get', ($, e) => ({ value: e.name === name ? value : undefined }));
    on('session.id', () => ({ value: 'session-1' }));
    on('session.model', () => ({ value: 'root' }));
    on('process.run', () => { routed += 1; return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'sonnet', rationale: '', prompt: 'fix the parser\n\nParent note: inspect the parser',
    }) } }; });
    on('turn.step', async function* ($, e) {
      yield { kind: 'tool', index: 0, id: `optout-${name}`, name: 'Agent' };
      yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
      yield { kind: 'stop', stopReason: 'tool_use', usage: null };
      return { turnId: e.turnId, index: e.index, answer: '', toolUses: [{ name: 'Agent', input: originalInput }], stopReason: 'tool_use', usage: null };
    });
    const chunks: any[] = [];
    for await (const chunk of $.turn.step({ turnId: `optout-${name}`, index: 0, model: 'root', messageCount: 1 })) chunks.push(chunk);
    expect(JSON.parse(chunks.find((chunk) => chunk.kind === 'input').json).prompt).toBe(originalInput.prompt);
    expect(routed).toBe(0);
  });
}
// The registered step stream must honor the same review guard as tool.call.
test('a server-review launch passes the registered step stream through unchanged', async ($, on) => {
  mock.clock(on);
  const chunks = [
    { kind: 'tool', index: 0, id: 'stream-guard', name: 'Agent' },
    { kind: 'input', index: 0, json: JSON.stringify(originalInput) },
    { kind: 'stop', stopReason: 'tool_use', usage: null },
  ];
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', ($, e) => ({ value: e.name === 'CLAUDE_CODE_AUTO_MODE_SERVER' ? '1' : undefined }));
  let routed = 0;
  on('process.run', () => { routed += 1; return { value: { exitCode: 0, stderr: '', stdout: '{}' } }; });
  on('ui.log', () => ({ value: undefined }));
  on('turn.step', async function* ($, e) {
    for (const chunk of chunks) yield chunk;
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  await $.prompt.submit({ text: 'fix the parser' });
  const received: any[] = [];
  const stream = $.turn.step({ turnId: 'server-review', index: 0, model: 'claude-opus-4-8', messageCount: 1, agentId: undefined });
  let step = await stream.next();
  while (!step.done) { received.push(step.value); step = await stream.next(); }
  expect(received).toEqual(chunks);
  expect(routed).toBe(0);
});

test('a launch without server review routes the registered step stream', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  on('tool.check', () => ({ decision: 'ask' }));
  const chunks = [
    { kind: 'tool', index: 0, id: 'stream-route', name: 'Agent' },
    { kind: 'input', index: 0, json: JSON.stringify(originalInput) },
    { kind: 'stop', stopReason: 'tool_use', usage: null },
  ];
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', () => ({ value: undefined }));
  let routed = 0;
  on('process.run', () => { routed += 1; return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: 'fix the parser\n\nParent note: inspect the parser',
  }) } }; });
  on('ui.log', () => ({ value: undefined }));
  on('turn.step', async function* ($, e) {
    for (const chunk of chunks) yield chunk;
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  await $.prompt.submit({ text: 'fix the parser' });
  const received: any[] = [];
  const stream = $.turn.step({ turnId: 'stream-control', index: 0, model: 'claude-opus-4-8', messageCount: 1, agentId: undefined });
  let step = await stream.next();
  while (!step.done) { received.push(step.value); step = await stream.next(); }
  expect(received[0]).toEqual(chunks[0]);
  expect(JSON.parse(received[1].json).description).not.toBe(originalInput.description);
  expect(received[2]).toEqual(chunks[2]);
  expect(routed).toBe(1);
});
