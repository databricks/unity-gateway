import { expect, mock, test as nativeTest } from 'claude-code/testing';
import { BRIEF_NOT_ATTACHED_DENY, isRoutedTaskNotification, noteSpawnedToolUse, registerSubagentRouting, rememberSessionUserPrompt as rememberLegacyPrompt, routeAgentStream, servingRootModel } from '../hooks/subagent-routing.ts';
import { carriesInspectionText } from '../hooks/background-wait.ts';
import { register } from '../hooks/register.ts';
import { canReviewRewrittenSpawn, hasReviewGate } from '../hooks/routing-state.ts';
import { incident } from './spawn-incident-fixture.ts';

const originalInput = { prompt: 'inspect the parser', description: 'Inspect parser', subagent_type: 'worker', model: 'sonnet' };
let fixtureTask: string | undefined;
let fixtureQueue: (string | undefined)[] = [];
let fixtureActive = false;
let fixtureTurn: string | undefined;
let fixtureSpawns = new Set<string>();
function rememberSessionUserPrompt(text: string): void {
  fixtureTask = text;
  rememberLegacyPrompt(text);
}

const test = ((name: string, ...rest: any[]) => {
  const body = rest.at(-1);
  const options = rest.length === 2 ? rest[0] : undefined;
  const wrapped = async ($: any, on: any) => {
    fixtureTask = undefined;
    fixtureQueue = [];
    fixtureActive = false;
    fixtureTurn = undefined;
    fixtureSpawns = new Set();
    if (body.length < 2 || /fresh session|resumed session recognizes|turning orchestration off/.test(name)) return body($, on);
    let envRead: any;
    let fileRead: any;
    on('env.get', ($: any, e: any, next: any) => e.name === 'UCODE_SESSION_ENV_FILE'
      ? { value: '/session/env.json' } : envRead ? envRead($, e, next) : { value: undefined });
    on('fs.read', ($: any, e: any, next: any) => e.path.includes('/orchestrator-task-')
      ? fixtureTask === undefined ? { deny: 'no task' } : { value: fixtureTask }
      : fileRead ? fileRead($, e, next) : { value: '{}' });
    const fixtureOn = (event: string, ...args: any[]) => {
      const handler = args.at(-1);
      if (event === 'env.get') { envRead = handler; return; }
      if (event === 'fs.read') { fileRead = handler; return; }
      if (event === 'prompt.submit') args[args.length - 1] = async ($: any, e: any, next: any) => {
        const result = await handler($, e, next);
        if (result?.drop !== undefined || e.isMeta) return result;
        const text = typeof result?.text === 'string' ? result.text : e.text;
        const notice = /^\s*<task-notification>\s*<task-id>[^<]+<\/task-id>\s*<tool-use-id>([A-Za-z0-9_-]+)<\/tool-use-id>[\s\S]*<\/task-notification>\s*$/.exec(text);
        const aux = notice && fixtureSpawns.has(notice[1]) || e.origin?.kind === 'plugin'
          && e.origin.name === 'ug-smart-router' && !e.origin.asUser && text.startsWith('Background work has made no observed progress');
        if (fixtureActive) fixtureQueue.push(aux ? undefined : text.trim());
        else if (!aux) { fixtureTask = text.trim(); fixtureQueue = []; }
        return result;
      };
      if (event === 'turn.complete') args[args.length - 1] = async ($: any, e: any, next: any) => {
        if (!e.agentId) { fixtureActive = false; fixtureTurn = undefined; if (e.isAborted) fixtureTask = undefined; }
        return handler($, e, next);
      };
      return on(event, ...args);
    };
    return body($, fixtureOn);
  };
  if (options) nativeTest(name, options, wrapped);
  else nativeTest(name, wrapped);
}) as typeof nativeTest;

async function sessionFile(kind: string, sessionId: string): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(sessionId));
  const suffix = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('').slice(0, 32);
  return `/session/orchestrator-${kind}-${suffix}`;
}

async function reviewedStreamInput(engine: any, input: Record<string, unknown>, id: string): Promise<any> {
  async function* source() {
    yield { kind: 'tool', index: 0, id, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(input) };
    yield { kind: 'stop' };
  }
  const routing = { ...engine, readTask: async () => fixtureTask, reviewableSpawn: async () => true, reviewableRewrite: engine.reviewableRewrite ?? (async () => true), routingEnabled: async () => true };
  const chunks: any[] = [];
  for await (const chunk of routeAgentStream(routing, {}, source())) chunks.push(chunk);
  return JSON.parse(chunks.find((chunk) => chunk.kind === 'input').json);
}

async function registeredStepChunks($: any, turnId: string, index = 0): Promise<any[]> {
  if (!fixtureActive || fixtureTurn !== turnId) {
    fixtureActive = true;
    fixtureTurn = turnId;
    const next = fixtureQueue.shift();
    if (next !== undefined) fixtureTask = next;
  }
  const stream = $.turn.step({ turnId, index, model: 'claude-opus-4-8', messageCount: 1, agentId: undefined });
  const chunks: any[] = [];
  let step = await stream.next();
  while (!step.done) { chunks.push(step.value); step = await stream.next(); }
  for (const chunk of chunks) if (chunk.kind === 'tool' && chunk.id) fixtureSpawns.add(chunk.id);
  return chunks;
}

async function registeredStreamInput($: any, turnId: string): Promise<any> {
  const chunks = await registeredStepChunks($, turnId);
  return JSON.parse(chunks.find((chunk) => chunk.kind === 'input').json);
}

// One model step's Agent calls, streamed as the model writes them.
function spawnStep(spawns: [string, Record<string, unknown>][]): any[] {
  const chunks: any[] = [];
  spawns.forEach(([id, input], index) => {
    chunks.push({ kind: 'tool', index, id, name: 'Agent' }, { kind: 'input', index, json: JSON.stringify(input) });
  });
  chunks.push({ kind: 'stop', stopReason: 'tool_use', usage: null });
  return chunks;
}

// Each Agent call of a step as the reviewed stream released it, with its tool_use_id.
function releasedSpawns(chunks: any[]): [string, Record<string, any>][] {
  return chunks.filter((chunk) => chunk.kind === 'tool').map((tool) => [
    tool.id,
    JSON.parse(chunks.find((chunk) => chunk.kind === 'input' && chunk.index === tool.index).json),
  ]);
}

test('an incomplete or absent review guard fails closed and opt-outs normalize', () => {
  expect(canReviewRewrittenSpawn({ serverReview: undefined } as any)).toBe(false);
  expect(canReviewRewrittenSpawn(undefined)).toBe(false);
  const absent = { serverReview: undefined, nonessentialTraffic: undefined, telemetry: undefined, doNotTrack: undefined };
  expect(canReviewRewrittenSpawn(absent)).toBe(true);
  expect(canReviewRewrittenSpawn({ ...absent, doNotTrack: ' Yes ' })).toBe(false);
  // Any set value of the traffic control fails closed, even a disabling-looking one.
  expect(canReviewRewrittenSpawn({ ...absent, nonessentialTraffic: '0' })).toBe(false);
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

test('an unavailable review environment keeps the original prompt', {
  options: { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  let guardReads = 0;
  let routed = 0;
  on('env.get', (_, e) => {
    if (e.name === 'CLAUDE_CODE_AUTO_MODE_SERVER') {
      guardReads += 1;
      return { deny: 'environment unavailable' };
    }
    return { value: undefined };
  });
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('process.run', () => { routed += 1; return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'sonnet', rationale: '', prompt: 'fix the parser\n\nParent note: inspect the parser',
  }) } }; });
  on('turn.step', async function* (_, e) {
    yield { kind: 'tool', index: 0, id: 'guard-error', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [{ name: 'Agent', input: originalInput }], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const chunks: any[] = [];
  for await (const chunk of $.turn.step({ turnId: 'guard-error', index: 0, model: 'root', messageCount: 1 })) chunks.push(chunk);
  expect(JSON.parse(chunks.find((chunk) => chunk.kind === 'input').json).prompt).toBe(originalInput.prompt);
  expect(guardReads > 0).toBe(true);
  expect(routed).toBe(0);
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

test('the reviewed stream rejects a brief that is not the remembered request', async () => {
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
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' } as any);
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
  const afterDenial = await reviewedStreamInput(engine, originalInput, 'denied-brief');
  expect(afterDenial.prompt).toBe(originalInput.prompt);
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
test('a call without usable routed brief text keeps its own prompt', {
  options: { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '0' },
}, async ($, on) => {
  mock.clock(on);
  const calls: any[] = [];
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('settings.read', () => ({ value: {} }));
  on('tool.check', (_, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('env.get', () => ({ value: undefined }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model ?? e.parentModel }));
  on('tool.call', ($, e) => { calls.push(e); return { result: 'ok' }; });
  const bad: Record<string, unknown>[] = [{}, { prompt: '' }, { prompt: 7 }, { prompt: 'unrelated text' }];
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task', ...bad.shift(),
  }) } }));
  for (let call = 0; call < 4; call += 1) {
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
  expect(calls.map((c) => c.prompt)).toEqual(Array(4).fill(originalInput.prompt));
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
    on('prompt.submit', (_$, e) => ({ text: e.text }));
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
    await $.prompt.submit({ text: 'fix the parser' });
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


test('a user copy of the watchdog inspection becomes the request', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  const clock = mock.clock(on);
  const env: Record<string, string | undefined> = { UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_MS: '3000' };
  let inspection = '';
  let inspectionOrigin: unknown;
  let inspectionMarked = false;
  let userMarked = false;
  let brief = 'first request\n\nParent note: inspect the parser';
  on('env.get', (_$, e) => ({ value: env[e.name] }));
  on('env.set', (_$, e) => { env[e.name] = e.value; return { value: undefined }; });
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('session.version', () => ({ value: { version: '2.1.325' } }));
  on('session.start', () => ({ cwd: '/session' }));
  on('agent.list', () => ({ value: [{ id: 'slow', description: 'slow', type: 'worker', status: 'running' }] }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task', prompt: brief,
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model }));
  on('prompt.submit', (_$, e) => {
    if (e.text.startsWith('Background work has made no observed progress')) {
      inspection = e.text;
      inspectionOrigin = e.origin;
      inspectionMarked = env.UCODE_CLAUDE_INSPECTION_TEXT === e.text;
    }
    if (e.text.startsWith('Please analyze this text:')) userMarked = env.UCODE_CLAUDE_INSPECTION_TEXT !== undefined;
    return { text: e.text };
  });
  on('turn.complete', () => ({ text: '' }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: `${e.turnId}-spawn`, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.session.start({ surface: 'terminal', isInteractive: false, cwd: '/session' });
  await $.prompt.submit({ text: 'first request' });
  const first = await registeredStreamInput($, 'inspection-first');
  expect(first.prompt).toBe(brief);
  await $.turn.complete({ answer: '', isAborted: false });
  await clock.advance(5000);
  expect(inspection.length > 0).toBe(true);
  expect(inspectionOrigin).toEqual({ kind: 'plugin', name: 'ug-smart-router' });
  expect(inspectionMarked).toBe(true);
  const request = `Please analyze this text: ${inspection}`;
  await $.prompt.submit({ text: request, asUser: true });
  expect(userMarked).toBe(false);
  brief = `${request}\n\nParent note: inspect the parser`;
  const reviewed = await registeredStreamInput($, 'inspection-copy');
  expect(reviewed.prompt).toBe(brief);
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
    yield { kind: 'tool', index: 0, id: e.turnId === 'skip-turn' ? 'skip-rules-spawn' : `${e.turnId}-spawn`, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  // A meta expansion never reaches the model, so it never displaces the request.
  await $.prompt.submit({ text: 'a meta expansion', isMeta: true });
  const reviewed = await registeredStreamInput($, 'skip-turn');
  expect(reviewed.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  // The routed spawn's completion notice answers this turn rather than starting a
  // request of its own, so the request the next turn's briefs quote is unchanged.
  await $.prompt.submit({ text: '<task-notification><task-id>task-1</task-id><tool-use-id>skip-rules-spawn</tool-use-id>done</task-notification>' });
  await $.turn.complete({ answer: '', isAborted: false });
  const after = await registeredStreamInput($, 'after-notice');
  expect(after.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
});
test('a blocked submission never displaces the request', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  const briefs = [
    'fix the parser\n\nParent note: inspect the parser',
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
    if (e.text === 'deny this one') return { drop: 'not approved' };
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
  // A handler that denies the submission without text also never reaches the model,
  // so the request the next turn's briefs quote is still the earlier one.
  await $.prompt.submit({ text: 'deny this one' });
  const later = await registeredStreamInput($, 'three');
  expect(later.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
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
  let routes = 0;
  let routed: string | undefined;
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => { routes += 1; return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: routed ?? '<task-notification><task-id>t</task-id><tool-use-id>unrouted-id</tool-use-id>x</task-notification>\n\nParent note: inspect the parser',
  }) } }; });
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
  // The router still ran, so the drop is the pinning, not a silent no-route.
  expect(routes).toBe(1);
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
  rememberSessionUserPrompt('please fix it elsewhere');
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
test('review gate requires both permission decisions to ask', () => {
  expect(hasReviewGate('ask', 'ask')).toBe(true);
  expect(hasReviewGate('allow', 'ask')).toBe(false);
  expect(hasReviewGate('ask', 'allow')).toBe(false);
  expect(hasReviewGate('allow', 'allow')).toBe(false);
  expect(hasReviewGate(undefined, undefined)).toBe(false);
});

for (const side of ['original', 'rewritten'] as const) {
  for (const decision of ['allow', 'deny', 'throw'] as const) {
    test(`the registered stream omits the brief when ${side} permission is ${decision}`, {
      options: { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
    }, async ($, on) => {
      mock.clock(on);
      const brief = 'fix the parser\n\nParent note: inspect the parser';
      const checked: string[] = [];
      let routes = 0;
      on('session.id', () => ({ value: 'session-1' }));
      on('session.model', () => ({ value: 'root' }));
      on('env.get', () => ({ value: undefined }));
      on('settings.read', () => ({ value: {} }));
      on('ui.log', () => ({ value: undefined }));
      on('ui.invalidate', () => ({ value: undefined }));
      on('prompt.submit', (_$, e) => ({ text: e.text }));
      on('tool.check', (_, e) => {
        const prompt = (e.input as { prompt: string }).prompt;
        checked.push(prompt);
        const isTarget = (prompt === originalInput.prompt) === (side === 'original');
        if (isTarget && decision === 'throw') throw new Error('permission check unavailable');
        return { decision: isTarget && decision !== 'throw' ? decision : 'ask' };
      });
      on('process.run', () => { routes += 1; return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
        model: 'sonnet', rationale: '', prompt: brief,
      }) } }; });
      on('turn.step', async function* (_, e) {
        yield { kind: 'tool', index: 0, id: `permission-${side}-${decision}`, name: 'Agent' };
        yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
        yield { kind: 'stop', stopReason: 'tool_use', usage: null };
        return { turnId: e.turnId, index: e.index, answer: '', toolUses: [{ name: 'Agent', input: originalInput }], stopReason: 'tool_use', usage: null };
      });
      await $.prompt.submit({ text: 'fix the parser' });
      const chunks: any[] = [];
      for await (const chunk of $.turn.step({ turnId: `permission-${side}-${decision}`, index: 0, model: 'root', messageCount: 1 })) chunks.push(chunk);
      expect(routes).toBe(1);
      expect(checked.sort()).toEqual([brief, originalInput.prompt].sort());
      expect(JSON.parse(chunks.find((chunk) => chunk.kind === 'input').json).prompt).toBe(originalInput.prompt);
    });
  }
}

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
    reviewableSpawn: async () => true, routingEnabled: async () => true, readTask: async () => fixtureTask,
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
      clock: { now: () => 0, every: () => ({ cancel() {} }), after: () => ({ cancel() {} }) }, ui: { invalidate() {}, log() {} },
    };
    await hook(engine, { tool: 'Agent', tool_use_id: 'tool-1', prompt: 'inspect', subagent_type: 'worker' }, async () => ({ result: 'ok' }));
    expect(request._legacy_hook_registered).toBe(registered);
  });
}

for (const failure of ['rejected', 'missing'] as const) {
  test(`a ${failure} legacy settings read keeps deduplication`, async () => {
    let hook: any;
    let request: any;
    registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
      { routeCommand: ['/bin/ug'] } as any);
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' }, env: { get: async () => undefined },
      settings: failure === 'missing' ? undefined : { read: async () => { throw new Error('settings unavailable'); } },
      process: { run: async (_command: string[], init: {stdin: string}) => {
        request = JSON.parse(init.stdin);
        return { exitCode: 0, stderr: '', stdout: JSON.stringify({ model: 'sonnet', rationale: '' }) };
      } },
      clock: { now: () => 0, every: () => ({ cancel() {} }), after: () => ({ cancel() {} }) },
      ui: { invalidate() {}, log() {} },
    };
    await hook(engine, { tool: 'Agent', tool_use_id: 'tool-1', prompt: 'inspect', subagent_type: 'worker' }, async () => ({ result: 'ok' }));
    expect(request._legacy_hook_registered).toBe(true);
  });
}

test('a stalled legacy settings read routes after the five-second deadline', async () => {
  let hook: any;
  let request: any;
  let routerTimeoutMs: number | undefined;
  let now = 0;
  let entered!: () => void;
  const reading = new Promise<void>((resolve) => { entered = resolve; });
  const deadlines: { ms: number; fire: () => void }[] = [];
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'] } as any);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' }, env: { get: async () => undefined },
    settings: { read: async () => { entered(); return new Promise(() => {}); } },
    process: { run: async (_command: string[], init: {stdin: string; timeoutMs: number}) => {
      request = JSON.parse(init.stdin);
      routerTimeoutMs = init.timeoutMs;
      return { exitCode: 0, stderr: '', stdout: JSON.stringify({ model: 'sonnet', rationale: '' }) };
    } },
    clock: { now: () => now, every: () => ({ cancel() {} }), after: (ms: number, fire: () => void) => {
      deadlines.push({ ms, fire: () => { now += ms; fire(); } }); return { cancel() {} };
    } },
    ui: { invalidate() {}, log() {} },
  };
  const call = hook(engine, { tool: 'Agent', tool_use_id: 'tool-1', prompt: 'inspect', subagent_type: 'worker' }, async () => ({ result: 'ok' }));
  await reading;
  expect(deadlines.map((deadline) => deadline.ms)).toEqual([5000]);
  deadlines[0].fire();
  await call;
  expect(request._legacy_hook_registered).toBe(true);
  // The kill limit includes the hook's startup allowance; the logical budget stays five seconds.
  expect(routerTimeoutMs).toBe(8000);
  expect(request._routing_timeout_ms).toBe(5000);
});

for (const stage of ['root', 'settings', 'clock']) {
  test(`a spawn budget interrupted at ${stage} leaves no routing spinner`, async () => {
    let hook: any;
    let render: any;
    let now = 0;
    let settingsReads = 0;
    let rootWaits = 0;
    const logs: string[] = [];
    const timeouts: number[] = [];
    const requests: any[] = [];
    registerSubagentRouting(((event: string, ...args: any[]) => {
      if (event === 'tool.call') hook = args.at(-1);
      if (event === 'ui.render' && args[0]?.component === 'Spinner') render = args.at(-1);
    }) as any, { routeCommand: ['/bin/ug'] } as any, undefined,
    async () => { rootWaits++; now = stage === 'root' ? 10000 : 0; });
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' },
      // The read ends at its own timer, which keeps the marker reserve for the router process.
      settings: { read: async () => { settingsReads++; now = 8000; return {}; } },
      process: { run: async (_: unknown, init: {stdin: string; timeoutMs: number}) => {
        timeouts.push(init.timeoutMs); requests.push(JSON.parse(init.stdin));
        return { exitCode: 0, stderr: '', stdout: '' };
      } },
      clock: {
        now: () => { if (stage === 'clock') throw new Error('unavailable'); return now; },
        after: () => ({ cancel() {} }), every: () => ({ cancel() {} }),
      },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const result = await hook(
      engine,
      { tool: 'Agent', tool_use_id: 'tool-1', prompt: 'inspect', subagent_type: 'worker' },
      async () => ({ result: 'original spawn' }),
    );
    await hook(engine, { tool: 'Agent', tool_use_id: 'tool-1', prompt: 'inspect', subagent_type: 'worker' },
      async () => ({ result: 'original spawn' }));
    expect(rootWaits).toBe(1);
    expect(logs.some((text) => text.includes('using its original settings'))).toBe(false);
    // Without an initial clock the settings read is skipped and the hook marks the call.
    expect(settingsReads).toBe(stage === 'settings' ? 1 : 0);
    // Every stage that leaves the hook running gets the marker reserve, so it writes the
    // per-call marker; the clockless stage keeps its five-second routing window.
    // Kill limits include the hook's startup allowance on top of the logical budget.
    const expectedTimeouts: Record<string, number[]> = { root: [5000], settings: [5000], clock: [8000] };
    expect(timeouts).toEqual(expectedTimeouts[stage]);
    if (stage !== 'settings') expect(requests[0]._legacy_hook_registered).toBe(true);
    if (stage === 'settings') {
      expect([requests[0].tool_use_id, requests[0]._routing_timeout_ms, requests[0]._legacy_hook_registered]).toEqual(['tool-1', 2000, false]);
      expect(requests[0].tool_input.prompt).toBe('inspect');
    }
    expect(result).toEqual({ result: 'original spawn' });
    const spinner = { props: { message: 'Working' } };
    expect(await render(engine, spinner, async (e: any) => e)).toEqual(spinner);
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
  rememberSessionUserPrompt('fix the parser');
  const bad: Record<string, unknown>[] = [{}, { prompt: '' }, { prompt: 7 }, { prompt: 'unrelated text' }, { prompt: 'fix the parser\n\nParent note:' }];
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    env: { get: async () => undefined },
    process: { run: async () => ({ exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'sonnet', rationale: '', ...bad.shift(),
    }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const shapes = bad.length;
  for (let i = 0; i < shapes; i++) {
    const reviewed = await reviewedStreamInput(engine, originalInput, `malformed-${i}`);
    expect(reviewed.prompt).toBe(originalInput.prompt);
  }
  expect(bad.length).toBe(0);
});

test('a rewritten submission is remembered as the text the model runs', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: 'the rewritten request\n\nParent note: inspect the parser',
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model }));
  on('prompt.submit', (_$, e) => ({ text: e.text === 'rewrite me' ? 'the rewritten request' : e.text }));
  on('turn.complete', () => ({ text: '' }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: `${e.turnId}-spawn`, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  // A later hook rewrites the submission before the model runs it; the task file
  // saves the text the model runs, so briefs quote the rewritten request.
  await $.prompt.submit({ text: 'rewrite me' });
  const reviewed = await registeredStreamInput($, 'rewrite-turn');
  expect(reviewed.prompt).toBe('the rewritten request\n\nParent note: inspect the parser');
});

test('a fork spawn its routing gates skip still has its notice recognised', {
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
    yield { kind: 'tool', index: 0, id: `${e.turnId}-spawn`, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(e.turnId === 'fork-turn' ? { ...originalInput, subagent_type: 'fork' } : originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  // The fork call is never routed, so its stream keeps the original prompt, but its
  // completion notice still answers this turn rather than starting a request.
  const forked = await registeredStreamInput($, 'fork-turn');
  expect(forked.prompt).toBe(originalInput.prompt);
  await $.prompt.submit({ text: '<task-notification><task-id>task-1</task-id><tool-use-id>fork-turn-spawn</tool-use-id>done</task-notification>' });
  await $.turn.complete({ answer: '', isAborted: false });
  const after = await registeredStreamInput($, 'after-fork-notice');
  expect(after.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
});

test('a notice that starts with whitespace is still the completion notice', {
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
    yield { kind: 'tool', index: 0, id: e.turnId === 'one' ? 'ws-notice-spawn' : `${e.turnId}-spawn`, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const reviewed = await registeredStreamInput($, 'one');
  expect(reviewed.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  // The engine can wrap the notice in leading whitespace; the task file's rule
  // tolerates it, so the notice still answers this turn rather than starting one.
  await $.prompt.submit({ text: '\n<task-notification><task-id>task-1</task-id><tool-use-id>ws-notice-spawn</tool-use-id>done</task-notification>' });
  await $.turn.complete({ answer: '', isAborted: false });
  const after = await registeredStreamInput($, 'after-ws-notice');
  expect(after.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
});

test('an aborted turn forgets its request and takes the queued prompt', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('env.get', () => ({ value: undefined }));
  let brief = 'fix the parser\n\nParent note: inspect the parser';
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task', prompt: brief,
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model }));
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.complete', () => ({ text: '' }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: e.turnId === 'one' ? 'abort-queue-spawn' : `${e.turnId}-spawn`, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const reviewed = await registeredStreamInput($, 'one');
  expect(reviewed.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  await $.prompt.submit({ text: 'write the docs' });
  await $.turn.complete({ answer: '', isAborted: true });
  brief = 'write the docs\n\nParent note: inspect the parser';
  const after = await registeredStreamInput($, 'after-abort');
  expect(after.prompt).toBe(brief);
});

test('the remembered request survives a reshaped chain answer', async () => {
  const handlers: Record<string, any> = {};
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'prompt.submit' || event === 'tool.call' || event === 'agent.spawn') handlers[event] = args.at(-1);
  }) as any;
  register(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' } as any);
  const brief = 'the reshaped request\n\nParent note: inspect the parser';
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'root' },
    env: { get: async () => undefined },
    settings: { read: async () => ({}) },
    fs: { read: async () => '{}', write: async () => {} },
    process: { run: async () => ({ exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'system.ai.claude-sonnet-5', rationale: 'Small task', prompt: brief,
    }) }) },
    clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  // A chain that answers with no shape of its own falls back to the event's text,
  // so the submission is still the request its briefs quote.
  await handlers['prompt.submit'](engine, { text: 'the reshaped request' }, async (event: any) => { fixtureTask = event.text; return undefined; });
  const reviewed = await reviewedStreamInput(engine, originalInput, 'reshaped-brief');
  expect(reviewed.prompt).toBe(brief);
});
test('a fresh session has no request to pin briefs to', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  let sessionId = 'session-1';
  on('session.id', () => ({ value: sessionId }));
  on('session.model', () => ({ value: 'root' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  let savedTask = '';
  const taskFile = await sessionFile('task', sessionId);
  on('env.get', (_$, e) => ({ value: e.name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : undefined }));
  on('fs.read', (_$, e) => ({ value: e.path === taskFile ? savedTask : '{}' }));
  let brief = 'first request\n\nParent note: inspect the parser';
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task', prompt: brief,
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  on('agent.spawn', ($, e) => ({ agentId: 'child-1', model: e.model }));
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.complete', () => ({ text: '' }));
  on('session.end', () => ({ sessionId: 'session-1' }));
  on('session.start', () => ({ cwd: '/session' }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: `${e.turnId}-spawn`, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  // A fresh registration is a fresh session: with no submission, a brief has no
  // request to be pinned to, so it is dropped and the original prompt stands.
  const closed = await registeredStreamInput($, 'fresh-turn');
  expect(closed.prompt).toBe(originalInput.prompt);
  await $.turn.complete({ answer: '', isAborted: false });
  for (const reason of ['clear', 'resume'] as const) {
    await $.prompt.submit({ text: 'first request' });
    savedTask = 'first request';
    const before = await registeredStreamInput($, `before-${reason}`);
    expect(before.prompt).toBe('first request\n\nParent note: inspect the parser');
    await $.prompt.submit({ text: 'first request' });
    await $.session.end({ reason, sessionId: 'session-1' });
    savedTask = '';
    const after = await registeredStreamInput($, `after-${reason}`);
    expect(after.prompt).toBe(originalInput.prompt);
    await $.turn.complete({ answer: '', isAborted: false });
  }
  await $.prompt.submit({ text: 'first request' });
  savedTask = 'first request';
  const beforeResume = await registeredStreamInput($, 'before-start');
  expect(beforeResume.prompt).toBe('first request\n\nParent note: inspect the parser');
  await $.prompt.submit({ text: 'first request' });
  savedTask = '';
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/session' });
  const resumed = await registeredStreamInput($, 'after-start');
  expect(resumed.prompt).toBe(originalInput.prompt);
  await $.turn.complete({ answer: '', isAborted: false });
  savedTask = 'first request';
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/session' });
  const restored = await registeredStreamInput($, 'restored-session');
  expect(restored.prompt).toBe('first request\n\nParent note: inspect the parser');
  await $.turn.complete({ answer: '', isAborted: false });
  savedTask = 'updated request';
  brief = 'updated request\n\nParent note: inspect the parser';
  const updated = await registeredStreamInput($, 'updated-task-file');
  expect(updated.prompt).toBe(brief);
  await $.turn.complete({ answer: '', isAborted: false });
  sessionId = 'session-2';
  const switched = await registeredStreamInput($, 'changed-session-id');
  expect(switched.prompt).toBe(originalInput.prompt);
});

test('a resumed session recognizes a previously spawned task notification', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  const taskFile = await sessionFile('task', 'session-1');
  const spawnsFile = await sessionFile('spawned-tool-uses', 'session-1');
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  on('env.get', (_$, e) => ({ value: e.name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : undefined }));
  on('fs.read', (_$, e) => ({ value: e.path === taskFile ? 'first request' : e.path === spawnsFile ? 'old-spawn\n' : '{}' }));
  on('fs.write', () => ({ value: undefined }));
  on('session.end', () => ({ sessionId: 'session-1' }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: 'first request\n\nParent note: inspect the parser',
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: `${e.turnId}-spawn`, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.session.end({ reason: 'resume', sessionId: 'previous-session' });
  await $.prompt.submit({ text: '<task-notification><task-id>task-1</task-id><tool-use-id>old-spawn</tool-use-id>done</task-notification>' });
  expect((await registeredStreamInput($, 'resumed-notice')).prompt).toBe('first request\n\nParent note: inspect the parser');
});

test('turning orchestration off forgets the previous request', {
  options: {
    routeCommand: ['/bin/ug'], ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1',
    ENABLE_SMART_ROUTER_ORCHESTRATOR: '1', ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1', unset: [],
  },
}, async ($, on) => {
  mock.clock(on);
  const env: Record<string, string | undefined> = {
    ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1', ENABLE_SMART_ROUTER_ORCHESTRATOR: '1',
    UCODE_SMART_ROUTER_PYTHON: '/python', UCODE_SESSION_ENV_FILE: '/session/env.json',
  };
  on('env.get', (_$, e) => ({ value: env[e.name] }));
  on('env.set', (_$, e) => { env[e.name] = e.value; return { value: undefined }; });
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: 'root' }));
  const taskFile = await sessionFile('task', 'session-1');
  let savedTask = '';
  on('fs.read', (_$, e) => ({ value: e.path === taskFile ? savedTask : '{}' }));
  on('fs.write', () => ({ value: undefined }));
  on('ui.log', () => ({ value: undefined }));
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: 'first request\n\nParent note: inspect the parser',
  }) } }));
  let hold = false;
  let release!: () => void;
  let entered!: () => void;
  const blocked = new Promise<void>(resolve => { release = resolve; });
  const pending = new Promise<void>(resolve => { entered = resolve; });
  on('prompt.submit', async (_$, e) => {
    if (hold) { entered(); await blocked; }
    return { text: e.text };
  });
  on('turn.complete', () => ({ text: '' }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: `${e.turnId}-spawn`, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'first request' });
  savedTask = 'first request';
  expect((await registeredStreamInput($, 'before-toggle')).prompt).toBe('first request\n\nParent note: inspect the parser');
  await $.turn.complete({ answer: '', isAborted: false });
  hold = true;
  const inFlight = $.prompt.submit({ text: 'first request' });
  await pending;
  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toContain('off');
  savedTask = '';
  release();
  await inFlight;
  expect((await $.command.run({ command: 'smart-router', args: 'on' })).text).toContain('on');
  expect((await registeredStreamInput($, 'after-toggle')).prompt).toBe(originalInput.prompt);
  await $.turn.complete({ answer: '', isAborted: false });
  savedTask = 'first request';
  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toContain('off');
  expect((await $.command.run({ command: 'smart-router', args: 'on' })).text).toContain('on');
  expect((await registeredStreamInput($, 'saved-after-toggle')).prompt).toBe('first request\n\nParent note: inspect the parser');
});

test('spawn notification history is bounded and cleared at session end', async () => {
  let end: any;
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'session.end') end = args.at(-1);
  }) as any;
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' } as any);
  const notice = (id: number) => `<task-notification><task-id>t</task-id><tool-use-id>spawn-${id}</tool-use-id>done</task-notification>`;
  for (let i = 0; i < 257; i++) noteSpawnedToolUse(`spawn-${i}`);
  expect(isRoutedTaskNotification(notice(0))).toBe(false);
  expect(isRoutedTaskNotification(notice(1))).toBe(true);
  await end({}, { reason: 'clear' }, async () => ({}));
  expect(isRoutedTaskNotification(notice(1))).toBe(false);
});

test('a denied spawn leaves no pending brief for its own call', async () => {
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
      model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
      prompt: 'fix the parser\n\nParent note: inspect the parser',
    }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  // While the call is pending, its own spawn is denied and the stream is re-read: the
  // denial cleared the record, so the re-streamed brief keeps the original prompt.
  const result = await handlers['tool.call'](engine, { tool: 'Agent', tool_use_id: 'denied-pending', ...originalInput }, async () => {
    const blocked = await handlers['agent.spawn'](engine, { tool_use_id: 'denied-pending', prompt: originalInput.prompt },
      async () => ({ deny: 'not approved' }));
    expect(blocked.deny).toBe('not approved');
    const afterDenial = await reviewedStreamInput(engine, originalInput, 'denied-pending');
    expect(afterDenial.prompt).toBe(originalInput.prompt);
    return { result: 'ok' };
  });
  expect(result).toEqual({ result: 'ok' });
});

test('a dropped notice mid-turn queues no slot', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  const briefs = [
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
  on('prompt.submit', (_$, e) => {
    if (e.text?.startsWith('<task-notification>')) return { drop: 'notice dropped' };
    return { text: e.text };
  });
  on('turn.complete', () => ({ text: '' }));
  on('turn.step', async function* (_$, e) {
    yield { kind: 'tool', index: 0, id: e.turnId === 'one' ? 'drop-note-spawn' : `${e.turnId}-spawn`, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const first = await registeredStreamInput($, 'one');
  expect(first.prompt).toBe('fix the parser\n\nParent note: inspect the parser');
  // The notice is dropped while turn one still runs, so it must not hold the queue's
  // order; the queued request after it is taken by the very next turn.
  await $.prompt.submit({ text: '<task-notification><task-id>t</task-id><tool-use-id>drop-note-spawn</tool-use-id>x</task-notification>' });
  await $.prompt.submit({ text: 'write the docs' });
  await $.turn.complete({ answer: '', isAborted: false });
  const next = await registeredStreamInput($, 'two');
  expect(next.prompt).toBe('write the docs\n\nParent note: inspect the parser');
});

test('after a refusal every later owner spawn of the turn carries the retry, and the next turn starts fresh', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  const composed = 'fix the parser\n\nParent note: inspect the parser';
  const paraphrase = 'Request: fix the parser\n\ninspect the parser';
  const retryFlags: boolean[] = [];
  // The hook composes only when the mod did not send the retry flag, as the real hook does. The
  // review gate sees the composed candidate ask, so a held brief is refused; the call itself is allowed.
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id || JSON.stringify(e.input ?? {}).includes('Parent note') ? 'allow' : 'ask' }));
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', (_$, e) => {
    const request = JSON.parse(e.init.stdin);
    retryFlags.push(request._brief_retry === true);
    const prompt = request._brief_retry === true ? undefined : composed;
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'system.ai.claude-sonnet-5', rationale: 'Small task', ...(prompt ? { prompt } : {}),
    }) } };
  });
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  const calls: any[] = [];
  on('tool.call', ($, e) => { calls.push(e); return { result: 'ok' }; });
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.complete', () => ({ text: '' }));
  const steps = [
    spawnStep([['batch-a', originalInput], ['batch-b', originalInput]]),
    spawnStep([['retry', { ...originalInput, prompt: paraphrase }]]),
    spawnStep([['later-bare', originalInput]]),
    spawnStep([['next-turn', originalInput]]),
  ];
  on('turn.step', async function* (_$, e) {
    for (const chunk of steps.shift() ?? []) yield chunk;
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const denials = [];
  for (const [id, input] of releasedSpawns(await registeredStepChunks($, 'turn', 0))) {
    denials.push([id, (await $.tool.call({ tool: 'Agent', tool_use_id: id, ...input })).deny]);
  }
  expect(denials).toEqual([['batch-a', BRIEF_NOT_ATTACHED_DENY], ['batch-b', BRIEF_NOT_ATTACHED_DENY]]);
  expect(retryFlags).toEqual([false, false]);
  const [[retryId, retryInput]] = releasedSpawns(await registeredStepChunks($, 'turn', 1));
  const retry = await $.tool.call({ tool: 'Agent', tool_use_id: retryId, ...retryInput });
  expect(retry.deny).toBeUndefined();
  expect(calls.at(-1)).toMatchObject({ tool_use_id: 'retry', prompt: paraphrase });
  expect(retryFlags.at(-1)).toBe(true);
  // The turn stays on the retry: a later step's bare spawn is forwarded as written, never refused.
  const [[laterId, laterInput]] = releasedSpawns(await registeredStepChunks($, 'turn', 2));
  expect((await $.tool.call({ tool: 'Agent', tool_use_id: laterId, ...laterInput })).deny).toBeUndefined();
  expect(calls.at(-1)).toMatchObject({ tool_use_id: 'later-bare', prompt: originalInput.prompt });
  expect(retryFlags.at(-1)).toBe(true);
  // The retry state ends with its turn: the next turn's first brief-less spawn is composed and refused.
  await $.turn.complete({ answer: '', isAborted: false });
  await $.prompt.submit({ text: 'fix the parser' });
  const [[nextId, nextInput]] = releasedSpawns(await registeredStepChunks($, 'next-turn'));
  expect((await $.tool.call({ tool: 'Agent', tool_use_id: nextId, ...nextInput })).deny).toBe(BRIEF_NOT_ATTACHED_DENY);
  expect(retryFlags.at(-1)).toBe(false);
});

test('every owner call of a retry batch is forwarded with the retry, explorers included', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  const composed = 'fix the parser\n\nParent note: inspect the parser';
  const paraphrase = (note: string) => `Request: fix the parser\n\n${note}`;
  const explorer = { description: 'scout', prompt: 'look around', subagent_type: 'Explore' };
  const routed: { tool_use_id: string; retry: boolean }[] = [];
  // The hook composes only for an owner call without the retry flag, as the real hook does.
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id || JSON.stringify(e.input ?? {}).includes('Parent note') ? 'allow' : 'ask' }));
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', (_$, e) => {
    const request = JSON.parse(e.init.stdin);
    const retry = request._brief_retry === true;
    routed.push({ tool_use_id: request.tool_use_id, retry });
    const explorerCall = request.tool_input.subagent_type === 'Explore';
    const prompt = retry || explorerCall ? undefined : composed;
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'system.ai.claude-sonnet-5', rationale: 'Small task', ...(prompt ? { prompt } : {}),
    }) } };
  });
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  const calls: any[] = [];
  on('tool.call', ($, e) => { calls.push(e); return { result: 'ok' }; });
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.complete', () => ({ text: '' }));
  const steps = [
    spawnStep([['refused-a', originalInput]]),
    spawnStep([['retry-a', { ...originalInput, prompt: paraphrase('inspect one') }], ['retry-b', { ...originalInput, prompt: paraphrase('inspect two') }]]),
    spawnStep([['refused-c', originalInput]]),
    spawnStep([['scout', explorer], ['retry-c', { ...originalInput, prompt: paraphrase('inspect three') }], ['retry-d', { ...originalInput, prompt: paraphrase('inspect four') }]]),
  ];
  on('turn.step', async function* (_$, e) {
    for (const chunk of steps.shift() ?? []) yield chunk;
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  const runBatch = async (turn: string, index: number) => {
    const results: [string, unknown][] = [];
    for (const [id, input] of releasedSpawns(await registeredStepChunks($, turn, index))) {
      results.push([id, (await $.tool.call({ tool: 'Agent', tool_use_id: id, ...input })).deny]);
    }
    return results;
  };
  // Two owner calls, both retried.
  await $.prompt.submit({ text: 'fix the parser' });
  expect(await runBatch('two-owner', 0)).toEqual([['refused-a', BRIEF_NOT_ATTACHED_DENY]]);
  expect(await runBatch('two-owner', 1)).toEqual([['retry-a', undefined], ['retry-b', undefined]]);
  expect(routed.filter((r) => ['retry-a', 'retry-b'].includes(r.tool_use_id)).every((r) => r.retry)).toBe(true);
  expect(calls.map((c) => c.tool_use_id)).toEqual(['retry-a', 'retry-b']);
  await $.turn.complete({ answer: '', isAborted: false });
  // An explorer in the same batch neither takes the retry nor is refused, and the owner calls keep theirs.
  await $.prompt.submit({ text: 'fix the parser' });
  expect(await runBatch('with-explorer', 2)).toEqual([['refused-c', BRIEF_NOT_ATTACHED_DENY]]);
  expect(await runBatch('with-explorer', 3)).toEqual([['scout', undefined], ['retry-c', undefined], ['retry-d', undefined]]);
  const flags = Object.fromEntries(routed.map((r) => [r.tool_use_id, r.retry]));
  expect(flags).toMatchObject({ 'retry-c': true, 'retry-d': true, scout: false });
  expect(calls.map((c) => c.tool_use_id).slice(-3)).toEqual(['scout', 'retry-c', 'retry-d']);
});

test('sequential tool.call siblings are both refused, and the retry starts at the next step', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '0' },
}, async ($, on) => {
  mock.clock(on);
  const composed = 'fix the parser\n\nParent note: inspect the parser';
  const paraphrase = 'Request: fix the parser\n\ninspect the parser';
  const retryFlags: Record<string, boolean> = {};
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', (_$, e) => {
    const request = JSON.parse(e.init.stdin);
    retryFlags[request.tool_use_id] = request._brief_retry === true;
    const prompt = request._brief_retry === true ? undefined : composed;
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'system.ai.claude-sonnet-5', rationale: 'Small task', ...(prompt ? { prompt } : {}),
    }) } };
  });
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  const calls: any[] = [];
  on('tool.call', ($, e) => { calls.push(e); return { result: 'ok' }; });
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.complete', () => ({ text: '' }));
  const steps = [
    spawnStep([['seq-a', originalInput]]),
    spawnStep([['seq-retry', { ...originalInput, prompt: paraphrase }]]),
    spawnStep([['next-turn', originalInput]]),
  ];
  on('turn.step', async function* (_$, e) {
    for (const chunk of steps.shift() ?? []) yield chunk;
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  // The host dispatches the two siblings of one step one after another at tool.call.
  await $.prompt.submit({ text: 'fix the parser' });
  await registeredStepChunks($, 'seq', 0);
  const first = await $.tool.call({ tool: 'Agent', tool_use_id: 'seq-a', ...originalInput });
  const second = await $.tool.call({ tool: 'Agent', tool_use_id: 'seq-b', ...originalInput });
  expect([first.deny, second.deny]).toEqual([BRIEF_NOT_ATTACHED_DENY, BRIEF_NOT_ATTACHED_DENY]);
  expect(calls).toEqual([]);
  const [[retryId, retryInput]] = releasedSpawns(await registeredStepChunks($, 'seq', 1));
  expect((await $.tool.call({ tool: 'Agent', tool_use_id: retryId, ...retryInput })).deny).toBeUndefined();
  expect(retryFlags['seq-retry']).toBe(true);
  expect(calls.at(-1)).toMatchObject({ tool_use_id: 'seq-retry', prompt: paraphrase });
  // The next turn starts fresh: its first brief-less spawn is composed and refused.
  await $.turn.complete({ answer: '', isAborted: false });
  await $.prompt.submit({ text: 'fix the parser' });
  const [[nextId, nextInput]] = releasedSpawns(await registeredStepChunks($, 'next-turn'));
  expect((await $.tool.call({ tool: 'Agent', tool_use_id: nextId, ...nextInput })).deny).toBe(BRIEF_NOT_ATTACHED_DENY);
  expect(retryFlags['next-turn']).toBe(false);
});

test('a spawn naming a worker role and an explorer role is an owner and gets the retry', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' },
}, async ($, on) => {
  mock.clock(on);
  const composed = 'fix the parser\n\nParent note: inspect the parser';
  const retryFlags: Record<string, boolean> = {};
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id || JSON.stringify(e.input ?? {}).includes('Parent note') ? 'allow' : 'ask' }));
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', (_$, e) => {
    const request = JSON.parse(e.init.stdin);
    retryFlags[request.tool_use_id] = request._brief_retry === true;
    const prompt = request._brief_retry === true ? undefined : composed;
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
      model: 'system.ai.claude-sonnet-5', rationale: 'Small task', ...(prompt ? { prompt } : {}),
    }) } };
  });
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  const calls: any[] = [];
  on('tool.call', ($, e) => { calls.push(e); return { result: 'ok' }; });
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.complete', () => ({ text: '' }));
  const mixed = { prompt: 'Request: fix the parser\n\ninspect', description: 'Mixed', subagent_type: 'worker', agent_type: 'explore' };
  const steps = [
    spawnStep([['mixed-refused', originalInput]]),
    spawnStep([['mixed-retry', mixed]]),
  ];
  on('turn.step', async function* (_$, e) {
    for (const chunk of steps.shift() ?? []) yield chunk;
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const [[refusedId, refusedInput]] = releasedSpawns(await registeredStepChunks($, 'mixed', 0));
  expect((await $.tool.call({ tool: 'Agent', tool_use_id: refusedId, ...refusedInput })).deny).toBe(BRIEF_NOT_ATTACHED_DENY);
  const [[retryId, retryInput]] = releasedSpawns(await registeredStepChunks($, 'mixed', 1));
  expect((await $.tool.call({ tool: 'Agent', tool_use_id: retryId, ...retryInput })).deny).toBeUndefined();
  expect(retryFlags['mixed-retry']).toBe(true);
  expect(calls.at(-1)).toMatchObject({ tool_use_id: 'mixed-retry' });
});

test('a hidden main TUI never forwards a composed brief bare', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '0' },
}, async ($, on) => {
  mock.clock(on);
  // The hook withholds the attach while the main TUI hides subagent models, but a composed brief
  // that still reaches the router is refused at the spawn rather than run as a bare note.
  on('tool.check', (_$, e) => ({ decision: e.tool_use_id ? 'allow' : 'ask' }));
  on('session.id', () => ({ value: 'session-1' }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    model: 'system.ai.claude-sonnet-5', rationale: 'Small task',
    prompt: 'fix the parser\n\nParent note: inspect the parser',
  }) } }));
  on('ui.log', () => ({ value: undefined }));
  on('fs.write', () => ({ value: undefined }));
  const calls: any[] = [];
  on('tool.call', ($, e) => { calls.push(e); return { result: 'ok' }; });
  on('prompt.submit', (_$, e) => ({ text: e.text }));
  on('turn.step', async function* (_$, e) {
    for (const chunk of spawnStep([['hidden-a', originalInput], ['hidden-b', originalInput]])) yield chunk;
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'tool_use', usage: null };
  });
  await $.prompt.submit({ text: 'fix the parser' });
  const results = [];
  for (const [id, input] of releasedSpawns(await registeredStepChunks($, 'hidden-turn'))) {
    results.push((await $.tool.call({ tool: 'Agent', tool_use_id: id, ...input })).deny);
  }
  expect(results).toEqual([BRIEF_NOT_ATTACHED_DENY, BRIEF_NOT_ATTACHED_DENY]);
  expect(calls).toEqual([]);
});

test('a held brief with no review rewrite API is refused at the spawn, not run as a bare note', async () => {
  const handlers: Record<string, any> = {};
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'tool.call') handlers[event] = args.at(-1);
  }) as any;
  registerSubagentRouting(capture, { routeCommand: ['/bin/ug'], ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' } as any);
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
  // The stream has no reviewableRewrite, so the composed brief cannot be checked or applied.
  async function* source() {
    yield { kind: 'tool', index: 0, id: 'no-review-api', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify(originalInput) };
    yield { kind: 'stop' };
  }
  const routing = { ...engine, readTask: async () => fixtureTask, reviewableSpawn: async () => true, routingEnabled: async () => true };
  const chunks: any[] = [];
  for await (const chunk of routeAgentStream(routing, {}, source())) chunks.push(chunk);
  expect(JSON.parse(chunks.find((chunk) => chunk.kind === 'input').json).prompt).toBe(originalInput.prompt);
  const result = await handlers['tool.call'](engine,
    { tool: 'Agent', tool_use_id: 'no-review-api', ...originalInput },
    async () => ({ result: 'ok' }));
  expect(result.deny).toBe(BRIEF_NOT_ATTACHED_DENY);
});

test('a clock lost mid-call still starts the hook with the marker reserve', async () => {
  let hook: any;
  let clockReads = 0;
  const timeouts: number[] = [];
  const requests: any[] = [];
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'] } as any);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    settings: { read: async () => ({}) },
    process: { run: async (_: unknown, init: {stdin: string; timeoutMs: number}) => {
      timeouts.push(init.timeoutMs); requests.push(JSON.parse(init.stdin));
      return { exitCode: 0, stderr: '', stdout: '' };
    } },
    clock: {
      now: async () => { clockReads++; if (clockReads === 1) return 0; throw new Error('clock lost'); },
      after: () => ({ cancel() {} }), every: () => ({ cancel() {} }),
    },
    ui: { invalidate() {}, log() {} },
  };
  const result = await hook(engine, { tool: 'Agent', tool_use_id: 'tool-1', prompt: 'inspect', subagent_type: 'worker' },
    async () => ({ result: 'original spawn' }));
  // The hook still starts with the marker reserve, so it writes the per-call marker.
  expect(timeouts).toEqual([5000]);
  expect(requests[0]._routing_timeout_ms).toBe(2000);
  expect(requests[0]._legacy_hook_registered).toBe(true);
  expect(result).toEqual({ result: 'original spawn' });
});

test('parallel spawns that wait on one root publication each keep five seconds to route', async () => {
  let hook: any;
  let now = 0;
  let settingsReads = 0;
  const timeouts: number[] = [];
  const requests: any[] = [];
  let releaseRoot!: () => void;
  const root = new Promise<void>((resolve) => { releaseRoot = resolve; });
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'] } as any, undefined,
    () => root);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    settings: { read: async () => { settingsReads++; return {}; } },
    process: { run: async (_: unknown, init: {stdin: string; timeoutMs: number}) => {
      timeouts.push(init.timeoutMs); requests.push(JSON.parse(init.stdin));
      return { exitCode: 0, stderr: '', stdout: JSON.stringify({ model: 'sonnet', rationale: '' }) };
    } },
    clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const spawn = (id: string) => hook(engine, { tool: 'Agent', tool_use_id: id, prompt: 'inspect', subagent_type: 'worker' },
    async () => ({ result: 'ok' }));
  // Both spawns enter at time zero and wait on the same root publication, which finishes at 5 s.
  const calls = Promise.all([spawn('tool-1'), spawn('tool-2')]);
  await new Promise((resolve) => setTimeout(resolve, 0));
  now = 5000;
  releaseRoot();
  await calls;
  // The settings read would take the routing window, so it is skipped; each spawn routes with
  // five seconds, and the kill limit adds the startup allowance.
  expect(settingsReads).toBe(0);
  expect(timeouts).toEqual([8000, 8000]);
  expect(requests.map((request) => request._routing_timeout_ms)).toEqual([5000, 5000]);
  expect(requests.map((request) => request._legacy_hook_registered)).toEqual([true, true]);
});

// A pick inside the budget is applied; a late pick denies the spawn.
for (const [name, finishedAt, applied] of [
  ['a pick inside the spawn budget is applied', 9000, true],
  ['a pick that arrives after the spawn budget is not applied', 10500, false],
] as const) {
  test(name, async () => {
    let hook: any;
    let spawn: any;
    let now = 0;
    const logs: string[] = [];
    registerSubagentRouting(((event: string, ...args: any[]) => {
      if (event === 'tool.call') hook = args.at(-1);
      if (event === 'agent.spawn') spawn = args.at(-1);
    }) as any,
      { routeCommand: ['/bin/ug'] } as any, undefined,
      async () => { now = 5000; });
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' },
      settings: { read: async () => ({}) },
      process: { run: async () => {
        now = finishedAt;
        return { exitCode: 0, stderr: '', stdout: JSON.stringify({ model: 'sonnet', rationale: '' }) };
      } },
      clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const result = await hook(engine, { tool: 'Agent', tool_use_id: 'tool-1', prompt: 'inspect', subagent_type: 'worker' },
      async () => ({ result: 'original spawn' }));
    if (!applied) {
      expect(typeof result.deny).toBe('string');
      return;
    }
    let child: any;
    await spawn(engine, { tool_use_id: 'tool-1', parentModel: 'root', resume: false, tool_input: { prompt: 'inspect' } },
      async (input: any) => { child = input; return { agentId: 'child-1' }; });
    expect(child.model).toBe('sonnet');
  });
}

for (const [name, rootWaitMs, releaseMs] of [
  ['a stalled hook start releases the spawn at the cutoff', 5000, 5000],
  ['a stalled hook start with under two seconds left releases at the cutoff', 9000, 1000],
  ['a root wait past the cutoff releases the spawn at once', 12000, -2000],
] as const) {
test(name, async () => {
  let hook: any;
  let now = 0;
  const logs: string[] = [];
  const timers: { ms: number; fire: () => void }[] = [];
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'] } as any, undefined,
    async () => { now = rootWaitMs; });
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    settings: { read: async () => ({}) },
    // The hook never answers: its interpreter is still starting.
    process: { run: () => new Promise(() => {}) },
    clock: {
      now: () => now,
      after: (ms: number, fire: () => void) => { timers.push({ ms, fire }); return { cancel() {} }; },
      every: () => ({ cancel() {} }),
    },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  const call = hook(engine, { tool: 'Agent', tool_use_id: 'tool-1', prompt: 'inspect', subagent_type: 'worker' },
    async () => ({ result: 'original spawn' }));
  // Let the hook reach its wait on the router process, then let the cutoff pass.
  await new Promise((resolve) => setTimeout(resolve, 0));
  // The cutoff is the budget left after the root wait, measured from the send.
  expect(timers[timers.length - 1].ms).toBe(releaseMs);
  timers[timers.length - 1].fire();
  expect(typeof (await call).deny).toBe('string');
  expect(logs).not.toContain('Smart Router could not route this subagent; using its original settings.');
});
}


for (const [kind, role] of [['late', 'ug-smart-router:reviewer'], ['stalled', 'ug-smart-router:reviewer'], ['late', 'general-purpose']] as const) {
  test(`a ${kind} ${role} route denies the spawn`, async () => {
    let hook: any;
    let now = 0;
    let release: (() => void) | undefined;
    let launched = false;
    registerSubagentRouting(((event: string, ...args: any[]) => {
      if (event === 'tool.call') hook = args.at(-1);
    }) as any, { routeCommand: ['/bin/ug'] } as any);
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' },
      settings: { read: async () => ({}) },
      process: { run: async () => {
        if (kind === 'stalled') return new Promise(() => {});
        now = 10500;
        return { exitCode: 0, stderr: '', stdout: JSON.stringify({ model: 'sonnet', rationale: '' }) };
      } },
      clock: {
        now: () => now,
        after: (_ms: number, fire: () => void) => { release = fire; return { cancel() {} }; },
        every: () => ({ cancel() {} }),
      },
      ui: { invalidate() {}, log() {} },
    };
    const call = hook(engine, { tool: 'Agent', tool_use_id: 'incident-0', prompt: 'inspect', subagent_type: role },
      async () => { launched = true; return { result: 'launched' }; });
    if (kind === 'stalled') {
      await new Promise((resolve) => setTimeout(resolve, 0));
      release!();
    }
    const result = await call;
    expect(typeof result.deny).toBe('string');
    expect(launched).toBe(false);
  });
}

for (const input of [{ subagent_type: 'fork' }, { subagent_type: 'worker', resume: 'prior-child' }]) {
  test(`a nested ${input.resume ? 'resume' : 'fork'} preserves the native path`, async () => {
    let hook: any;
    let launched = false;
    registerSubagentRouting(((event: string, ...args: any[]) => {
      if (event === 'tool.call') hook = args.at(-1);
    }) as any, { routeCommand: ['/bin/ug'] } as any);
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' },
      clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
      ui: { invalidate() {}, log() {} },
    };
    const result = await hook(engine, { tool: 'Agent', tool_use_id: 'nested', agentId: 'aafe498f5f755a098', prompt: 'inspect', ...input },
      async () => { launched = true; return { result: 'launched' }; });
    expect(result).toEqual({ result: 'launched' });
    expect(launched).toBe(true);
  });
}

for (const enabled of ['0', '1']) test(`an empty hook answer keeps the spawn with routing ${enabled}`, async () => {
  let hook: any;
  registerSubagentRouting(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
  }) as any, { routeCommand: ['/bin/ug'] } as any);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    settings: { read: async () => ({}) },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? enabled : '0' },
    process: { run: async () => ({ exitCode: 0, stdout: '', stderr: '' }) },
    clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  expect(await hook(engine, { tool: 'Agent', tool_use_id: 'off', prompt: 'inspect', subagent_type: 'worker' },
    async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
});

for (const kind of ['http-503', 'process-error'] as const) {
  test(`a ${kind} routed root spawn is denied`, async () => {
    let hook: any;
    let launched = false;
    const logs: string[] = [];
    registerSubagentRouting(((event: string, ...args: any[]) => {
      if (event === 'tool.call') hook = args.at(-1);
    }) as any, { routeCommand: ['/bin/ug'] } as any);
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' },
      settings: { read: async () => ({}) },
      env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
      process: { run: async () => ({
        exitCode: kind === 'process-error' ? 1 : 0,
        stdout: '',
        stderr: kind === 'http-503' ? 'Smart Router could not route subagent: router returned HTTP 503; using the original model' : '',
      }) },
      clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const result = await hook(engine, { tool: 'Agent', tool_use_id: kind, prompt: 'inspect', subagent_type: 'general-purpose' },
      async () => { launched = true; return { result: 'launched' }; });
    expect(typeof result.deny).toBe('string');
    expect(launched).toBe(false);
    expect(logs.at(-1)).toBe('Smart Router could not route this subagent; the spawn was denied.');
    if (kind === 'http-503') expect(logs[0]).toContain('router returned HTTP 503');
  });
}

test('a late empty hook answer keeps the spawn', async () => {
  let hook: any;
  let now = 0;
  registerSubagentRouting(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
  }) as any, { routeCommand: ['/bin/ug'] } as any);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    settings: { read: async () => ({}) },
    process: { run: async () => { now = 10500; return { exitCode: 0, stdout: '', stderr: '' }; } },
    clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  expect(await hook(engine, { tool: 'Agent', tool_use_id: 'late-empty', prompt: 'inspect' },
    async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
});

test('a nested spawn is untouched while Auto routing is off', async () => {
  let hook: any;
  let requests = 0;
  const auto = { models: [{ autoModel: 'ug-auto-test', model: 'root', label: 'Root' }], model: 'ug-auto-test', mainModel: 'root', storeKey: 'model', description: 'Auto' };
  registerSubagentRouting(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
  }) as any, { routeCommand: ['/bin/ug'] } as any, auto);
  const engine = {
    session: { id: async () => 's1', model: async () => 'ug-auto-test' },
    env: { get: async () => '0' },
    process: { run: async () => { requests++; return { exitCode: 0, stdout: '', stderr: '' }; } },
    clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const input = { tool: 'Agent', tool_use_id: 'nested-off', agentId: 'child', prompt: 'inspect', subagent_type: 'general-purpose' };
  expect(await hook(engine, input, async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
  expect(requests).toBe(0);
});

test('the six captured wave-one picks are denied when they arrive after budget', async () => {
  expect(incident.wave_one_transcript.filter(row => row.text?.includes('using the original') || row.text?.includes('using its original')).length).toBe(6);
  expect(incident.wave_one_routes.length).toBe(6);
  for (const [index, picked] of incident.wave_one_routes.entries()) {
    expect(picked.status).toBe(200);
    let hook: any;
    let now = 0;
    let launched = false;
    const logs: string[] = [];
    registerSubagentRouting(((event: string, ...args: any[]) => {
      if (event === 'tool.call') hook = args.at(-1);
    }) as any, { routeCommand: ['/bin/ug'] } as any);
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' },
      settings: { read: async () => ({}) },
      process: { run: async () => {
        // Pre-router time is simulated; the incident did not record the budget start.
        now = 6500 + picked.latency_s * 1000;
        return { exitCode: 0, stdout: JSON.stringify({ model: picked.selected_model, rationale: '' }), stderr: '' };
      } },
      clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const result = await hook(engine, { tool: 'Agent', tool_use_id: `wave-${index}`, prompt: 'inspect' },
      async () => { launched = true; return { result: 'launched' }; });
    expect(typeof result.deny).toBe('string');
    expect(launched).toBe(false);
    expect(logs.some(text => text.includes('spawn was denied'))).toBe(true);
  }
});
