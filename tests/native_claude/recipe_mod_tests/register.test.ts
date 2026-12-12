import type { On } from 'claude-code';
import { expect, test } from 'claude-code/testing';
import { DEFAULT_MODEL_FIELD, RECIPE_FIELD } from '../hooks/constants.ts';
import { withEntrypoint } from '../hooks/register.ts';

const start = { surface: 'terminal', isInteractive: true, cwd: '/work' } as const;
const body = '{"caller_field":"keep"}';
const routed = { ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1' };

// A store whose every call rejects, for tests that cover storage failure.
const unavailableStore = (): never => {
  throw new Error('Storage unavailable');
};

function setup(
  on: On,
  env: Record<string, string | undefined>,
  version = '2.1.290',
  {
    store = {},
    session = 'session-one',
  }: {store?: Record<string, unknown> | (() => never); session?: string | (() => string)} = {},
) {
  on('session.version', () => ({ value: { version } }));
  on('env.get', ($, e) => ({ value: env[e.name] }));
  on('env.set', ($, e) => { env[e.name] = e.value; return { value: undefined }; });
  on('session.start', ($, e) => ({ cwd: e.cwd }));
  // A `session.id` hook may only be registered once, so a test that changes the session
  // mid-run passes a getter instead of re-registering it.
  on('session.id', () => ({ value: typeof session === 'function' ? session() : session }));
  on('store.get', (_, e) => {
    if (typeof store === 'function') return store();
    return { value: store[e.key] };
  });
  on('store.set', (_, e) => {
    if (typeof store === 'function') return store();
    store[e.key] = e.value;
    return { value: undefined };
  });
  return env;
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
  // No routing flags at all: the launch-model marker alone says ug launched this session,
  // and the report needs no opt-in.
  const env = setup(on, {
    UG_CLAUDE_LAUNCH_MODEL: 'system.ai.claude-opus-5-5',
    CLAUDE_CODE_EXTRA_BODY: body,
  });
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
    caller_field: 'keep', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5',
  });
});

test('invalid and non-object bodies are left alone', async ($, on) => {
  const env = setup(on, { ...routed });
  for (const value of ['not json', '[]', 'null']) {
    env.CLAUDE_CODE_EXTRA_BODY = value;
    await $.session.start(start);
    expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(value);
  }
});

test('the default recipe preserves caller fields', async ($, on) => {
  const env = setup(on, { ...routed, CLAUDE_CODE_EXTRA_BODY: body });
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({ caller_field: 'keep', [RECIPE_FIELD]: 'stable' });
});

test('session controls override the launch flags', async ($, on) => {
  const env = setup(on, {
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

test('the launch marker is copied into the body on every turn', async ($, on) => {
  const env = setup(on, {
    ...routed, UG_CLAUDE_LAUNCH_MODEL: 'system.ai.claude-opus-5-5', CLAUDE_CODE_EXTRA_BODY: body,
  });
  const { event, chunk, result } = turn(on);
  const expected = {
    caller_field: 'keep', [RECIPE_FIELD]: 'stable', [DEFAULT_MODEL_FIELD]: 'system.ai.claude-opus-5-5',
  };
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual(expected);
  env.CLAUDE_CODE_EXTRA_BODY = body;
  await step($.turn.step(event), chunk, result);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual(expected);
});

test('an empty marker drops an inherited default_model', async ($, on) => {
  // A nested launch inherits the parent's body; with no configured default this session sends none.
  const env = setup(on, {
    ...routed, UG_CLAUDE_LAUNCH_MODEL: '',
    CLAUDE_CODE_EXTRA_BODY: `{"caller_field":"keep","${DEFAULT_MODEL_FIELD}":"parent-model"}`,
  });
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({ caller_field: 'keep', [RECIPE_FIELD]: 'stable' });
});

test('a launch with no model leaves the caller body alone', async ($, on) => {
  // The empty marker means ug pinned no model and the session reports none, so even the
  // report-by-default has nothing to write, whatever body the caller set.
  const irregular = '{"caller_field":"keep" , "spaced": true}';
  const env = setup(on, {
    ...routed, ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0', UG_CLAUDE_LAUNCH_MODEL: '',
  });
  for (const value of [undefined, irregular]) {
    env.CLAUDE_CODE_EXTRA_BODY = value;
    await $.session.start(start);
    expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(value);
  }
});

test('an opted-out launch drops an inherited default_model', async ($, on) => {
  // `UG_CLAUDE_SEND_DEFAULT_MODEL=0` turns the report off for this launch even with a marker,
  // so the field is never ours to forward.
  const env = setup(on, {
    ...routed, UG_CLAUDE_SEND_DEFAULT_MODEL: '0', UG_CLAUDE_LAUNCH_MODEL: 'system.ai.claude-opus-5-5',
    CLAUDE_CODE_EXTRA_BODY: `{"caller_field":"keep","${DEFAULT_MODEL_FIELD}":"parent-model"}`,
  });
  await $.session.start(start);
  expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({ caller_field: 'keep', [RECIPE_FIELD]: 'stable' });
});

// Cowork sessions freeze the recipe per main turn and per child; the child state lives in
// the store keyed by session and agent.
test('Cowork toggles freeze the current turn and each launched child independently', async ($, on) => {
  const store: Record<string, unknown> = {};
  const env = setup(
    on,
    {
      ...routed, ENABLE_SMART_ROUTING_V2: '1', SMART_ROUTER_NAME: 'task_v3',
      UCODE_SESSION_ENV_FILE: '/session/controls.cowork.json', CLAUDE_CODE_EXTRA_BODY: body,
    },
    '2.1.290',
    {store, session: 'cowork-session'},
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
    const stream = $.turn.step({turnId: `turn-${index}`, index: 0, model: 'parent', messageCount: 1});
    await stream.next();
    expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({caller_field: 'keep',
      [RECIPE_FIELD]: index === cases.length - 1 ? 'task_v3' : 'DISABLED'});
  }
});

test('unavailable attribution storage preserves an admitted Cowork child', async ($, on) => {
  setup(
    on,
    {...routed, UCODE_SESSION_ENV_FILE: '/session/controls.cowork.json'},
    '2.1.290',
    {store: unavailableStore},
  );
  on('fs.read', () => ({value: JSON.stringify(routed)}));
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
  const {event, chunk, result} = turn(on);
  const env = setup(on, {
    UG_CLAUDE_LAUNCH_MODEL: 'system.ai.claude-opus-5-5',
    UCODE_SESSION_ENV_FILE: '/session/controls.cowork.json',
    CLAUDE_CODE_EXTRA_BODY: body,
  });
  await $.session.start(start);
  await step($.turn.step(event), chunk, result);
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
    const stream = $.turn.step({ turnId: 'parent', index: i, model: 'parent-model', messageCount: 1 });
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
  const event = { turnId: 'parent', index: 0, model: 'parent-model', messageCount: 1 } as const;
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
  const event = { turnId: 'parent', index: 1, model: 'parent-model', messageCount: 3 };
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
