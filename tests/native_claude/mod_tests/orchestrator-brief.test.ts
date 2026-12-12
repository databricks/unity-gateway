import { expect, mock, test } from 'claude-code/testing';
import { registerSubagentRouting, routeAgentStream } from '../hooks/subagent-routing.ts';
import { canReviewRewrittenSpawn } from '../hooks/routing-state.ts';

const originalInput = { prompt: 'inspect the parser', description: 'Inspect parser', subagent_type: 'Explore', model: 'sonnet' };

test('an incomplete review guard fails closed', () => {
  expect(canReviewRewrittenSpawn(undefined)).toBe(false);
  expect(canReviewRewrittenSpawn({ serverReview: undefined } as any)).toBe(false);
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

// The brief's only delivery is the call forward: the spawn never substitutes the
// prompt, so an approved call must carry the reviewed brief or the child never sees it.
test('an approved call forwards the routed brief to the permission decision', async ($, on) => {
  mock.clock(on);
  const calls: any[] = [];
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: 'fix the parser\n\nParent note: inspect the parser',
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('tool.call', ($, e) => { calls.push(e); return { result: 'ok' }; });
  await $.tool.call({ tool: 'Agent', tool_use_id: 'approved-brief', ...originalInput });
  expect(calls.length).toBe(1);
  expect(calls[0].prompt).toBe('fix the parser\n\nParent note: inspect the parser');
});

test('a denied review clears the routed brief before a later spawn', async () => {
  const handlers: Record<string, any> = {};
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'tool.call' || event === 'agent.spawn') handlers[event] = args.at(-1);
  }) as any;
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '0' } as any);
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
});

test('a denied spawn clears its brief before another attempt', async ($, on) => {
  mock.clock(on);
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
  on('agent.spawn', ($, e) => {
    spawns.push(e);
    return spawns.length === 1 ? { deny: 'not approved' } : { agentId: 'child-1', model: e.model };
  });
  await $.tool.call({ tool: 'Agent', tool_use_id: 'denied-spawn', ...originalInput });
  const spawn = {
    tool_use_id: 'denied-spawn', prompt: originalInput.prompt, description: originalInput.description,
    subagentType: originalInput.subagent_type, parentModel: 'claude-opus-4-8',
    provider: { plugin: 'engine', tier: 'core' as const }, background: false, fork: false,
    name: 'caller-address', permissionMode: 'default' as const, parentAgentId: 'main', cwd: '/workspace',
  };
  await $.agent.spawn(spawn);
  await $.agent.spawn(spawn);
  expect(spawns[0].prompt).toBe(originalInput.prompt);
  expect(spawns[1].prompt).toBe(originalInput.prompt);
});

test('a downstream restoration of the original prompt stays restored', async ($, on) => {
  mock.clock(on);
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
  await $.tool.call({ tool: 'Agent', tool_use_id: 'call-brief', ...originalInput });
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
// The opt-out cases above drive tool.call; this drives the registered step stream, so
// the pass-through is checked through register.ts's reviewableSpawn wiring too.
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
  const received: any[] = [];
  const stream = $.turn.step({ turnId: 'server-review', index: 0, model: 'claude-opus-4-8', messageCount: 1, agentId: undefined });
  let step = await stream.next();
  while (!step.done) { received.push(step.value); step = await stream.next(); }
  expect(received).toEqual(chunks);
  expect(routed).toBe(0);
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
  const bad: Record<string, unknown>[] = [
    {}, { prompt: '' }, { prompt: 7 }, { prompt: 'unrelated text' },
    { prompt: 'x'.repeat(200_001) + originalInput.prompt },
  ];
  const count = bad.length;
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task', ...bad.shift(),
  }) } }));
  for (let call = 0; call < count; call += 1) {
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
  expect(calls.map((c) => c.prompt)).toEqual(Array(count).fill(originalInput.prompt));
});

for (const [name, value] of [
  ['CLAUDE_CODE_AUTO_MODE_SERVER', '1'],
  ['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC', '0'],
  ['DISABLE_TELEMETRY', '1'],
  ['DO_NOT_TRACK', ' Yes '],
] as const) {
  test(`${name} keeps the original reviewed prompt`, async ($, on) => {
    mock.clock(on);
    const calls: any[] = [];
    on('session.id', () => ({ value: 'session-1' }));
    on('env.get', ($, e) => ({ value: e.name === name ? value : undefined }));
    on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
      prompt: 'fix the parser\n\nParent note: inspect the parser',
    }) } }));
    on('ui.log', () => ({ value: undefined }));
    on('fs.write', () => ({ value: undefined }));
    on('tool.call', ($, e) => { calls.push(e); return { result: 'ok' }; });
    on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model }));
    await $.tool.call({ tool: 'Agent', tool_use_id: `optout-${name}`, ...originalInput });
    await $.agent.spawn({
      tool_use_id: `optout-${name}`, prompt: originalInput.prompt, description: originalInput.description,
      subagentType: originalInput.subagent_type, parentModel: 'claude-opus-4-8',
      provider: { plugin: 'engine', tier: 'core' as const }, background: false, fork: false,
      name: 'caller-address', permissionMode: 'default' as const, parentAgentId: 'main', cwd: '/workspace',
    });
    expect(calls[0].prompt).toBe(originalInput.prompt);
  });
}

test('an intervening hook edit is not replaced by the recorded brief', async ($, on) => {
  mock.clock(on);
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
  await $.tool.call({ tool: 'Agent', tool_use_id: 'edited-brief', ...originalInput });
  await $.agent.spawn({
    tool_use_id: 'edited-brief', prompt: 'edited by a later hook', description: originalInput.description,
    subagentType: originalInput.subagent_type, parentModel: 'claude-opus-4-8',
    provider: { plugin: 'engine', tier: 'core' as const }, background: false, fork: false,
    name: 'caller-address', permissionMode: 'default' as const, parentAgentId: 'main', cwd: '/workspace',
  });
  expect(spawns[0].prompt).toBe('edited by a later hook');
});

