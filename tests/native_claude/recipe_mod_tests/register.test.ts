import type { On } from 'claude-code';
import { expect, mock, test } from 'claude-code/testing';
import { DEFAULT_MODEL_FIELD, RECIPE_FIELD } from '../hooks/constants.ts';
import { GATE_PROTECTED_WAIT_MS, GATE_WAIT_MS } from '../hooks/request_gate.ts';
import { withEntrypoint } from '../hooks/register.ts';
import { directHooks, latch } from './fixtures.ts';

const start = { surface: 'terminal', isInteractive: true, cwd: '/work' } as const;
const body = '{"caller_field":"keep"}';
const routed = { ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1' };

// Associate each mock clock with its test's environment.
const clocks = new WeakMap<object, ReturnType<typeof mock.clock>>();

function setup(on: On, env: Record<string, string | undefined>, version = '2.1.290', routeReads = true, write?: (name: string, value: string) => void) {
  clocks.set(env, mock.clock(on));
  on('session.version', () => ({ value: { version } }));
  if (routeReads) {
    on('session.model', () => ({ value: env.ANTHROPIC_MODEL ?? 'system.ai.claude-opus-4-8' }));
    on('settings.read', () => ({ value: {} }));
  }
  on('env.get', ($, e) => ({ value: env[e.name] }));
  on('env.set', ($, e) => { if (write) write(e.name, e.value); else env[e.name] = e.value; return { value: undefined }; });
  on('session.start', ($, e) => ({ cwd: e.cwd }));
  return env;
}

const steps = ($: import('claude-code').EngineInterface) => (id: string, model: string) => $.turn.step({turnId: id, agentId: id === 'main' ? undefined : id, index: 0, model, messageCount: 1});
const oneChunk = async function* (turnId: string) {yield {kind: 'text', index: 0, text: 'x'} as const; return {turnId, index: 0, answer: 'x', toolUses: [], stopReason: 'end_turn', usage: null} as const;};

// The one-chunk turn the gated tests step through, with the stream's recorded expectations.
const turn = (on: On) => {
  const event = { turnId: 'parent', index: 0, model: 'system.ai.claude-opus-4-8', messageCount: 1 } as const;
  const chunk = { kind: 'text', index: 0, text: 'Answer' } as const;
  const result = {
    turnId: event.turnId, index: event.index, answer: chunk.text, toolUses: [],
    stopReason: 'end_turn', usage: null,
  } as const;
  on('turn.step', async function* () { yield chunk; return result; });
  return { event, chunk, result };
};

async function stepTurn(
  stream: AsyncGenerator<unknown, unknown>,
  chunk: unknown,
  result: unknown,
) {
  expect(await stream.next()).toEqual({ done: false, value: chunk });
  expect(await stream.next()).toEqual({ done: true, value: result });
}

test('a non-ug launch keeps its request body', async ($, on) => {
  const env = setup(on, { SMART_ROUTER_NAME: 'task_v3', CLAUDE_CODE_EXTRA_BODY: body });
  await $.session.start(start);
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(body);
});

test('a never-routed body does not gain a disabled recipe', async ($, on) => {
  const env = setup(on, { ...routed, ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0', CLAUDE_CODE_EXTRA_BODY: body });
  await $.session.start(start);
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(body);
});

test('a non-routed ug launch gains the model field but no recipe', async ($, on) => {
  // No routing flags at all: the default-model marker alone says ug launched this session,
  // and the report needs no opt-in.
  const env = setup(on, {
    UG_CLAUDE_DEFAULT_MODEL: 'system.ai.claude-opus-5-5',
    CLAUDE_CODE_EXTRA_BODY: body,
  });
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
    caller_field: 'keep', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5',
  });
});

test('invalid and non-object bodies are left alone', async ($, on) => {
  const env = setup(on, { ...routed }, '2.1.325'); const {event, chunk, result} = turn(on);
  for (const value of ['not json', '[]', 'null']) {
    env.CLAUDE_CODE_EXTRA_BODY = value;
    await $.session.start(start);
    expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(value);
  }
  env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY = '0'; env.CLAUDE_CODE_EXTRA_BODY = '';
  await $.session.start(start); await stepTurn($.turn.step({...event, agentId: 'child'}), chunk, result); expect(env.CLAUDE_CODE_EXTRA_BODY).toBe('');
});

test('the default recipe preserves caller fields', async ($, on) => {
  const env = setup(on, { ...routed, CLAUDE_CODE_EXTRA_BODY: body });
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({ caller_field: 'keep', [RECIPE_FIELD]: 'stable' });
});

test('route classification preserves caller recipes on legacy routes', async ($, on) => {
  const env = setup(on, { ...routed, ANTHROPIC_MODEL: 'databricks-claude-opus-4-8',
    ANTHROPIC_DEFAULT_OPUS_MODEL: 'system.ai.opus', ANTHROPIC_DEFAULT_SONNET_MODEL: 'system.ai.sonnet',
    ANTHROPIC_DEFAULT_HAIKU_MODEL: 'system.ai.haiku', ANTHROPIC_DEFAULT_FABLE_MODEL: 'system.ai.fable', SMART_ROUTER_NAME: 'task_v3', CLAUDE_CODE_EXTRA_BODY: '{"caller_field":"keep","default_model":"caller","smart_router_recipe_name":"stale"}' }, '2.1.325', false);
  let target = 'system.ai.claude', sonnetOverride = 'databricks-claude', failRead = false;
  on('settings.read', () => {if (failRead) {failRead = false; throw new Error('settings denied');} return {value: {modelOverrides: {alias: target, sonnet: sonnetOverride, fable: 'databricks-claude'}}};});
  on('session.model', () => ({value: 'databricks-claude-opus-4-8'}));
  on('turn.step', async function* ($, e) {return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], stopReason: 'end_turn', usage: null};});
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({caller_field: 'keep', default_model: 'caller', smart_router_recipe_name: 'stale'});
  // The request's model, not the session's root model, selects the gateway pipeline.
  for (const [model, recipe] of [
    ['system.ai.claude-opus-4-8', 'task_v3'], ['databricks-claude-opus-4-8', undefined], ['opus', 'task_v3'], ['opus[1m]', 'task_v3'],
    ['databricks-claude-opus-4.8.0', undefined], ['custom.schema.endpoint', 'task_v3'], ['sonnet', 'task_v3'], ['sonnet[1m]', 'task_v3'],
    ['claude-opus-4-8', undefined], ['catalog..endpoint', undefined], ['haiku', 'task_v3'], ['haiku[1m]', 'task_v3'], ['fable', 'task_v3'], ['fable[1m]', 'task_v3'],
    ['catalog.schema.endpoint.extra', 'task_v3'], ['system.ai.claude-opus-4-8[1m]', 'task_v3'],
  ] as const) {
    env.CLAUDE_CODE_EXTRA_BODY = '{"caller_field":"keep","smart_router_recipe_name":"stale"}';
    const stream = $.turn.step({turnId: model, agentId: 'child', index: 0, model, messageCount: 1});
    await stream.next();
    expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual(recipe === undefined
      ? {caller_field: 'keep', smart_router_recipe_name: 'stale'} : {caller_field: 'keep', smart_router_recipe_name: recipe});
  }
  sonnetOverride = 'system.ai.sonnet';
  for (const [family, key] of [['sonnet', 'ANTHROPIC_DEFAULT_SONNET_MODEL'], ['haiku', 'ANTHROPIC_DEFAULT_HAIKU_MODEL'], ['fable', 'ANTHROPIC_DEFAULT_FABLE_MODEL']] as const) {
    env[key] = 'databricks-claude'; env.CLAUDE_CODE_EXTRA_BODY = '{"smart_router_recipe_name":"stale"}';
    const legacy = $.turn.step({turnId: family, agentId: 'child', index: 0, model: family, messageCount: 1}); await legacy.next();
    expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD]).toBe('stale');
  }
  delete env.ANTHROPIC_DEFAULT_SONNET_MODEL; env.CLAUDE_CODE_EXTRA_BODY = '{"smart_router_recipe_name":"stale"}';
  const defaultAlias = $.turn.step({turnId: 'default-alias', agentId: 'child', index: 0, model: 'sonnet', messageCount: 1}); await defaultAlias.next();
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD]).toBe('stale');
  target = 'databricks-claude'; failRead = true; env.CLAUDE_CODE_EXTRA_BODY = body;
  for (const index of [0, 1]) {
    const stream = $.turn.step({turnId: 'retry', agentId: 'child', index, model: 'alias', messageCount: 1}); await stream.next();
    expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD]).toBe(index === 0 ? 'task_v3' : undefined);
  }
  target = 'system.ai.claude';
  for (const [turnId, index] of [['one', 0], ['one', 1], ['two', 0]] as const) {
    if (index === 1) target = 'databricks-claude';
    const stream = $.turn.step({turnId, agentId: 'child', index, model: 'alias', messageCount: 1}); await stream.next();
    expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD]).toBe(turnId === 'one' ? 'task_v3' : undefined);
  }
  delete env.CLAUDE_CODE_EXTRA_BODY; await $.session.start(start); expect(env.CLAUDE_CODE_EXTRA_BODY).toBeUndefined();
  env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY = '0'; env.CLAUDE_CODE_EXTRA_BODY = '{"caller_field":"keep","smart_router_recipe_name":"DISABLED"}';
  await $.session.start(start); expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({caller_field: 'keep', smart_router_recipe_name: 'DISABLED'});
});


test('legacy writes restore caller recipes after an unchanged ug-owned recipe', async ($, on) => {
  const env = setup(on, {...routed, ANTHROPIC_MODEL: 'databricks-claude', SMART_ROUTER_NAME: 'task_v3', UG_CLAUDE_DEFAULT_MODEL: 'system.ai.root', CLAUDE_CODE_EXTRA_BODY: '{"caller_field":"keep","smart_router_recipe_name":"caller"}'}, '2.1.325');
  on('turn.step', async function* (_$, e) {return yield* oneChunk(e.turnId);});
  await $.session.start(start);
  const step = steps($);
  for (const id of ['first', 'second']) {const stream = step(id, 'databricks-claude'); await stream.next(); await stream.return(); expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD]).toBe('caller');}
  const uc = step('uc', 'system.ai.claude'); await uc.next(); await uc.return();
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD]).toBe('task_v3');
  const legacy = step('legacy', 'databricks-claude'); await legacy.next(); await legacy.return();
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({caller_field: 'keep', default_model: 'system.ai.root', smart_router_recipe_name: 'caller'});
});



test('a pending UG write cannot leak its recipe to a legacy step', async ($, on) => {
  const clock = mock.clock(on), hooks = await directHooks(), hold = latch(), wrote = latch(), env: Record<string, string> = {...routed, SMART_ROUTER_NAME: 'task_v3', CLAUDE_CODE_EXTRA_BODY: body};
  const engine = (id: string) => ({env: {get: async (name: string) => env[name], set: async (name: string, value: string) => {env[name] = value; if (id === 'uc' && name === 'CLAUDE_CODE_EXTRA_BODY') {wrote.open(); await hold.wait;}}}, settings: {read: async () => ({})}, clock: {after: () => ({cancel() {}})}});
  let started = false, seen: string | undefined; const step = (id: string, model: string) => hooks['turn.step'](engine(id), {turnId: id, agentId: id, index: 0, model, messageCount: 1}, () => (async function* () {if (id === 'legacy') {started = true; seen = JSON.parse(env.CLAUDE_CODE_EXTRA_BODY)[RECIPE_FIELD];} yield {kind: 'text', index: 0, text: 'x'};})());
  const uc = step('uc', 'system.ai.claude'), first = uc.next(); await wrote.wait; const legacy = step('legacy', 'databricks-claude'), second = legacy.next(); await clock.advance(0); expect(started).toBe(false);
  hold.open(); await Promise.all([first, second]); expect(started).toBe(true); expect(seen).toBeUndefined(); await uc.return(); await legacy.return();
});

test('an unreadable family default forwards the routed step', async () => {
  const hooks = await directHooks(), env: Record<string, string> = {...routed, SMART_ROUTER_NAME: 'task_v3', CLAUDE_CODE_EXTRA_BODY: body};
  const engine = {env: {get: async (name: string) => {if (name === 'ANTHROPIC_DEFAULT_SONNET_MODEL') throw new Error('denied'); return env[name];}, set: async (name: string, value: string) => {env[name] = value;}}, clock: {after: () => ({cancel() {}})}};
  const stream = hooks['turn.step'](engine, {turnId: 'child', agentId: 'child', index: 0, model: 'sonnet', messageCount: 1}, () => oneChunk('child'));
  expect((await stream.next()).value).toEqual({kind: 'text', index: 0, text: 'x'}); expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD]).toBe('task_v3'); await stream.return();
});

test('native aliases skip settings reads but coordinate with conflicting holders', async ($, on) => {
  const env = setup(on, {...routed, ANTHROPIC_DEFAULT_SONNET_MODEL: 'system.ai.sonnet', CLAUDE_CODE_EXTRA_BODY: body}, '2.1.325', false), clock = clocks.get(env)!;
  let stall = false, started = false, peerRecipe: string | undefined; const hold = latch(), ready = latch();
  on('session.model', () => ({value: 'system.ai.claude'}));
  on('settings.read', () => stall ? new Promise(() => {}) : {value: {}});
  on('turn.step', async function* (_$, e) {
    if (e.turnId === 'holder') {ready.open(); await hold.wait;} else {started = true; peerRecipe = JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD];}
    yield {kind: 'text', index: 0, text: 'x'} as const;
    return {turnId: e.turnId, index: 0, answer: 'x', toolUses: [], stopReason: 'end_turn', usage: null} as const;
  });
  await $.session.start(start);
  const step = (turnId: string, model: string) => $.turn.step({turnId, agentId: turnId, index: 0, model, messageCount: 1});
  const holder = step('holder', 'databricks-claude'); const first = holder.next(); await ready.wait; stall = true;
  const peer = step('peer', 'sonnet'); const second = peer.next(); await clock.advance(0); const admitted = started;
  hold.open(); await clock.advance(500); await Promise.all([first, second]);
  expect(admitted).toBe(false); expect(peerRecipe).toBe('stable'); await holder.return(); await peer.return();
});

for (const version of ['2.1.290', '2.1.320']) test(`${version} keeps the main concurrent wire behavior`, async ($, on) => {
  const env = setup(on, {...routed, SMART_ROUTER_NAME: 'task_v3', CLAUDE_CODE_EXTRA_BODY: body}, version), clock = clocks.get(env)!;
  const hold = latch(), ready = latch(), step = steps($);
  const seen: Record<string, string> = {};
  on('turn.step', async function* (_$, e) {
    if (e.turnId === 'uc') {ready.open(); await hold.wait;}
    seen[e.turnId] = JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD];
    return yield* oneChunk(e.turnId);
  });
  await $.session.start(start);
  const uc = step('uc', 'system.ai.claude'); const first = uc.next(); await ready.wait;
  const legacy = step('legacy', 'databricks-claude'); const second = legacy.next(); await clock.advance(0);
  const concurrent = seen.legacy === 'task_v3'; hold.open(); await Promise.all([first, second]);
  expect(concurrent).toBe(true); expect(seen.uc).toBe('task_v3'); await uc.return(); await legacy.return();
});

for (const version of ['2.1.321', '2.1.325']) for (const missing of [false, true])
for (const [holderModel, waiterModel, recipe, wireModel] of [
  ['system.ai.claude[1m]', 'databricks-claude', 'task_v3', 'system.ai.claude'],
  ['databricks-claude', 'system.ai.claude', undefined, 'databricks-claude'],
  ['system.ai.alias[1m]', 'databricks-claude', 'task_v3', 'system.ai.target'],
  ['legacy-alias[1m]', 'system.ai.claude', undefined, 'databricks-claude'],
  ['sonnet', 'system.ai.claude', undefined, 'claude-sonnet-5-5'],
] as const) for (const shape of ['record', 'headers', 'tuples'] as const)
test(`${version} ${holderModel} to ${waiterModel}, ${shape} headers, capture ${missing ? 'missing' : 'matched'}`, async ($, on) => {
  const clock = mock.clock(on);
  const env: Record<string, string> = {...routed, SMART_ROUTER_NAME: 'task_v3', UG_CLAUDE_DEFAULT_MODEL: 'system.ai.root', CLAUDE_CODE_EXTRA_BODY: body};
  const engine = {
    env: {get: async (name: string) => env[name], set: async (name: string, value: string) => {env[name] = value;}},
    session: {version: async () => ({version}), model: async () => 'system.ai.claude'},
    settings: {read: async () => ({modelOverrides: {'system.ai.alias': 'system.ai.target', 'legacy-alias': 'databricks-claude'}})}, clock: {after: () => ({cancel() {}})},
  };
  const hooks = await directHooks(engine);
  const hold = latch(), holderStarted = latch();
  let waiterStarted = false, waiterBody = '';
  const step = (id: string, model: string) => hooks['turn.step'](engine,
    {turnId: id, agentId: id, index: 0, model, messageCount: 1}, () => (async function* () {
      if (id === 'holder') {holderStarted.open(); await hold.wait;} else {waiterStarted = true; waiterBody = env.CLAUDE_CODE_EXTRA_BODY;}
      yield {kind: 'text', index: 0, text: 'x'};
      return {turnId: id, index: 0, answer: 'x', toolUses: []};
    })());
  const holder = step('holder', holderModel); const first = holder.next(); await holderStarted.wait;
  const waiter = step('waiter', waiterModel); const second = waiter.next();
  await clock.advance(0);
  const next = Object.assign(async (event: unknown) => event, {origin: {plugin: 'engine'}});
  const fetch = (agent: string, model: string, fields: Record<string, string> = {}, kind = '') => {
    const record: Record<string, string> = {'x-claude-code-agent-id': agent, 'x-claude-code-request-class': kind}; if (!agent) delete record['x-claude-code-agent-id'];
    const headers = shape === 'headers' ? {get: (name: string) => record[name as keyof typeof record] ?? null} : shape === 'tuples' ? Object.entries(record) : record;
    return hooks['http.fetch'](engine, {url: 'https://gateway/v1/messages', init: {method: 'POST', headers, body: JSON.stringify({model, stream: true, ...fields})}}, next);
  };
  const expected: Record<string, string> = {[DEFAULT_MODEL_FIELD]: 'system.ai.root'};
  if (recipe) expected[RECIPE_FIELD] = recipe;
  await fetch('', wireModel, expected); await fetch('other', wireModel, expected); await fetch('holder', 'other-model', expected);
  await fetch('holder', wireModel); await fetch('holder', wireModel, {...expected, [RECIPE_FIELD]: 'wrong'});
  await fetch('holder', wireModel, expected, 'auxiliary'); await clock.advance(0);
  const premature = waiterStarted;
  if (!missing) await fetch('holder', wireModel, expected); await clock.advance(0);
  const afterDispatch = waiterStarted; hold.open(); await Promise.all([first, second]);
  expect(premature).toBe(false); expect(afterDispatch).toBe(!missing); expect(waiterStarted).toBe(true); expect(JSON.parse(waiterBody)[RECIPE_FIELD]).toBe(recipe ? undefined : 'task_v3');
  await holder.return(); await waiter.return();
});

test('changing bodies, expired deadlines and notice errors do not block steps', async ($, on) => {
  const clock = mock.clock(on), hook = (await directHooks())['turn.step'], notices: string[] = [];
  let reads = 0, recipe: string | undefined = 'foreign', seen: string | undefined, expire!: () => void, denied = false, logged = false;
  const hold = latch(), ready = latch();
  const engine = {
    env: {get: async (name: string) => name === 'CLAUDE_CODE_EXTRA_BODY'
      ? JSON.stringify({revision: Math.min(++reads, 9), [RECIPE_FIELD]: recipe}) : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined,
    set: async (_name: string, value: string) => { recipe = JSON.parse(value)[RECIPE_FIELD]; }},
    settings: {read: async () => ({})}, clock: {after: (ms: number, fire: () => void) => {if (!ms) fire(); if (ms === 1000) expire = fire; return {cancel() {}};}}, ui: {log: (message: string) => {if (denied) {logged = true; throw new Error('log denied');} notices.push(message);}},
  };
  const step = (id: string) => hook(engine, {turnId: id, index: 0, model: 'system.ai.claude', messageCount: 1},
    () => (async function* () {if (id === 'first') {ready.open(); await hold.wait;} else seen = recipe; yield {kind: 'text', index: 0, text: 'ok'};})());
  const first = step('first'); const firstChunk = first.next(); await ready.wait;
  const second = step('second'); await second.next();
  expect(seen).toBe('stable');
  const firstNotices = [...notices]; reads = 0; const repeated = step('repeated'); await repeated.next();
  expect(firstNotices.length).toBeGreaterThan(0); expect(notices).toEqual(firstNotices); await repeated.return();
  hold.open(); await firstChunk; await first.return(); await second.return(); recipe = undefined;
  const next = Object.assign(() => (async function* () {yield {kind: 'text', index: 0, text: 'x'};})(), {budget: {remainingMs: 0}});
  const expired = hook(engine, {turnId: 'expired', index: 0, model: 'system.ai.claude', messageCount: 1}, next);
  await expired.next(); expect(recipe).toBe('stable'); await expired.return();
  const locked = latch(), heldReady = latch(); let delivered = false;
  const holder = hook(engine, {turnId: 'holder', index: 0, model: 'system.ai.claude', messageCount: 1}, () => (async function* () {heldReady.open(); await locked.wait; yield {kind: 'text', index: 0, text: 'x'};})());
  const holderChunk = holder.next(); await heldReady.wait; denied = true;
  const legacy = hook(engine, {turnId: 'legacy', index: 0, model: 'databricks-claude', messageCount: 1}, () => (async function* () {delivered = true; yield {kind: 'text', index: 0, text: 'x'};})());
  const legacyChunk = legacy.next().catch(() => undefined); await clock.advance(0); expire(); await clock.advance(0);
  const continued = logged && delivered; locked.open(); await Promise.all([holderChunk, legacyChunk]); expect(continued).toBe(true);
  await holder.return(); await legacy.return();
});

for (const outcome of ['error', 'cowork'] as const) test(`a legacy holder handles ${outcome}`, async ($, on) => {
  const clock = mock.clock(on), hooks = await directHooks(), hold = latch(), holderStarted = latch(), waiterWaiting = latch();
  const env: Record<string, string> = {...routed, SMART_ROUTER_NAME: 'task_v3', UCODE_SESSION_ENV_FILE: '/session/env.json', CLAUDE_CODE_EXTRA_BODY: body};
  const engine = (id: string) => ({
    env: {get: async (name: string) => env[name], set: async (name: string, value: string) => {env[name] = value;}},
    session: {model: async () => 'system.ai.claude'}, fs: {read: async () => JSON.stringify({ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1'})},
    settings: {read: async () => {if (id === 'waiter') waiterWaiting.open(); return {};}}, clock: {after: () => ({cancel() {}})},
  });
  let legacyBody = '';
  const step = (id: string, model: string) => hooks['turn.step'](engine(id), {turnId: id, index: 0, model, messageCount: 1}, () => (async function* () {
    if (id === 'holder') {holderStarted.open(); await hold.wait; if (outcome === 'error') throw new Error('request failed'); legacyBody = env.CLAUDE_CODE_EXTRA_BODY;}
    const text = outcome === 'error' ? 'ok' : 'x'; yield {kind: 'text', index: 0, text}; return {turnId: id, index: 0, answer: text, toolUses: []};
  })());
  const holder = step('holder', 'databricks-claude'); const first = holder.next().catch((error: Error) => error.message); await holderStarted.wait;
  if (outcome === 'cowork') {
    env.UCODE_SESSION_ENV_FILE = '/session/controls.cowork.json'; let finished = false;
    const toggle = hooks['env.set'](engine('holder'), {name: 'SMART_ROUTER_NAME', value: 'task_v3'}, async () => ({})).then(() => {finished = true;});
    await clock.advance(0); const returnedWhileHeld = finished; hold.open(); await first; await toggle;
    expect(returnedWhileHeld).toBe(true); expect(JSON.parse(legacyBody)[RECIPE_FIELD]).toBeUndefined();
    await hooks['env.set'](engine('holder'), {name: 'SMART_ROUTER_NAME', value: 'task_v3'}, async () => ({})); expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY)[RECIPE_FIELD]).toBe('task_v3');
  }
  const waiter = step('waiter', 'system.ai.claude'); const second = waiter.next();
  if (outcome === 'error') {
    await waiterWaiting.wait; hold.open(); expect(await first).toBe('request failed');
    expect((await second).value).toEqual({kind: 'text', index: 0, text: 'ok'});
  } else await second;
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD]).toBe('task_v3');
  await holder.return(); await waiter.return();
});

for (const marker of [false, true]) test(`${marker ? 'marker' : 'routed'} compatible bodies ${marker ? 'share' : 'queue'} while a conflict waits`, async ($, on) => {
  const env = setup(on, marker ? {UG_CLAUDE_DEFAULT_MODEL: 'system.ai.root', UCODE_SESSION_ENV_FILE: '/session/env.cowork.json', CLAUDE_CODE_EXTRA_BODY: '{"smart_router_recipe_name":"caller"}'} : {...routed, ANTHROPIC_DEFAULT_OPUS_MODEL: 'system.ai.opus', SMART_ROUTER_NAME: 'task_v3', CLAUDE_CODE_EXTRA_BODY: body}, '2.1.325'), clock = clocks.get(env)!;
  if (marker) { on('session.id', () => ({value: 'session'})); on('store.get', (_$, e) => ({value: e.key.endsWith(':legacy') ? routed : undefined})); }
  const notices: string[] = []; on('ui.log', (_$, e) => {notices.push(e.text); return {value: undefined};});
  const holderHold = latch(), legacyHold = latch(), holderStarted = latch(), step = steps($);
  const seen: Record<string, Record<string, unknown>> = {}, raw: Record<string, string> = {};
  on('turn.step', async function* (_$, e) {
    if (e.turnId === 'uc') {holderStarted.open(); await holderHold.wait;}
    raw[e.turnId] = env.CLAUDE_CODE_EXTRA_BODY!; seen[e.turnId] = JSON.parse(raw[e.turnId]!);
    if (e.turnId === 'legacy') await legacyHold.wait;
    return yield* oneChunk(e.turnId);
  });
  await $.session.start(start);
  const uc = step('uc', 'system.ai.claude'); const first = uc.next(); await holderStarted.wait;
  const legacy = step('legacy', 'databricks-claude'); const second = legacy.next(); await clock.advance(0);
  const peer1 = step('peer1', 'opus'); const fourth = peer1.next(); await clock.advance(0);
  const peer2 = step('peer2', 'system.ai.claude'); const fifth = peer2.next(); await clock.advance(0);
  const compatibleStarted = !!seen.peer1 && !!seen.peer2 && (marker ? !!seen.legacy : !seen.legacy);
  await clock.advance(marker ? 0 : 1000);
  const legacyAfterDeadline = !!seen.legacy; const follower = step('follower', 'system.ai.claude'); const third = follower.next(); await clock.advance(0);
  holderHold.open(); legacyHold.open(); await Promise.all([first, second, third, fourth, fifth]);
  expect(compatibleStarted).toBe(marker); expect(legacyAfterDeadline).toBe(true);
  for (const id of ['peer1', 'peer2']) expect(seen[id]?.[RECIPE_FIELD]).toBe(marker ? 'caller' : 'task_v3');
  for (const id of ['uc', 'legacy', 'follower']) expect(seen[id]?.[RECIPE_FIELD]).toBe(marker ? 'caller' : 'task_v3');
  if (!marker) {expect(notices.length).toBeGreaterThan(0); expect(raw.legacy).toBe('{"caller_field":"keep","smart_router_recipe_name":"task_v3"}');}
  await uc.return(); await legacy.return(); await follower.return(); await peer1.return(); await peer2.return();
});

for (const markerHolder of [false, true]) for (const stall of [false, true])
  test(`a ${markerHolder ? 'marker' : 'routed'} holder with a ${stall ? 'stalled' : 'finishing'} writer`, async ($, on) => {
    const clock = mock.clock(on), hook = (await directHooks())['turn.step'];
    const env: Record<string, string> = {...routed, SMART_ROUTER_NAME: 'task_v3', UG_CLAUDE_DEFAULT_MODEL: 'system.ai.root', CLAUDE_CODE_EXTRA_BODY: '{"caller_field":"keep","smart_router_recipe_name":"stale"}'};
    const holderHold = latch(), holderReady = latch(), writeHold = latch(), writerReady = latch();
    const timers: Record<number, () => void> = {}; const notices: string[] = []; let legacyBody = '';
    const engine = (id: string) => ({
      env: {get: async (name: string) => markerHolder && id === 'holder' && name.startsWith('ENABLE_SMART_ROUTING') ? undefined : env[name],
        set: async (name: string, value: string) => {if (id === 'writer' && name === 'CLAUDE_CODE_EXTRA_BODY') {writerReady.open(); await writeHold.wait;} env[name] = value;}},
      settings: {read: async () => ({})}, clock: {after: (ms: number, fire: () => void) => {timers[ms] = fire; return {cancel() {}};}}, ui: {log: (message: string) => {notices.push(message);}},
    });
    const step = (id: string, model: string) => hook(engine(id), {turnId: id, agentId: id, index: 0, model, messageCount: 1}, () => (async function* () {
      if (id === 'holder') {holderReady.open(); await holderHold.wait;} if (id === 'legacy') legacyBody = env.CLAUDE_CODE_EXTRA_BODY;
      yield {kind: 'text', index: 0, text: 'x'};
    })());
    const seed = step('seed', 'system.ai.claude'); await seed.next(); await seed.return();
    const holder = step('holder', 'system.ai.claude'); const first = holder.next(); await holderReady.wait;
    env.UG_CLAUDE_DEFAULT_MODEL = 'system.ai.other';
    const writer = step('writer', 'system.ai.claude'); const second = writer.next(); await clock.advance(0); if (!markerHolder) timers[GATE_WAIT_MS](); await writerReady.wait;
    const legacy = step('legacy', 'databricks-claude'); let result: unknown;
    const third = legacy.next().then((value: unknown) => {result = value;}, (error: unknown) => {result = error;});
    await clock.advance(0); timers[GATE_WAIT_MS](); await clock.advance(0);
    const sentAtOneSecond = !!result; holderHold.open(); await first;
    if (stall) {timers[GATE_PROTECTED_WAIT_MS](); await clock.advance(0);}
    const sentBeforeWrite = !!result && typeof result === 'object' && 'done' in result && result.done === false; writeHold.open(); await Promise.all([second, third]);
    expect(sentAtOneSecond).toBe(false); expect(sentBeforeWrite).toBe(stall);
    expect(JSON.parse(legacyBody)[RECIPE_FIELD]).toBe(stall ? 'task_v3' : 'stale');
    if (stall) expect(notices.length).toBeGreaterThan(0);
    await holder.return(); await writer.return(); await legacy.return();
  });

for (const [kind, route] of [['marker', 'legacy'], ['marker', 'uc'], ['marker', 'main'], ['marker', 'unknown'], ['unknown', 'unknown'], ['enabled', 'disabled'], ['enabled', 'unknown']] as const)
for (const timeout of kind === 'enabled' && route === 'disabled' ? [false, true] : [false])
  test(`${kind} and ${route} ${timeout ? 'fall back at the deadline' : 'preserve their admission behavior'}`, async ($, on) => {
    const env = setup(on, {UG_CLAUDE_DEFAULT_MODEL: 'system.ai.root', SMART_ROUTER_NAME: 'task_v3', UCODE_SESSION_ENV_FILE: '/session/env.cowork.json',
      CLAUDE_CODE_EXTRA_BODY: '{"caller_field":"keep","smart_router_recipe_name":"caller"}'}, '2.1.325', false), clock = clocks.get(env)!;
    let settingsReady = kind === 'enabled';
    on('settings.read', () => settingsReady ? {value: {}} : new Promise(() => {}));
    on('session.id', () => ({value: 'session'}));
    on('store.get', (_$, e) => ({value: e.key.includes(':holder') && kind === 'marker' ? undefined : (route === 'disabled' || route === 'unknown') && e.key.includes(':waiting') ? {ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0'} : routed}));
    on('fs.read', () => ({value: '{"ENABLE_SMART_ROUTING_SUBAGENT_ONLY":"1"}'}));
    const notices: string[] = []; on('ui.log', (_$, e) => {notices.push(e.text); return {value: undefined};});
    const hold = latch(), holderStarted = latch(), step = steps($);
    const seen: Record<string, Record<string, unknown>> = {}; let requestCalls = 0;
    on('turn.step', async function* (_$, e) {
      if (e.turnId === 'holder') {holderStarted.open(); await hold.wait; env.CLAUDE_CODE_EXTRA_BODY = JSON.stringify({...JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!), external: 'new'});}
      else requestCalls++;
      seen[e.turnId] = JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!);
      return yield* oneChunk(e.turnId);
    });
    await $.session.start(start);
    const holder = step('holder', kind === 'unknown' ? 'bare-model' : 'system.ai.claude');
    const first = holder.next(); if (kind === 'unknown') await clock.advance(500); await holderStarted.wait; settingsReady = route !== 'unknown';
    if (route === 'main') env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY = '1';
    const id = route === 'main' ? 'main' : 'waiting', model = route === 'legacy' ? 'databricks-claude' : 'system.ai.claude';
    const waiting = step(id, model); const second = waiting.next();
    await clock.advance(0); if (route === 'unknown') await clock.advance(500); if (timeout) await clock.advance(1000);
    const beforeRelease = requestCalls; hold.open(); await Promise.all([first, second]);
    const ungated = kind === 'marker';
    expect(beforeRelease).toBe(ungated || timeout ? 1 : 0); expect(requestCalls).toBe(1);
    const expectedRecipe = route === 'legacy' ? 'caller' : route === 'disabled' || route === 'unknown' ? 'DISABLED' : 'task_v3';
    expect(seen[id]?.[RECIPE_FIELD]).toBe(expectedRecipe); if (!ungated && !timeout) expect(seen[id]?.external).toBe('new');
    if (timeout) expect(notices.length).toBeGreaterThan(0);
    await holder.return(); await waiting.return();
  });

test('a failed body write releases the route gate for the next request', async ($, on) => {
  let failBodyWrite = false;
  const env = setup(on, {...routed, SMART_ROUTER_NAME: 'task_v3', CLAUDE_CODE_EXTRA_BODY: body}, '2.1.325', true, (name, value) => {
    if (failBodyWrite && name === 'CLAUDE_CODE_EXTRA_BODY') {failBodyWrite = false; throw new Error('body write failed');}
    env[name] = value;
  });
  let ucStarted = false;
  on('turn.step', async function* ($, e) {
    if (e.turnId === 'uc') ucStarted = true;
    yield { kind: 'text', index: 0, text: 'x' } as const;
    return { turnId: e.turnId, index: e.index, answer: 'x', toolUses: [], stopReason: 'end_turn', usage: null } as const;
  });
  await $.session.start(start);
  failBodyWrite = true;
  const failed = $.turn.step({ turnId: 'legacy', agentId: 'legacy', index: 0,
    model: 'databricks-claude-opus-4-8', messageCount: 1 });
  // Claude skips a failed hook and continues the native turn.
  expect((await failed.next()).value).toEqual({ kind: 'text', index: 0, text: 'x' });
  expect(failBodyWrite).toBe(false);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD]).toBe('task_v3');

  const next = $.turn.step({ turnId: 'uc', agentId: 'uc', index: 0,
    model: 'system.ai.claude-opus-4-8', messageCount: 1 });
  // A leaked gate cannot make progress while its mock deadline is frozen.
  await next.next();
  expect(ucStarted).toBe(true);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD]).toBe('task_v3');
});

test('session controls override the launch flags', async ($, on) => {
  const env = setup(on, {
    ...routed, SMART_ROUTER_NAME: 'task_v3', UCODE_SESSION_ENV_FILE: '/session/env.json',
    CLAUDE_CODE_EXTRA_BODY: `{"caller_field":"keep","${RECIPE_FIELD}":"task_v3"}`,
  });
  let enabled = false;
  on('fs.read', () => ({ value: JSON.stringify({ ENABLE_SMART_ROUTING_SUBAGENT_ONLY: enabled ? '1' : '0' }) }));
  const event = { turnId: 'parent', index: 0, model: 'system.ai.claude-opus-4-8', messageCount: 1 } as const;
  const chunk = { kind: 'text', index: 0, text: 'Answer' } as const;
  const result = { turnId: event.turnId, index: event.index, answer: chunk.text, toolUses: [], stopReason: 'end_turn', usage: null } as const;
  on('turn.step', async function* () { yield chunk; return result; });
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({ caller_field: 'keep', [RECIPE_FIELD]: 'DISABLED' });
  for (const value of [true, false] as const) {
    enabled = value;
    // Settings can reload between steps and restore a stale body.
    env.CLAUDE_CODE_EXTRA_BODY = `{"caller_field":"keep","${RECIPE_FIELD}":"stale"}`;
    const stream = $.turn.step(event);
    expect(await stream.next()).toEqual({ done: false, value: chunk });
    expect(await stream.next()).toEqual({ done: true, value: result });
    expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
      caller_field: 'keep', [RECIPE_FIELD]: value ? 'task_v3' : 'DISABLED',
    });
  }
});

test('under an agent-view launch each session carries its own routing state in the recipe', async ($, on) => {
  const env = setup(on, {
    ...routed, SMART_ROUTER_NAME: 'task_v3', UCODE_SESSION_ENV_FILE: '/session/env.json',
    UCODE_SESSION_CONTROLS_DIR: '/session/sessions',
    CLAUDE_CODE_EXTRA_BODY: `{"caller_field":"keep","${RECIPE_FIELD}":"task_v3"}`,
  });
  let session = 'session-a';
  const files: Record<string, string> = {
    '/session/env.json': '{}',
    '/session/sessions/session-a.json': JSON.stringify({ ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' }),
    '/session/sessions/sibling.json': '{}',
  };
  on('session.id', () => ({ value: session }));
  on('fs.read', ($, e) => (e.path in files ? { value: files[e.path] } : { deny: 'ENOENT' }));
  const event = { turnId: 'parent', index: 0, model: 'system.ai.claude-opus-4-8', messageCount: 1 } as const;
  const chunk = { kind: 'text', index: 0, text: 'Answer' } as const;
  const result = { turnId: event.turnId, index: event.index, answer: chunk.text, toolUses: [], stopReason: 'end_turn', usage: null } as const;
  on('turn.step', async function* () { yield chunk; return result; });
  await $.session.start(start);
  // One session turned routing off; a sibling under the same launch did not.
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD]).toBe('DISABLED');
  session = 'sibling';
  env.CLAUDE_CODE_EXTRA_BODY = `{"caller_field":"keep","${RECIPE_FIELD}":"stale"}`;
  const stream = $.turn.step(event);
  expect(await stream.next()).toEqual({ done: false, value: chunk });
  expect(await stream.next()).toEqual({ done: true, value: result });
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)[RECIPE_FIELD]).toBe('task_v3');
});

test('the marker is copied into the body on every turn', async ($, on) => {
  const env = setup(on, {
    ...routed, UG_CLAUDE_DEFAULT_MODEL: 'system.ai.claude-opus-5-5', CLAUDE_CODE_EXTRA_BODY: body,
  });
  const { event, chunk, result } = turn(on);
  const expected = {
    caller_field: 'keep', [RECIPE_FIELD]: 'stable', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5',
  };
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual(expected);
  env.CLAUDE_CODE_EXTRA_BODY = body;
  await stepTurn($.turn.step(event), chunk, result);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual(expected);
});

test('an unset, empty, or whitespace-only marker preserves a caller-set or inherited default_model on a routed launch', async ($, on) => {
  // Preserving, never deleting: a nested launch inherits the parent's body, and a marker that is
  // absent or blank writes nothing, so the caller's field stays while the recipe is still recorded.
  const caller = `{"caller_field":"keep","${DEFAULT_MODEL_FIELD}":"caller-model"}`;
  const env = setup(on, { ...routed });
  for (const marker of [undefined, '', '   ']) {
    env.UG_CLAUDE_DEFAULT_MODEL = marker;
    env.CLAUDE_CODE_EXTRA_BODY = caller;
    await $.session.start(start);
    expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
      caller_field: 'keep', [DEFAULT_MODEL_FIELD]: 'caller-model', [RECIPE_FIELD]: 'stable',
    });
  }
});

test('an unset marker keeps a caller default_model on an unrouted body untouched', async ($, on) => {
  // Nothing ug manages applies: the body is byte-identical, including the caller's field.
  const caller = `{"caller_field":"keep","${DEFAULT_MODEL_FIELD}":"caller-model"}`;
  const env = setup(on, { ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0', CLAUDE_CODE_EXTRA_BODY: caller });
  await $.session.start(start);
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(caller);
});

// Cowork sessions freeze the recipe per main turn and per child; the child state lives in
// the store keyed by session and agent.
test('Cowork toggles freeze the current turn and each launched child independently', async ($, on) => {
  const env = setup(on, {...routed, ENABLE_SMART_ROUTING_V2: '1', SMART_ROUTER_NAME: 'task_v3',
    UCODE_SESSION_ENV_FILE: '/session/controls.cowork.json', CLAUDE_CODE_EXTRA_BODY: body});
  let enabled = true;
  const stored = new Map<string, any>();
  on('fs.read', () => ({value: JSON.stringify({ENABLE_SMART_ROUTING_SUBAGENT_ONLY: enabled ? '1' : '0'})}));
  on('store.get', ($, e) => ({value: stored.get(e.key)}));
  on('store.set', ($, e) => {stored.set(e.key, e.value); return {value: undefined};});
  on('session.id', () => ({value: 'cowork-session'}));
  on('session.end', () => ({sessionId: 'cowork-session'}));
  on('agent.spawn', ($, e) => ({agentId: e.name, model: e.parentModel}));
  const observed: {turn: string; agent?: string; recipe: string}[] = [];
  on('turn.step', async function* ($, e) {
    observed.push({turn: e.turnId, agent: e.agentId, recipe: JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!).smart_router_recipe_name});
    return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], stopReason: 'end_turn', usage: null};
  });
  const step = async (turnId: string, agentId?: string) => {
    const stream = $.turn.step({turnId, agentId, index: 0, model: 'system.ai.claude-opus-4-8', messageCount: 1});
    await stream.next();
  };
  const spawn = async (name: string, resume?: string) => $.agent.spawn({tool_use_id: name, name, resume,
    description: name, subagentType: 'general-purpose', provider: {plugin: 'engine', tier: 'core'},
    prompt: 'Read the file', parentModel: 'parent', background: true, fork: false,
    permissionMode: 'default', cwd: '/work'});
  await $.session.start(start);
  await step('parent-on');
  await spawn('child-on');
  enabled = false;
  await step('parent-on');
  await step('child-first-turn', 'child-on');
  await step('parent-off');
  await spawn('child-off');
  enabled = true;
  await step('child-off-first-turn', 'child-off');
  await step('parent-back-on');
  await spawn('child-on', 'child-on');
  await step('resumed-child', 'child-on');
  await $.session.end({reason: 'resume'});
  enabled = false;
  await step('restored-child', 'child-on');
  expect(observed.map(row => row.recipe)).toEqual([
    'task_v3', 'task_v3', 'task_v3', 'DISABLED', 'DISABLED', 'task_v3', 'task_v3', 'task_v3',
  ]);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!).caller_field).toBe('keep');
  expect(stored.size).toBe(2);
});

test('invalid Cowork controls disable attribution until repaired', async ($, on) => {
  const env = setup(on, {...routed, ENABLE_SMART_ROUTING_V2: '1', SMART_ROUTER_NAME: 'task_v3',
    UCODE_SESSION_ENV_FILE: '/session/controls.cowork.json', CLAUDE_CODE_EXTRA_BODY: body});
  let contents = '';
  on('fs.read', () => {
    if (contents === 'unreadable') throw new Error('Controls are unreadable');
    return {value: contents};
  });
  on('turn.step', async function* ($, e) {
    return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], stopReason: 'end_turn', usage: null};
  });
  const cases = ['{broken', 'null', '[]', '{}',
    '{"ENABLE_SMART_ROUTING_SUBAGENT_ONLY":"yes"}',
    '{"ENABLE_SMART_ROUTING_SUBAGENT_ONLY":true}', 'unreadable',
    '{"ENABLE_SMART_ROUTING_SUBAGENT_ONLY":"1"}'];
  for (const [index, value] of cases.entries()) {
    contents = value;
    const stream = $.turn.step({turnId: `turn-${index}`, index: 0, model: 'system.ai.claude-opus-4-8', messageCount: 1});
    await stream.next();
    expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({caller_field: 'keep',
      [RECIPE_FIELD]: index === cases.length - 1 ? 'task_v3' : 'DISABLED'});
  }
});

test('unavailable attribution storage preserves an admitted Cowork child', async ($, on) => {
  setup(on, {...routed, UCODE_SESSION_ENV_FILE: '/session/controls.cowork.json'});
  on('fs.read', () => ({value: JSON.stringify(routed)}));
  on('session.id', () => ({value: 'session-one'}));
  on('store.set', () => {throw new Error('Storage unavailable');});
  on('agent.spawn', () => ({agentId: 'child-one', model: 'child-model'}));
  const result = await $.agent.spawn({tool_use_id: 'one', name: 'child', description: 'Read file',
    subagentType: 'general-purpose', provider: {plugin: 'engine', tier: 'core'},
    prompt: 'Read the file', parentModel: 'parent', background: true, fork: false,
    permissionMode: 'default', cwd: '/work'});
  expect(result).toEqual({agentId: 'child-one', model: 'child-model'});
});

test('a Cowork session carrying only the marker gains no recipe', async ($, on) => {
  // A Cowork turn records off explicitly, but this launch never routed — the marker alone
  // says ug launched it — so a body without a recipe stays recipe-less; only the model
  // report is ug's to write.
  const { event, chunk, result } = turn(on);
  const env = setup(on, {
    UG_CLAUDE_DEFAULT_MODEL: 'system.ai.claude-opus-5-5',
    UCODE_SESSION_ENV_FILE: '/session/controls.cowork.json',
    CLAUDE_CODE_EXTRA_BODY: body,
  });
  await $.session.start(start);
  await stepTurn($.turn.step(event), chunk, result);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
    caller_field: 'keep', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5',
  });
});

const UG_AGENT = 'ucode/1.2.3 claude/2.1.290 (linux ubuntu-24.04; x86_64)';

test('an interactive session appends the cli entrypoint to the ug User-Agent', async ($, on) => {
  const env = setup(on, { ANTHROPIC_CUSTOM_HEADERS: `X-Team: eng\nUser-Agent: ${UG_AGENT}` });

  await $.session.start(start);

  expect(env.ANTHROPIC_CUSTOM_HEADERS).toBe(
    'X-Team: eng\nUser-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.290 (external, cli) (linux ubuntu-24.04; x86_64)',
  );
});

test('a non-interactive session appends the sdk-cli entrypoint', async ($, on) => {
  const env = setup(on, { ANTHROPIC_CUSTOM_HEADERS: `User-Agent: ${UG_AGENT}` });

  await $.session.start({ ...start, isInteractive: false });

  expect(env.ANTHROPIC_CUSTOM_HEADERS).toBe(
    'User-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.290 (external, sdk-cli) (linux ubuntu-24.04; x86_64)',
  );
});

test('an admin User-Agent is left untouched', async ($, on) => {
  const admin = 'User-Agent: corp-agent/1 claude/2.1.290 (linux; x86_64)';
  const env = setup(on, { ANTHROPIC_CUSTOM_HEADERS: admin });

  await $.session.start({ ...start, isInteractive: false });

  expect(env.ANTHROPIC_CUSTOM_HEADERS).toBe(admin);
});

test('missing headers or a usable configured Claude version leave the User-Agent untouched', () => {
  const unknown = 'User-Agent: ucode/1.2.3 claude/unknown (linux; x86_64)';
  expect(withEntrypoint(unknown, true)).toBeUndefined();
  expect(withEntrypoint(unknown, false, 'invalid')).toBeUndefined();
  expect(withEntrypoint('User-Agent: ucode/1.2.3 (linux; x86_64)', false)).toBeUndefined();
  expect(withEntrypoint('X-Team: eng', true)).toBeUndefined();
});

test('a running version tags an unknown configured version in both modes', async ($, on) => {
  const original = 'User-Agent: ucode/1.2.3 claude/unknown (macos 26.7; arm64)';
  const env = setup(on, { ANTHROPIC_CUSTOM_HEADERS: original }, '2.1.325');
  for (const [interactive, entrypoint] of [[true, 'cli'], [false, 'sdk-cli']] as const) {
    env.ANTHROPIC_CUSTOM_HEADERS = original;
    await $.session.start({ ...start, isInteractive: interactive });
    expect(env.ANTHROPIC_CUSTOM_HEADERS).toBe(
      `User-Agent: ucode/1.2.3 claude/unknown claude-code/2.1.325 (external, ${entrypoint}) (macos 26.7; arm64)`,
    );
  }
});

test('unknown interactivity never defaults to interactive', async ($, on) => {
  const header = `User-Agent: ${UG_AGENT}`;
  const env = setup(on, { ANTHROPIC_CUSTOM_HEADERS: header });

  await $.session.start({ surface: 'terminal', cwd: '/work' } as never);

  expect(env.ANTHROPIC_CUSTOM_HEADERS).toBe(header);
  expect(withEntrypoint(header, undefined)).toBeUndefined();
});

test('identical entrypoint tags are unchanged', () => {
  const tagged = 'User-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.290 (external, cli) (linux; x86_64)';
  expect(withEntrypoint(tagged, true, '2.1.290')).toBeUndefined();
  expect(withEntrypoint(tagged, true, '2.1.325')).toBe(
    'User-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.325 (external, cli) (linux; x86_64)',
  );
});

test('unchanged entrypoint tags are not rewritten on later turns', async ($, on) => {
  const original = 'User-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.290 (external, cli) (linux; x86_64)';
  const env: Record<string, string | undefined> = { ANTHROPIC_CUSTOM_HEADERS: original };
  let writes = 0;
  on('session.version', () => ({ value: { version: '2.1.290' } }));
  on('env.get', ($, e) => ({ value: env[e.name] }));
  on('env.set', ($, e) => { writes++; env[e.name] = e.value; return { value: undefined }; });
  on('session.start', ($, e) => ({ cwd: e.cwd }));
  on('turn.step', async function* ($, e) {
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'end_turn', usage: null };
  });

  await $.session.start(start);
  for (let i = 0; i < 2; i++) {
    const stream = $.turn.step({ turnId: 'parent', index: i, model: 'system.ai.claude-opus-4-8', messageCount: 1 });
    await stream.next();
  }
  expect(writes).toBe(0);
  expect(env.ANTHROPIC_CUSTOM_HEADERS).toBe(original);
});

test('nested sessions replace inherited entrypoint tags in both directions', async ($, on) => {
  const original = 'X-Team: eng\nUser-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.290 (external, cli) (linux; x86_64)';
  const env = setup(on, { ANTHROPIC_CUSTOM_HEADERS: original }, '2.1.325');

  await $.session.start({ ...start, isInteractive: false });
  expect(env.ANTHROPIC_CUSTOM_HEADERS).toBe(
    'X-Team: eng\nUser-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.325 (external, sdk-cli) (linux; x86_64)',
  );
  await $.session.start(start);
  expect(env.ANTHROPIC_CUSTOM_HEADERS).toBe(
    'X-Team: eng\nUser-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.325 (external, cli) (linux; x86_64)',
  );
});

test('foreign or older Claude User-Agents remain untouched', () => {
  expect(withEntrypoint('User-Agent: ucode/1.2.3 claude-code/2.1.325 (linux ubuntu-24.04; x86_64)', true)).toBeUndefined();
  expect(withEntrypoint('User-Agent: corp/1 claude-cli/2.1.325 (external, cli) (linux; x86_64)', false)).toBeUndefined();
  expect(withEntrypoint('User-Agent: ucode/1.2.3 claude/2.1.290 claude-cli/2.1.325 (external, cli) (linux; x86_64)', false)).toBeUndefined();
  expect(withEntrypoint('User-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.325 (internal, cli) (linux; x86_64)', false)).toBeUndefined();
  expect(withEntrypoint('User-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.290 (external, cli) claude-cli/2.1.325 (linux; x86_64)', false)).toBeUndefined();
});

test('running version wins over configure-time version, with a safe fallback', async ($, on) => {
  const env = setup(on, { ANTHROPIC_CUSTOM_HEADERS: `User-Agent: ${UG_AGENT}` }, '2.1.325');
  await $.session.start(start);
  expect(env.ANTHROPIC_CUSTOM_HEADERS).toBe(
    'User-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.325 (external, cli) (linux ubuntu-24.04; x86_64)',
  );
  expect(withEntrypoint(`User-Agent: ${UG_AGENT}`, true, 'bad version')).toBe(
    'User-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.290 (external, cli) (linux ubuntu-24.04; x86_64)',
  );
});

test('entrypoint tagging preserves CRLF headers', () => {
  const original = `X-Team: eng\r\nUser-Agent: ${UG_AGENT}\r\nX-Launch: kept`;
  expect(withEntrypoint(original, true, '2.1.325')).toBe(
    'X-Team: eng\r\nUser-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.325 (external, cli) (linux ubuntu-24.04; x86_64)\r\nX-Launch: kept',
  );
});

test('an unavailable running version falls back to the configured version', async ($, on) => {
  const env: Record<string, string | undefined> = { ANTHROPIC_CUSTOM_HEADERS: `User-Agent: ${UG_AGENT}` };
  on('session.version', () => { throw new Error('version unavailable'); });
  on('env.get', ($, e) => ({ value: env[e.name] }));
  on('env.set', ($, e) => { env[e.name] = e.value; return { value: undefined }; });
  on('session.start', ($, e) => ({ cwd: e.cwd }));

  await $.session.start(start);

  expect(env.ANTHROPIC_CUSTOM_HEADERS).toBe(
    'User-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.290 (external, cli) (linux ubuntu-24.04; x86_64)',
  );
});

test('header access failures do not block the recipe or event forwarding', async ($, on) => {
  const original = `User-Agent: ${UG_AGENT}`;
  const env: Record<string, string | undefined> = {
    ...routed, ANTHROPIC_CUSTOM_HEADERS: original, CLAUDE_CODE_EXTRA_BODY: body,
  };
  let failedOperation: 'get' | 'set' = 'get';
  on('session.model', () => ({ value: 'system.ai.claude-opus-4-8' }));
  on('settings.read', () => ({ value: {} }));
  on('session.version', () => ({ value: { version: '2.1.325' } }));
  on('env.get', ($, e) => {
    if (e.name === 'ANTHROPIC_CUSTOM_HEADERS' && failedOperation === 'get') throw new Error('header read failed');
    return { value: env[e.name] };
  });
  on('env.set', ($, e) => {
    if (e.name === 'ANTHROPIC_CUSTOM_HEADERS' && failedOperation === 'set') throw new Error('header write failed');
    env[e.name] = e.value;
    return { value: undefined };
  });
  on('session.start', ($, e) => ({ cwd: e.cwd }));
  const event = { turnId: 'parent', index: 0, model: 'system.ai.claude-opus-4-8', messageCount: 1 } as const;
  const chunk = { kind: 'text', index: 0, text: 'Answer' } as const;
  const result = { turnId: event.turnId, index: event.index, answer: chunk.text, toolUses: [], stopReason: 'end_turn', usage: null } as const;
  on('turn.step', async function* () { yield chunk; return result; });

  for (const operation of ['get', 'set'] as const) {
    failedOperation = operation;
    env.CLAUDE_CODE_EXTRA_BODY = body;
    expect((await $.session.start(start)).cwd).toBe('/work');
    expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({ caller_field: 'keep', [RECIPE_FIELD]: 'stable' });
    env.CLAUDE_CODE_EXTRA_BODY = body;
    const stream = $.turn.step(event);
    expect(await stream.next()).toEqual({ done: false, value: chunk });
    expect(await stream.next()).toEqual({ done: true, value: result });
    expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({ caller_field: 'keep', [RECIPE_FIELD]: 'stable' });
    expect(env.ANTHROPIC_CUSTOM_HEADERS).toBe(original);
  }
});

test('repeated turns restore one entrypoint and preserve launch headers in both modes', async ($, on) => {
  const original = `X-Team: eng\nUser-Agent: ${UG_AGENT}\nX-Launch: kept`;
  const env = setup(on, { ANTHROPIC_CUSTOM_HEADERS: original });
  const event = { turnId: 'parent', index: 1, model: 'system.ai.claude-opus-4-8', messageCount: 3 };
  on('turn.step', async function* () {
    return { turnId: event.turnId, index: event.index, answer: '', toolUses: [], stopReason: 'end_turn', usage: null } as const;
  });
  for (const [interactive, entrypoint] of [[true, 'cli'], [false, 'sdk-cli']] as const) {
    env.ANTHROPIC_CUSTOM_HEADERS = original;
    await $.session.start({ ...start, isInteractive: interactive });
    for (let i = 0; i < 3; i++) {
      if (i === 1) env.ANTHROPIC_CUSTOM_HEADERS = original;
      const stream = $.turn.step(event);
      await stream.next();
      expect(env.ANTHROPIC_CUSTOM_HEADERS).toBe(
        `X-Team: eng\nUser-Agent: ucode/1.2.3 claude/2.1.290 claude-code/2.1.290 (external, ${entrypoint}) (linux ubuntu-24.04; x86_64)\nX-Launch: kept`,
      );
    }
  }
});
