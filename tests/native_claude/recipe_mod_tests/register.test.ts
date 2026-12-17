import type { On } from 'claude-code';
import { expect, test } from 'claude-code/testing';
import { DEFAULT_MODEL_FIELD, RECIPE_FIELD } from '../hooks/constants.ts';
import { withEntrypoint } from '../hooks/register.ts';
import { withProject } from '../hooks/project-tag.ts';

const start = { surface: 'terminal', isInteractive: true, cwd: '/work' } as const;
const body = '{"caller_field":"keep"}';
const routed = { ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1' };

function setup(on: On, env: Record<string, string | undefined>, version = '2.1.290') {
  on('session.version', () => ({ value: { version } }));
  on('env.get', ($, e) => ({ value: env[e.name] }));
  on('env.set', ($, e) => { env[e.name] = e.value; return { value: undefined }; });
  on('session.start', ($, e) => ({ cwd: e.cwd }));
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
    const stream = $.turn.step(event);
    expect(await stream.next()).toEqual({ done: false, value: chunk });
    expect(await stream.next()).toEqual({ done: true, value: result });
    expect(JSON.parse(env.CLAUDE_CODE_EXTRA_BODY!)).toEqual({
      caller_field: 'keep', [RECIPE_FIELD]: value ? 'task_v3' : 'DISABLED',
    });
  }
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
    const stream = $.turn.step({turnId: `turn-${index}`, index: 0, model: 'parent', messageCount: 1});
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

const TAGS = 'Databricks-Ai-Gateway-Request-Tags';
const tagsOf = (headers: string | undefined) => {
  const line = (headers ?? '').split('\n').find((l) => l.startsWith(`${TAGS}:`));
  return line === undefined ? undefined : JSON.parse(line.slice(line.indexOf(':') + 1));
};

function projectSetup(on: On, env: Record<string, string | undefined>) {
  setup(on, env);
  const panes: string[] = [];
  on('command.register', () => ({ value: undefined }));
  on('ui.open', ($, e) => { panes.push(e.id); return { value: { isPlaced: true } }; });
  on('ui.close', () => ({ value: undefined }));
  on('ui.toast', () => ({ value: undefined }));
  on('command.run', () => ({ text: 'native' }));
  return panes;
}

test('withProject sets only the project tag and keeps other lines', () => {
  const headers = `User-Agent: ucode/1 claude/2\n${TAGS}: {"team":"infra","project":"old"}\nx-other: 1`;
  const tagged = withProject(headers, 'new')!;
  expect(tagsOf(tagged)).toEqual({ team: 'infra', project: 'new' });
  expect(tagged.split('\n')[0]).toBe('User-Agent: ucode/1 claude/2');
  expect(tagged.split('\n')[2]).toBe('x-other: 1');
  expect(tagsOf(withProject('User-Agent: x', 'p'))).toEqual({ project: 'p' });
  expect(withProject(headers.replace('"old"', '"new"'), 'new')).toBe(undefined);
  expect(withProject(`${TAGS}: not json`, 'p')).toBe(undefined);
  expect(tagsOf(withProject(`${TAGS}: {"team":"infra","project":"old"}`, null))).toEqual({ team: 'infra' });
  expect(withProject(`User-Agent: x\n${TAGS}: {"project":"old"}`, null)).toBe('User-Agent: x');
});

test('a non-ug session leaves /project to Claude', async ($, on) => {
  projectSetup(on, { ANTHROPIC_CUSTOM_HEADERS: 'User-Agent: x' });
  await $.session.start(start);
  const reply = await $.command.run({ command: 'project', args: 'alpha' });
  expect(reply.text).toBe('native');
});

test('/project NAME retags the next request and validates published names', async ($, on) => {
  const env: Record<string, string | undefined> = {
    UG_AVAILABLE_PROJECTS: '["alpha","beta"]', UG_PROJECT: 'alpha',
    ANTHROPIC_CUSTOM_HEADERS: `User-Agent: x\n${TAGS}: {"team":"infra","project":"alpha"}`,
  };
  projectSetup(on, env);
  const { event, chunk, result } = turn(on);
  await $.session.start(start);
  const rejected = await $.command.run({ command: 'project', args: 'gamma' });
  expect(rejected.text).toContain('beta');
  expect(tagsOf(env.ANTHROPIC_CUSTOM_HEADERS)).toEqual({ team: 'infra', project: 'alpha' });
  await $.command.run({ command: 'project', args: 'beta' });
  // A settings reload restores the launch value; the next request carries the selection again.
  env.ANTHROPIC_CUSTOM_HEADERS = `User-Agent: x\n${TAGS}: {"team":"infra","project":"alpha"}`;
  await stepTurn($.turn.step(event), chunk, result);
  expect(tagsOf(env.ANTHROPIC_CUSTOM_HEADERS)).toEqual({ team: 'infra', project: 'beta' });
  expect(env.UG_PROJECT).toBe('beta');
  await $.command.run({ command: 'project', args: 'none' });
  await stepTurn($.turn.step(event), chunk, result);
  expect(tagsOf(env.ANTHROPIC_CUSTOM_HEADERS)).toEqual({ team: 'infra' });
});

test('/project accepts free text when no projects are published', async ($, on) => {
  const env: Record<string, string | undefined> = { UG_AVAILABLE_PROJECTS: '[]', ANTHROPIC_CUSTOM_HEADERS: 'User-Agent: x' };
  const panes = projectSetup(on, env);
  await $.session.start(start);
  const usage = await $.command.run({ command: 'project', args: '' });
  expect(usage.text).toContain('/project <name>');
  expect(panes).toEqual([]);
  await $.command.run({ command: 'project', args: 'my free project' });
  expect(tagsOf(env.ANTHROPIC_CUSTOM_HEADERS)).toEqual({ project: 'my free project' });
});

test('/project opens the picker when projects are published', async ($, on) => {
  const panes = projectSetup(on, { UG_AVAILABLE_PROJECTS: '["alpha"]', ANTHROPIC_CUSTOM_HEADERS: 'User-Agent: x' });
  await $.session.start(start);
  await $.command.run({ command: 'project', args: '' });
  expect(panes).toEqual(['ug-project']);
});
