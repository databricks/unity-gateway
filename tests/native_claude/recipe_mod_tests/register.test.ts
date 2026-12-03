import type { On } from 'claude-code';
import { expect, test } from 'claude-code/testing';
import { DEFAULT_MODEL_FIELD, RECIPE_FIELD } from '../hooks/constants.ts';

const start = { surface: 'terminal', isInteractive: true, cwd: '/work' } as const;
const body = '{"caller_field":"keep"}';
const routed = { ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1' };

function setup(
  on: On,
  env: Record<string, string | undefined>,
  {store = {}, session = 'session-one'}: {store?: Record<string, unknown>; session?: string} = {},
) {
  on('env.get', ($, e) => ({ value: env[e.name] }));
  on('env.set', ($, e) => { env[e.name] = e.value; return { value: undefined }; });
  on('session.start', ($, e) => ({ cwd: e.cwd }));
  on('session.id', () => ({ value: session }));
  on('store.get', (_, e) => ({ value: store[e.key] }));
  on('store.set', (_, e) => { store[e.key] = e.value; return { value: undefined }; });
  return {env, store};
}

// The one-chunk turn the gated tests step through, with the stream's recorded expectations.
const turn = (on: On) => {
  const event = { turnId: 'parent', index: 0, model: 'parent-model', messageCount: 1 } as const;
  const chunk = { kind: 'text', index: 0, text: 'Answer' } as const;
  const result = {
    turnId: event.turnId, index: event.index, answer: chunk.text, toolUses: [],
    stopReason: 'end_turn', usage: null,
  } as const;
  on('turn.step', async function* () { yield chunk; return result; });
  return { event, chunk, result };
};

async function step(
  stream: AsyncGenerator<unknown, unknown>,
  chunk: unknown,
  result: unknown,
) {
  expect(await stream.next()).toEqual({ done: false, value: chunk });
  expect(await stream.next()).toEqual({ done: true, value: result });
}

test('a non-ug launch keeps its request body', async ($, on) => {
  const {env} = setup(on, { SMART_ROUTER_NAME: 'task_v3', CLAUDE_CODE_EXTRA_BODY: body });
  await $.session.start(start);
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(body);
});

test('a never-routed body does not gain a disabled recipe', async ($, on) => {
  const {env} = setup(on, { ...routed, ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0', CLAUDE_CODE_EXTRA_BODY: body });
  await $.session.start(start);
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(body);
});

test('a non-routed ug launch gains the model field but no recipe', async ($, on) => {
  // No routing flags at all: the launch-model marker alone says ug launched this session.
  const {env} = setup(on, {
    UG_CLAUDE_SEND_DEFAULT_MODEL: '1', UG_CLAUDE_LAUNCH_MODEL: 'system.ai.claude-opus-5-5',
    CLAUDE_CODE_EXTRA_BODY: body,
  });
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
    caller_field: 'keep', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5',
  });
});

test('an Auto alias resolves to the main model the launch reported', async ($, on) => {
  const {env} = setup(on, {
    ...routed, UG_CLAUDE_SEND_DEFAULT_MODEL: '1',
    UG_CLAUDE_LAUNCH_MODEL: 'system.ai.claude-opus-5-5',
    CLAUDE_CODE_EXTRA_BODY: body,
  });
  on('session.model', () => ({ value: 'ug-auto-0123456789ab-claude-opus-5-5' }));
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
    caller_field: 'keep', [RECIPE_FIELD]: 'stable', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5',
  });
});

test('a default-model-only body is cleared without gaining a recipe', async ($, on) => {
  // Routing is off and the gate is off, but the inherited default_model is ug's field: a
  // stale value would reach older gateways, so it is cleared without gaining a recipe.
  const {env} = setup(
    on,
    {
      ...routed, ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0',
      CLAUDE_CODE_EXTRA_BODY: `{"caller_field":"keep","${DEFAULT_MODEL_FIELD}":"parent-model"}`,
    },
  );
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({caller_field: 'keep'});
});

test('invalid and non-object bodies are left alone', async ($, on) => {
  const {env} = setup(on, { ...routed });
  for (const value of ['not json', '[]', 'null']) {
    env.CLAUDE_CODE_EXTRA_BODY = value;
    await $.session.start(start);
    expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(value);
  }
});

test('the default recipe preserves caller fields', async ($, on) => {
  const {env} = setup(on, { ...routed, CLAUDE_CODE_EXTRA_BODY: body });
  // A model is known, but the gate is off, so the body gains no default_model.
  on('session.model', () => ({ value: 'system.ai.claude-opus-5-5' }));
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({ caller_field: 'keep', [RECIPE_FIELD]: 'stable' });
});

test('session controls override the launch flags', async ($, on) => {
  const {env} = setup(on, {
    ...routed, SMART_ROUTER_NAME: 'task_v3', UCODE_SESSION_ENV_FILE: '/session/env.json',
    CLAUDE_CODE_EXTRA_BODY: `{"caller_field":"keep","${RECIPE_FIELD}":"task_v3"}`,
  });
  let enabled = false;
  on('fs.read', () => ({ value: JSON.stringify({ ENABLE_SMART_ROUTING_SUBAGENT_ONLY: enabled ? '1' : '0' }) }));
  const event = { turnId: 'parent', index: 0, model: 'parent-model', messageCount: 1 } as const;
  const chunk = { kind: 'text', index: 0, text: 'Answer' } as const;
  const result = { turnId: event.turnId, index: event.index, answer: chunk.text, toolUses: [], stopReason: 'end_turn', usage: null } as const;
  on('turn.step', async function* () { yield chunk; return result; });
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({ caller_field: 'keep', [RECIPE_FIELD]: 'DISABLED' });
  for (const value of [true, false] as const) {
    enabled = value;
    // Settings can reload between steps and restore a stale body.
    env.CLAUDE_CODE_EXTRA_BODY = `{"caller_field":"keep","${RECIPE_FIELD}":"stale"}`;
    await step($.turn.step(event), chunk, result);
    expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
      caller_field: 'keep', [RECIPE_FIELD]: value ? 'task_v3' : 'DISABLED',
    });
  }
});

test('the opt-in sends the launch model and keeps it across a model switch', async ($, on) => {
  const {env} = setup(on, { ...routed, UG_CLAUDE_SEND_DEFAULT_MODEL: '1', CLAUDE_CODE_EXTRA_BODY: body });
  const { event, chunk, result } = turn(on);
  let model = 'system.ai.claude-opus-5-5';
  on('session.model', () => ({ value: model }));
  await $.session.start(start);
  const sent = { caller_field: 'keep', [RECIPE_FIELD]: 'stable', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5' };
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual(sent);
  model = 'system.ai.claude-haiku-4-5';
  // The gate is a launch property, so a turn keeps sending the model even if the variable
  // vanishes and a settings reload restores the caller's body.
  env.UG_CLAUDE_SEND_DEFAULT_MODEL = undefined;
  env.CLAUDE_CODE_EXTRA_BODY = body;
  await step($.turn.step(event), chunk, result);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual(sent);
});

test('a session that starts with routing off still reports its launch model once on', async ($, on) => {
  const {env} = setup(on, {
    ...routed, UG_CLAUDE_SEND_DEFAULT_MODEL: '1', UCODE_SESSION_ENV_FILE: '/session/env.json',
    CLAUDE_CODE_EXTRA_BODY: body,
  });
  const { event, chunk, result } = turn(on);
  let model = 'system.ai.claude-opus-5-5';
  on('session.model', () => ({ value: model }));
  let enabled = false;
  on('fs.read', () => ({ value: JSON.stringify({ ENABLE_SMART_ROUTING_SUBAGENT_ONLY: enabled ? '1' : '0' }) }));
  // Routing is off at start: the model field is sent with no recipe, and the switch
  // must not rewrite it once routing turns on.
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
    caller_field: 'keep', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5',
  });
  enabled = true;
  model = 'system.ai.claude-haiku-4-5';
  await step($.turn.step(event), chunk, result);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
    caller_field: 'keep', [RECIPE_FIELD]: 'stable', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5',
  });
});

test('launch flags reading zero send the model field with no recipe', async ($, on) => {
  // The Auto picker and a routing-setup failure launch with every flag at '0'; a gated
  // session still reports its model without gaining a recipe.
  const {env} = setup(on, {
    ...routed,
    ENABLE_SMART_ROUTING_V2: '0',
    ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0',
    UG_CLAUDE_SEND_DEFAULT_MODEL: '1',
    UG_CLAUDE_LAUNCH_MODEL: 'system.ai.claude-opus-5-5',
    CLAUDE_CODE_EXTRA_BODY: body,
  });
  on('session.model', () => ({ value: 'system.ai.claude-opus-5-5' }));
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
    caller_field: 'keep', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5',
  });
});

test('an ungated non-routed launch with no body writes nothing', async ($, on) => {
  const {env} = setup(on, {
    ...routed, ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0', UG_CLAUDE_LAUNCH_MODEL: '',
  });
  await $.session.start(start);
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBeUndefined();
});

test('an ungated non-routed launch leaves the caller body byte-identical', async ($, on) => {
  const irregular = '{"caller_field":"keep" , "spaced": true}';
  const {env} = setup(on, {
    ...routed, ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0', UG_CLAUDE_LAUNCH_MODEL: 'claude-x',
    CLAUDE_CODE_EXTRA_BODY: irregular,
  });
  await $.session.start(start);
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(irregular);
});

test('the launch marker beats a switched session model', async ($, on) => {
  // First-prompt routing switches the session before the mod reads it; the marker names
  // the model the session would have used.
  const {env} = setup(on, {
    ...routed, UG_CLAUDE_SEND_DEFAULT_MODEL: '1',
    UG_CLAUDE_LAUNCH_MODEL: 'system.ai.claude-opus-5-5',
    CLAUDE_CODE_EXTRA_BODY: body,
  });
  on('session.model', () => ({ value: 'system.ai.claude-haiku-4-5' }));
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
    caller_field: 'keep', [RECIPE_FIELD]: 'stable', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5',
  });
});

test('a model report that is empty at session start is not captured later', async ($, on) => {
  const {env} = setup(on, { ...routed, UG_CLAUDE_SEND_DEFAULT_MODEL: '1', CLAUDE_CODE_EXTRA_BODY: body });
  const { event, chunk, result } = turn(on);
  let model = '';
  on('session.model', () => ({ value: model }));
  await $.session.start(start);
  model = 'system.ai.claude-haiku-4-5';
  await step($.turn.step(event), chunk, result);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({ caller_field: 'keep', [RECIPE_FIELD]: 'stable' });
});

test('a gated session with no model drops an inherited default_model', async ($, on) => {
  // A nested launch inherits the parent's gated body; this Auto session reports only the
  // picker alias, so the parent's model must not stand in for its own.
  const {env} = setup(on, {
    ...routed, UG_CLAUDE_SEND_DEFAULT_MODEL: '1',
    CLAUDE_CODE_EXTRA_BODY: `{"caller_field":"keep","${DEFAULT_MODEL_FIELD}":"parent-model"}`,
  });
  on('session.model', () => ({ value: 'ug-auto-0123456789ab-claude-opus-5-5' }));
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({ caller_field: 'keep', [RECIPE_FIELD]: 'stable' });
});

test('an ungated launch drops an inherited default_model', async ($, on) => {
  // Without the opt-in the field is never ours to forward: older gateways reject it outright.
  const {env} = setup(on, {
    ...routed,
    CLAUDE_CODE_EXTRA_BODY: `{"caller_field":"keep","${DEFAULT_MODEL_FIELD}":"parent-model"}`,
  });
  on('session.model', () => ({ value: 'system.ai.claude-opus-5-5' }));
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({ caller_field: 'keep', [RECIPE_FIELD]: 'stable' });
});

// Each test runs a fresh module, so the reloaded-plugin test below seeds the store itself
// with the snapshot a previous module captured; only the store survives a reload.
const SNAPSHOTS = JSON.stringify([{id: 'reload-session', model: 'system.ai.claude-opus-5-5'}]);

test('a reloaded module keeps the first captured launch model', async ($, on) => {
  // The session's model has been switched since the capture the store still holds.
  const {env} = setup(
    on,
    { ...routed, UG_CLAUDE_SEND_DEFAULT_MODEL: '1', CLAUDE_CODE_EXTRA_BODY: body },
    {store: {['launch-model']: SNAPSHOTS}, session: 'reload-session'},
  );
  on('session.model', () => ({ value: 'system.ai.claude-haiku-4-5' }));
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
    caller_field: 'keep', [RECIPE_FIELD]: 'stable', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5',
  });
});

test('a corrupt stored snapshot still starts and is overwritten', async ($, on) => {
  const {env, store} = setup(
    on,
    { ...routed, UG_CLAUDE_SEND_DEFAULT_MODEL: '1', CLAUDE_CODE_EXTRA_BODY: body },
    {store: {'launch-model': 'not json'}},
  );
  on('session.model', () => ({ value: 'system.ai.claude-opus-5-5' }));
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
    caller_field: 'keep', [RECIPE_FIELD]: 'stable', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5',
  });
  // Bad JSON reads as empty, so this capture rewrites the ring instead of wedging it.
  expect(JSON.parse(String(store['launch-model']))[0]).toEqual({
    id: 'session-one', model: 'system.ai.claude-opus-5-5',
  });
});

test('an unrouted child with both inherited fields gets a disabled recipe and no model', async ($, on) => {
  // A child of a gated, routed parent inherits its body, but this session routes nothing.
  const {env} = setup(on, {
    ...routed, UG_CLAUDE_SEND_DEFAULT_MODEL: '1', UCODE_SESSION_ENV_FILE: '/session/env.json',
    CLAUDE_CODE_EXTRA_BODY: `{"caller_field":"keep","${RECIPE_FIELD}":"task_v3","${DEFAULT_MODEL_FIELD}":"parent-model"}`,
  });
  on('fs.read', () => ({ value: JSON.stringify({ ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' }) }));
  on('session.model', () => ({ value: 'ug-auto-0123456789ab-claude-opus-5-5' }));
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
    caller_field: 'keep', [RECIPE_FIELD]: 'DISABLED',
  });
});

// Cowork sessions freeze the recipe per main turn and per child; the child state lives in
// the store keyed by session and agent.
test('Cowork toggles freeze the current turn and each launched child independently', async ($, on) => {
  const {env, store} = setup(
    on,
    {
      ...routed, ENABLE_SMART_ROUTING_V2: '1', SMART_ROUTER_NAME: 'task_v3',
      UCODE_SESSION_ENV_FILE: '/session/controls.cowork.json', CLAUDE_CODE_EXTRA_BODY: body,
    },
    {session: 'cowork-session'},
  );
  let enabled = true;
  on('fs.read', () => ({value: JSON.stringify({ENABLE_SMART_ROUTING_SUBAGENT_ONLY: enabled ? '1' : '0'})}));
  on('session.end', () => ({sessionId: 'cowork-session'}));
  on('agent.spawn', ($, e) => ({agentId: e.name, model: e.parentModel}));
  const observed: {turn: string; agent?: string; recipe: string}[] = [];
  on('turn.step', async function* ($, e) {
    observed.push({turn: e.turnId, agent: e.agentId, recipe: JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!).smart_router_recipe_name});
    return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], stopReason: 'end_turn', usage: null};
  });
  const step = async (turnId: string, agentId?: string) => {
    const stream = $.turn.step({turnId, agentId, index: 0, model: 'parent', messageCount: 1});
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
  expect(Object.keys(store).filter(key => key.startsWith('cowork:')).length).toBe(2);
});

test('invalid Cowork controls disable attribution until repaired', async ($, on) => {
  const {env} = setup(on, {...routed, ENABLE_SMART_ROUTING_V2: '1', SMART_ROUTER_NAME: 'task_v3',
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
    const stream = $.turn.step({turnId: `turn-${index}`, index: 0, model: 'parent', messageCount: 1});
    await stream.next();
    expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({caller_field: 'keep',
      [RECIPE_FIELD]: index === cases.length - 1 ? 'task_v3' : 'DISABLED'});
  }
});

test('unavailable attribution storage preserves an admitted Cowork child', async ($, on) => {
  setup(on, {...routed, UCODE_SESSION_ENV_FILE: '/session/controls.cowork.json'});
  on('fs.read', () => ({value: JSON.stringify(routed)}));
  on('agent.spawn', () => ({agentId: 'child-one', model: 'child-model'}));
  const result = await $.agent.spawn({tool_use_id: 'one', name: 'child', description: 'Read file',
    subagentType: 'general-purpose', provider: {plugin: 'engine', tier: 'core'},
    prompt: 'Read the file', parentModel: 'parent', background: true, fork: false,
    permissionMode: 'default', cwd: '/work'});
  expect(result).toEqual({agentId: 'child-one', model: 'child-model'});
});

test('a failing model report still applies the recipe and starts the session', async ($, on) => {
  const {env} = setup(on, { ...routed, UG_CLAUDE_SEND_DEFAULT_MODEL: '1', CLAUDE_CODE_EXTRA_BODY: body });
  on('session.model', () => { throw new Error('no model to report'); });
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({ caller_field: 'keep', [RECIPE_FIELD]: 'stable' });
});
