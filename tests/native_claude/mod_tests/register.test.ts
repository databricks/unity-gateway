import type { AgentInfo, EngineInterface, On } from 'claude-code';
import { expect, mock, test } from 'claude-code/testing';
import { conversationId, mockStore } from './mock-store.ts';
import { mergeExtraBody } from '../hooks/extra-body.ts';
import { FEEDBACK_OUTDATED_ISAAC_CAUSE, parseSmartRouterCommand, type RoutingOffObservation } from '../hooks/isaac-feedback.ts';
import { resolveAutoModel, sameAutoTarget } from '../hooks/auto-model.ts';
import { offReplies, observationContract } from './observation-contract.ts';
import {
  envBool, ROUTING_CONTROL_KEYS, SAVED_OFF_KEY_PREFIX, SAVED_OFF_READ_WARNING,
  SAVED_OFF_RESTORE_WARNING, SAVED_OFF_SAVE_WARNING, SAVED_OFF_TTL_MS,
} from '../hooks/constants.ts';
import { sessionControlsPath } from '../hooks/routing-state.ts';
import { formatElapsed, helperSummary } from '../hooks/smart-routing-status.ts';

const CALLER_BODY = '{"caller_field":"keep"}';
const ROUTED = {
  ENABLE_SMART_ROUTING_V2: '0',
  ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1',
  ENABLE_SMART_ROUTER_ORCHESTRATOR: '1',
  unset: [],
};
const start = { surface: 'terminal', isInteractive: true, cwd: '/work' } as const;


function setup(on: On, { launched = true, failReadsInitially = false, savedOff = false, failKeys = false } = {}) {
  let sessionId = conversationId();
  const firstSessionId = sessionId;
  on('session.id', () => ({ value: sessionId }));
  on('fs.exists', () => ({ value: false }));
  const { store, calls, settled, failRead, failWrite } = mockStore(on, savedOff ? {[`${SAVED_OFF_KEY_PREFIX}${sessionId}`]: Date.now()} : {}, {read: failReadsInitially, keys: failKeys});

  // A routed launch puts its flags in the environment; session.start reads them back
  // so a reload keeps the toggle the session last applied.
  const env: Record<string, string | undefined> = {
    UCODE_AGENT_LABELS_DIR: '/plugin-data',
    CLAUDE_CODE_EXTRA_BODY: CALLER_BODY,
    ENABLE_SMART_ROUTING_V2: launched ? ROUTED.ENABLE_SMART_ROUTING_V2 : '0',
    ENABLE_SMART_ROUTING_SUBAGENT_ONLY: launched ? ROUTED.ENABLE_SMART_ROUTING_SUBAGENT_ONLY : '0',
    ENABLE_SMART_ROUTER_ORCHESTRATOR: launched ? ROUTED.ENABLE_SMART_ROUTER_ORCHESTRATOR : '0',
  };
  const writes: string[] = [];
  on('env.get', ($, e) => ({ value: env[e.name] }));
  on('env.set', ($, e) => {
    writes.push(e.name);
    env[e.name] = e.value;
    return { value: undefined };
  });
  return {
    env, writes, store, calls, settled, sessionId: firstSessionId, resume: (id: string) => { sessionId = id; },
    failReads: failRead, failWrites: failWrite,
  };
}

test('session start moves only the routing flags and forwards the event and result', { options: ROUTED }, async ($, on) => {
  const { env, writes } = setup(on);
  let calls = 0;
  on('session.start', ($, e) => {
    calls += 1;
    expect(e).toMatchObject(start);
    return { cwd: '/resolved-work' };
  });

  const result = await $.session.start(start);
  expect(calls).toBe(1);
  expect(result).toEqual({ cwd: '/resolved-work' });
  // The recipe never comes from here: ug's managed policy-tier mod alone writes the body.
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(CALLER_BODY);
  expect(writes).not.toContain('CLAUDE_CODE_EXTRA_BODY');
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
});

test('an Auto flag without a launch picker leaves model and effort commands native', {
  options: { ...ROUTED, ENABLE_SMART_ROUTER_AUTO_MODE: '1' },
}, async ($, on) => {
  const { env } = setup(on);
  env.ENABLE_SMART_ROUTER_AUTO_MODE = '1';
  const registered: string[] = [];
  const commands: { command: string; args: string }[] = [];
  on('session.start', () => ({ cwd: '/work' }));
  on('command.register', ($, e) => {
    registered.push(e.name);
    return { value: undefined };
  });
  on('command.run', ($, e) => {
    commands.push({ command: e.command, args: e.args });
    return { ref: 1, text: `native ${e.command} ${e.args}` };
  });
  on('ui.invalidate', () => ({ value: undefined }));
  await $.session.start(start);

  expect((await $.command.run({ command: 'model', args: 'sonnet' })).text).toBe('native model sonnet');
  expect((await $.command.run({ command: 'effort', args: 'high' })).text).toBe('native effort high');
  expect(commands).toEqual([{ command: 'model', args: 'sonnet' }, { command: 'effort', args: 'high' }]);
  expect(registered).not.toContain('auto');
});

test('an unavailable saved choice preserves startup normalization and warns', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on, {failReadsInitially: true});
  env.ENABLE_SMART_ROUTING_V2 = '1';
  const logs: string[] = [];
  on('ui.log', (_, e) => { logs.push(e.text); return {value: undefined}; });
  on('session.start', () => ({cwd: '/resolved-work'}));

  expect(await $.session.start(start)).toEqual({cwd: '/resolved-work'});
  expect(env.ENABLE_SMART_ROUTING_V2).toBe('0');
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
  expect(logs).toContain(SAVED_OFF_READ_WARNING);
});

test('a failed saved-OFF restore warns, still restores later, and retries on the next start', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on, {savedOff: true});
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  env.UCODE_SESSION_ENV_FILE = '/session/env.json';
  const logs: string[] = [];
  on('ui.log', (_, e) => { logs.push(e.text); return {value: undefined}; });
  let exitCode = 1;
  on('process.run', () => ({value: {exitCode, stdout: '', stderr: 'boom'}}));
  on('session.start', () => ({cwd: '/resolved-work'}));
  env.ENABLE_SMART_ROUTING_V2 = '1';

  expect(await $.session.start(start)).toEqual({cwd: '/resolved-work'});
  expect(logs).toContain(SAVED_OFF_RESTORE_WARNING);
  // The launch setting is still normalized, exactly as without a saved OFF.
  expect(env.ENABLE_SMART_ROUTING_V2).toBe('0');
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');

  // A same-id start (a compact) retries the restore instead of giving up.
  exitCode = 0;
  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
});

test('a failed restore of another conversation does not hide a later resume of the last one', { options: ROUTED }, async ($, on) => {
  const { env, store, resume, sessionId: idB } = setup(on, {savedOff: true});
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  env.UCODE_SESSION_ENV_FILE = '/session/env.json';
  let exitCode = 0;
  on('process.run', () => ({value: {exitCode, stdout: '', stderr: ''}}));
  on('session.start', () => ({cwd: '/work'}));

  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');

  // In-TUI /resume of A, whose saved OFF fails to apply, keeps the launch setting.
  Object.assign(env, ROUTED);
  const idA = conversationId();
  store[`${SAVED_OFF_KEY_PREFIX}${idA}`] = true;
  exitCode = 1;
  resume(idA);
  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');

  // Resuming B is a real resume, not a /compact of B, so its saved OFF applies again.
  exitCode = 0;
  resume(idB);
  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
});

test('resuming A, then B, then A again restores A\'s saved OFF', { options: ROUTED }, async ($, on) => {
  const { env, sessionId: idA, resume } = setup(on, {savedOff: true});
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  env.UCODE_SESSION_ENV_FILE = '/session/env.json';
  const runs: string[][] = [];
  on('process.run', (_, e) => { runs.push([...e.argv]); return {value: {exitCode: 0, stdout: '', stderr: ''}}; });
  on('session.start', () => ({cwd: '/work'}));

  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');

  // B has no saved OFF, so it keeps the process's current routing, as on main.
  const afterA = runs.length;
  resume(conversationId());
  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(runs.length).toBe(afterA);

  // Routing was turned back on (for example by a skill); an in-process /resume of A restores its saved OFF.
  Object.assign(env, ROUTED);
  resume(idA);
  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(runs.length).toBeGreaterThan(afterA);
  expect(runs.at(-1)).toContain('--disable-smart-routing');
});

test('a failed read of another conversation does not hide a return to the last one', { options: ROUTED }, async ($, on) => {
  const { env, failReads, resume, sessionId: idA } = setup(on, {savedOff: true});
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  env.UCODE_SESSION_ENV_FILE = '/session/env.json';
  on('process.run', () => ({value: {exitCode: 0, stdout: '', stderr: ''}}));
  on('session.start', () => ({cwd: '/work'}));

  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');

  // Routing was turned back on in-process; B's saved choice cannot be read.
  Object.assign(env, ROUTED);
  failReads(true);
  resume(conversationId());
  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe(ROUTED.ENABLE_SMART_ROUTING_SUBAGENT_ONLY);

  // Returning to A is a real resume, not a /compact of A, so its saved OFF applies again.
  failReads(false);
  resume(idA);
  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
});

for (const action of ['off', 'on']) {
  test(`a denied store write still applies ${action} and warns that the choice was not saved`, { options: ROUTED }, async ($, on) => {
    const { env, failWrites } = setup(on);
    env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
    env.UCODE_SESSION_ENV_FILE = '/session/env.json';
    const logs: string[] = [];
    on('ui.log', (_, e) => { logs.push(e.text); return {value: undefined}; });
    on('process.run', () => ({value: {exitCode: 0, stdout: '', stderr: ''}}));
    on('session.start', () => ({cwd: '/work'}));
    await $.session.start(start);
    if (action === 'on') await $.command.run({ command: 'smart-router', args: 'off' });
    failWrites(true);
    logs.length = 0;

    const reply = await $.command.run({ command: 'smart-router', args: action });
    expect(reply.text).toBe(action === 'off' ? 'Smart Router is off' : 'Smart Router is on');
    expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe(action === 'off' ? '0' : '1');
    expect(logs).toContain(SAVED_OFF_SAVE_WARNING);
  });
}

test('an Auto launch ignores a saved OFF', {
  options: { ...ROUTED, ENABLE_SMART_ROUTER_AUTO_MODE: '1', autoPicker: JSON.stringify({
    model: 'ug-auto-sonnet', mainModel: 'claude-sonnet-4-6', description: 'Auto', storeKey: 'main-model',
    models: [{ model: 'claude-sonnet-4-6', label: 'Sonnet', autoModel: 'ug-auto-sonnet' }],
  }) },
}, async ($, on) => {
  const { env } = setup(on, {savedOff: true});
  env.ENABLE_SMART_ROUTER_AUTO_MODE = '1';
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  env.UCODE_SESSION_ENV_FILE = '/session/env.json';
  const runs: string[][] = [];
  on('process.run', (_, e) => { runs.push([...e.argv]); return {value: {exitCode: 0, stdout: '', stderr: ''}}; });
  on('session.start', () => ({cwd: '/work'}));
  on('command.register', () => ({value: undefined}));
  on('command.run', () => ({value: {}}));
  on('session.model', () => ({value: 'ug-auto-sonnet'}));

  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
  expect(runs.filter(argv => argv.includes('--disable-smart-routing'))).toEqual([]);
});

const savedOffKey = (id: string) => `${SAVED_OFF_KEY_PREFIX}${id}`;
const EXPIRED = () => Date.now() - SAVED_OFF_TTL_MS - 1;
const DAY_MS = 24 * 60 * 60 * 1000;
const FAR_FUTURE = () => Date.now() + 2 * DAY_MS;

function savedOffLaunch(on: On, settings: Parameters<typeof setup>[1] = {}) {
  const launch = setup(on, settings);
  launch.env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  launch.env.UCODE_SESSION_ENV_FILE = '/session/env.json';
  const runs: string[][] = [];
  const logs: string[] = [];
  // Runs while a disable command is in flight, like a native ON in another window.
  const during: { disable?: () => void } = {};
  on('process.run', (_, e) => {
    runs.push([...e.argv]);
    if (e.argv.includes('--disable-smart-routing')) during.disable?.();
    return {value: {exitCode: 0, stdout: '', stderr: ''}};
  });
  on('ui.log', (_, e) => { logs.push(e.text); return {value: undefined}; });
  on('session.start', () => ({cwd: '/work'}));
  return { ...launch, runs, logs, during, pruned: launch.settled, disables: () => runs.filter(argv => argv.includes('--disable-smart-routing')).length };
}

test('pruning drops expired, future and garbage saved OFF entries and leaves legacy ones', { options: ROUTED }, async ($, on) => {
  const { pruned, store } = savedOffLaunch(on);
  const fresh = Date.now();
  const [expired, kept, legacy] = [conversationId(), conversationId(), conversationId()].map(savedOffKey);
  const [future, garbage] = [conversationId(), conversationId()].map(savedOffKey);
  Object.assign(store, {
    [expired]: EXPIRED(), [kept]: fresh, [legacy]: true, [future]: FAR_FUTURE(), [garbage]: 'yes', 'saved-model': 1,
  });

  await $.session.start(start);
  await pruned();

  expect([expired, future, garbage].filter(key => key in store)).toEqual([]);
  expect(store[kept]).toBe(fresh);
  expect(store[legacy]).toBe(true);
  // Only saved OFF entries are pruned, whatever else the plugin keeps.
  expect(store['saved-model']).toBe(1);
});

test('an expired saved OFF is dropped instead of restored', { options: ROUTED }, async ($, on) => {
  const { pruned, env, store, sessionId, disables } = savedOffLaunch(on);
  store[savedOffKey(sessionId)] = EXPIRED();

  await $.session.start(start);
  await pruned();

  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe(ROUTED.ENABLE_SMART_ROUTING_SUBAGENT_ONLY);
  expect(disables()).toBe(0);
  expect(savedOffKey(sessionId) in store).toBe(false);
});

for (const [name, value] of [['future timestamp', FAR_FUTURE], ['garbage value', () => 'yes']] as const) {
  test(`a saved OFF with a ${name} is dropped instead of restored`, { options: ROUTED }, async ($, on) => {
    const { pruned, env, store, sessionId, disables } = savedOffLaunch(on);
    store[savedOffKey(sessionId)] = value();

    await $.session.start(start);
    await pruned();

    expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe(ROUTED.ENABLE_SMART_ROUTING_SUBAGENT_ONLY);
    expect(disables()).toBe(0);
    expect(savedOffKey(sessionId) in store).toBe(false);
  });
}

test('a saved OFF from before timestamps is restored and then stamped', { options: ROUTED }, async ($, on) => {
  const { env, store, sessionId } = savedOffLaunch(on);
  const before = Date.now();
  store[savedOffKey(sessionId)] = true;

  await $.session.start(start);

  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(store[savedOffKey(sessionId)]).toBeGreaterThanOrEqual(before);
});

test('a saved OFF a little ahead of the clock is skew, so it is restored and kept', { options: ROUTED }, async ($, on) => {
  const { pruned, env, store, sessionId } = savedOffLaunch(on);
  const ahead = Date.now() + 60_000;
  store[savedOffKey(sessionId)] = ahead;

  await $.session.start(start);
  await pruned();

  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(savedOffKey(sessionId) in store).toBe(true);
});

test('pruning keeps an entry that is active when it is read, even if it was expired at the key listing', { options: ROUTED }, async ($, on) => {
  const { store, calls, pruned } = savedOffLaunch(on);
  const key = savedOffKey(conversationId());
  const fresh = Date.now();
  // Listed while expired; another window then writes a fresh stamp before the prune reads it.
  Object.defineProperty(store, key, {
    configurable: true, enumerable: true, get: () => calls.keys > 0 ? fresh : EXPIRED() - 60_000,
  });

  await $.session.start(start);
  await pruned();

  expect(store[key]).toBe(fresh);
});

test('two starts in one instance prune the store once', { options: ROUTED }, async ($, on) => {
  const { calls, pruned } = savedOffLaunch(on);

  await $.session.start(start);
  await pruned();
  await $.session.start(start);

  expect(calls.keys).toBe(1);
});

test('restoring a saved OFF refreshes its timestamp', { options: ROUTED }, async ($, on) => {
  const { env, store, sessionId } = savedOffLaunch(on);
  const saved = Date.now() - SAVED_OFF_TTL_MS / 2;
  store[savedOffKey(sessionId)] = saved;

  await $.session.start(start);

  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(store[savedOffKey(sessionId)]).toBeGreaterThan(saved);
});

test('a restore does not bring back a saved OFF removed while its controls were written', { options: ROUTED }, async ($, on) => {
  const { env, store, sessionId, during, pruned } = savedOffLaunch(on, { savedOff: true });
  during.disable = () => { delete store[savedOffKey(sessionId)]; };

  await $.session.start(start);
  await pruned();

  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(savedOffKey(sessionId) in store).toBe(false);
});

test('a restore refreshes a stamp that expired while its controls were written, so the prune keeps it', { options: ROUTED }, async ($, on) => {
  const { env, store, sessionId, during, pruned } = savedOffLaunch(on);
  store[savedOffKey(sessionId)] = Date.now() - SAVED_OFF_TTL_MS + 60_000;
  const expired = Date.now() - SAVED_OFF_TTL_MS - 60_000;
  during.disable = () => { store[savedOffKey(sessionId)] = expired; };

  await $.session.start(start);
  await pruned();

  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(store[savedOffKey(sessionId)]).toBeGreaterThan(expired);
});

for (const failure of ['keys', 'get'] as const) {
  test(`a prune whose ${failure} call fails is silent and the saved OFF is still restored`, { options: ROUTED }, async ($, on) => {
    const { pruned, env, logs, store } = savedOffLaunch(on, { savedOff: true, failKeys: failure === 'keys' });
    if (failure === 'get') {
      Object.defineProperty(store, savedOffKey(conversationId()), {
        configurable: true, enumerable: true, get: () => { throw new Error('read denied'); },
      });
    }

    await $.session.start(start);
    await pruned();

    expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
    expect(logs).toEqual([]);
  });
}

test('an explicit enable launch ignores the saved OFF of every conversation it starts', { options: { ...ROUTED, explicitEnable: '1' } }, async ($, on) => {
  const { pruned, env, disables, resume, store, sessionId } = savedOffLaunch(on, { savedOff: true });
  const saved = store[savedOffKey(sessionId)];

  await $.session.start(start);
  expect(store[savedOffKey(sessionId)]).toBe(saved);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe(ROUTED.ENABLE_SMART_ROUTING_SUBAGENT_ONLY);

  const other = conversationId();
  const otherSaved = Date.now();
  store[savedOffKey(other)] = otherSaved;
  resume(other);
  await $.session.start(start);
  await pruned();
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe(ROUTED.ENABLE_SMART_ROUTING_SUBAGENT_ONLY);
  expect(disables()).toBe(0);
  // The saved OFF stays as it was, for a later plain resume.
  expect(store[savedOffKey(other)]).toBe(otherSaved);
});

test('a compact start does not re-apply a saved OFF after routing was turned back on', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on, {savedOff: true});
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  env.UCODE_SESSION_ENV_FILE = '/session/env.json';
  const runs: string[][] = [];
  on('process.run', (_, e) => { runs.push([...e.argv]); return {value: {exitCode: 0, stdout: '', stderr: ''}}; });
  on('session.start', () => ({cwd: '/work'}));

  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(runs).toHaveLength(1);

  // A skill or CLI toggle turns routing back on; the store cannot see it.
  env.ENABLE_SMART_ROUTING_V2 = ROUTED.ENABLE_SMART_ROUTING_V2;
  env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY = ROUTED.ENABLE_SMART_ROUTING_SUBAGENT_ONLY;
  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe(ROUTED.ENABLE_SMART_ROUTING_SUBAGENT_ONLY);
  expect(runs).toHaveLength(1);
});

test('a toggle moves the flags and never the protected body', { options: { ...ROUTED, ENABLE_SMART_ROUTING_EFFORT: '1' } }, async ($, on) => {
  const { env, writes } = setup(on);
  // A routed launch supplies the session controls the toggle must also reach.
  env.ENABLE_SMART_ROUTING_EFFORT = '1';
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  env.UCODE_SESSION_ENV_FILE = '/session/env.json';
  on('process.run', () => ({ value: { exitCode: 0, stdout: '', stderr: '' } }));
  on('session.start', ($, e) => ({ cwd: e.cwd }));
  await $.session.start(start);

  const reply = await $.command.run({ command: 'smart-router', args: 'off' });

  expect(reply.text).toBe('Smart Router is off');
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(env.ENABLE_SMART_ROUTING_EFFORT).toBe('0');
  await $.command.run({ command: 'smart-router', args: 'on' });
  expect(env.ENABLE_SMART_ROUTING_EFFORT).toBe('1');
  expect(writes).not.toContain('CLAUDE_CODE_EXTRA_BODY');
  // A body that is not even a JSON object is no concern of the session mod's.
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(CALLER_BODY);
});

test('a launch without routing keeps the command inert', { options: { ...ROUTED, ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' } }, async ($, on) => {
  const { env } = setup(on, { launched: false });
  on('session.start', () => ({ cwd: '/work' }));
  await $.session.start(start);

  const reply = await $.command.run({ command: 'smart-router', args: 'off' });

  expect(reply.text).toContain('was not enabled');
  const explain = await $.command.run({ command: 'smart-router', args: 'explain on' });
  expect(explain.text).toBe('Usage: /smart-router on|off|logs|usage');
  const invalidExplain = await $.command.run({ command: 'smart-router', args: 'explain invalid' });
  expect(invalidExplain.text).toBe('Usage: /smart-router on|off|logs|usage');
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(CALLER_BODY);
});

test('merging keeps other request metadata and rejects a non-object body', async () => {
  expect(JSON.parse(mergeExtraBody('{"caller":1,"label":"old"}', { label: 'new', nested: { enabled: true } })))
    .toEqual({ caller: 1, label: 'new', nested: { enabled: true } });
  expect(JSON.parse(mergeExtraBody(undefined, { value: 42 }))).toEqual({ value: 42 });
  for (const raw of ['null', '[]', 'true', '1', '"text"', 'broken']) {
    expect(() => mergeExtraBody(raw, {})).toThrow();
  }
});

const ABOVE_PROMPT = { plugin: 'ug-smart-router', surface: 'terminal', component: 'AbovePrompt', props: {} } as const;

const hasBand = (tree: unknown): boolean => JSON.stringify(tree).includes('unity gateway smart router');

// The engine's own process, drawing, prompt, and turn answers sit beneath the mod, and
// session controls are available so toggles succeed.
function engine(on: On, env: Record<string, string | undefined>, agents: AgentInfo[] = []) {
  const clock = mock.clock(on);
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  env.UCODE_SESSION_ENV_FILE = '/session/env.json';
  on('process.run', () => ({ value: { exitCode: 0, stdout: '', stderr: '' } }));
  on('ui.render', { component: 'AbovePrompt' }, ($, e) => $.ui.resolve(e).Text({ children: ['theirs'] }));
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('turn.complete', () => ({ text: '' }));
  on('agent.list', () => ({ value: agents }));
  // The engine draws the prompt hint row from the tail the mod passes down.
  const tails: unknown[] = [];
  on('ui.render', { component: 'PromptHint' }, ($, e) => {
    tails.push(e.props.tail);
    return $.ui.resolve(e).Text({ children: ['hint'] });
  });
  return { tails, clock };
}

// The tail the mod hands the engine for the prompt hint row under the input.
async function hintTail($: any, tails: unknown[]): Promise<unknown> {
  tails.length = 0;
  await $.ui.mount({ ...ABOVE_PROMPT, component: 'PromptHint', props: { tail: '' } });
  return tails.at(-1);
}

test('native Auto aliases preserve the configured digest, mapping and context', () => {
  const model = 'system.ai.claude-opus-4-6[1m]';
  const alias = 'ug-auto-111111111111-claude-opus-4-6[1m]';
  const bare = 'ug-auto-222222222222-claude-opus-4-6';
  const auto = {model: alias, mainModel: model, storeKey: 'main', description: 'Auto', models: [
    {model, label: '1M', autoModel: alias}, {model: model.slice(0, -4), label: 'bare', autoModel: bare},
  ]};
  const overrides = {[alias]: model, [bare]: model.slice(0, -4)};
  for (const selected of [alias, alias.slice(0, -4)]) {
    expect(resolveAutoModel(auto, selected)).toBe(alias);
    expect(sameAutoTarget(auto, model, selected, overrides)).toBe(true);
    expect(sameAutoTarget(auto, selected, alias, overrides)).toBe(true);
    expect(sameAutoTarget(auto, bare, selected, overrides)).toBe(false);
    expect(sameAutoTarget(auto, model.slice(0, -4), selected, overrides)).toBe(false);
    expect(sameAutoTarget(auto, model, selected, {[alias]: model.slice(0, -4)})).toBe(false);
  }
  for (const manual of [model, model.slice(0, -4), bare + '[1m]', alias.replace('111111111111', '333333333333').slice(0, -4)]) {
    expect(resolveAutoModel(auto, manual)).toBe(manual);
    expect(sameAutoTarget(auto, model, manual, overrides)).toBe(false);
  }
});

test('the band hides after a turn and returns after a toggle while the hint row tracks the state', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const { tails } = engine(on, env);
  const hint = () => hintTail($, tails);
  const band = await $.ui.mount(ABOVE_PROMPT);
  expect(hasBand(await band.drawn())).toBe(true);
  expect(await hint()).toBe('smart router ON');

  // The band stays through the prompt it first appears with.
  await $.prompt.submit({ text: 'first' });
  expect(hasBand(await band.drawn())).toBe(true);
  await $.turn.complete({ answer: 'done' });
  const hidden = await band.drawn();
  expect(hasBand(hidden)).toBe(false);
  expect(JSON.stringify(hidden)).toContain('theirs');
  // The hint row keeps the state once the band hides.
  expect(await hint()).toBe('smart router ON');

  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBe('Smart Router is off');
  expect(hasBand(await band.drawn())).toBe(true);
  // The hint row flips with the toggle, not after the next turn.
  expect(await hint()).toBe('smart router OFF');
  await $.prompt.submit({ text: 'second' });
  await $.turn.complete({ answer: 'done' });
  expect(hasBand(await band.drawn())).toBe(false);
  expect(await hint()).toBe('smart router OFF');
});

test('the hint row reads ON or OFF from each toggle through the second turn', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const { tails } = engine(on, env);
  const hint = () => hintTail($, tails);
  expect(await hint()).toBe('smart router ON');

  for (const [action, state] of [['off', 'OFF'], ['on', 'ON'], ['off', 'OFF'], ['on', 'ON']] as const) {
    await $.command.run({ command: 'smart-router', args: action });
    const expected = `smart router ${state}`;
    expect(await hint()).toBe(expected);
    for (const text of ['first', 'second']) {
      await $.prompt.submit({ text: `${text} after ${action}` });
      expect(await hint()).toBe(expected);
      await $.turn.complete({ answer: 'done' });
      expect(await hint()).toBe(expected);
    }
  }
});

const SESSION_OFF = JSON.stringify({ ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' });

test('under an agent-view launch the hint row follows each session\'s own controls', { options: ROUTED }, async ($, on) => {
  const { env, resume, sessionId } = setup(on);
  const { tails } = engine(on, env);
  env.UCODE_SESSION_CONTROLS_DIR = '/session/sessions';
  const files: Record<string, string> = {
    '/session/env.json': '{}',
    [`/session/sessions/${sessionId}.json`]: SESSION_OFF,
    '/session/sessions/sibling.json': '{}',
  };
  on('fs.read', ($, e) => (e.path in files ? { value: files[e.path] } : { deny: 'ENOENT' }));
  const hint = () => hintTail($, tails);

  // This session turned routing off; a sibling under the same launch did not.
  expect(await hint()).toBe('smart router OFF');
  resume('sibling');
  expect(await hint()).toBe('smart router ON');
  // A session with no file of its own follows the launch's defaults.
  files['/session/env.json'] = SESSION_OFF;
  resume('fresh-session');
  expect(await hint()).toBe('smart router OFF');
  // An id that is not a plain token never leaves the directory; the launch's file answers.
  files['/session/env.json'] = '{}';
  resume('../../env');
  expect(await hint()).toBe('smart router ON');
});

test('a launch without a controls directory keeps one switch for every session', { options: ROUTED }, async ($, on) => {
  const { env, resume, sessionId } = setup(on);
  const { tails } = engine(on, env);
  const files: Record<string, string> = {
    '/session/env.json': SESSION_OFF,
    [`/session/sessions/${sessionId}.json`]: '{}',
  };
  const reads: string[] = [];
  on('fs.read', ($, e) => { reads.push(e.path); return e.path in files ? { value: files[e.path] } : { deny: 'ENOENT' }; });

  expect(await hintTail($, tails)).toBe('smart router OFF');
  resume('sibling');
  expect(await hintTail($, tails)).toBe('smart router OFF');
  expect(reads.every(path => path === '/session/env.json')).toBe(true);
});

test('the toggle names its session to the controls command, so the command writes that session\'s file', { options: ROUTED }, async ($, on) => {
  const { env, sessionId } = setup(on);
  mock.clock(on);
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  env.UCODE_SESSION_ENV_FILE = '/session/env.json';
  const children: { argv: readonly string[]; env: Record<string, string> | undefined }[] = [];
  on('process.run', ($, e) => { children.push({ argv: e.argv, env: e.init?.env }); return { value: { exitCode: 0, stdout: '', stderr: '' } }; });

  await $.command.run({ command: 'smart-router', args: 'off' });
  await $.command.run({ command: 'smart-router', args: 'on' });

  const controls = children.filter(child => child.argv.some(arg => arg.endsWith('smart-routing')));
  expect(controls.length).toBeGreaterThan(0);
  expect(controls.every(child => child.env?.CLAUDE_CODE_SESSION_ID === sessionId)).toBe(true);
});

test('a session id builds a controls path only from a plain token under an absolute directory', () => {
  expect(sessionControlsPath('/launch/sessions', 'a1b2-C3_d4')).toBe('/launch/sessions/a1b2-C3_d4.json');
  expect(sessionControlsPath('C:\\launch\\sessions\\', 'abc')).toBe('C:\\launch\\sessions/abc.json');
  for (const id of ['../escape', 'a/b', 'a\\b', '..', '.hidden', '', 'x'.repeat(101), undefined, 7]) {
    expect(sessionControlsPath('/launch/sessions', id)).toBeUndefined();
  }
  for (const directory of ['', 'relative/sessions', '0', undefined, null]) {
    expect(sessionControlsPath(directory, 'abc')).toBeUndefined();
  }
});

test('the hint row keeps a tail another hook already set', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const { tails } = engine(on, env);
  await $.ui.mount({ ...ABOVE_PROMPT, component: 'PromptHint', props: { tail: 'theirs' } });
  expect(tails.at(-1)).toBe('theirs · smart router ON');
});

test('the hint row counts running subagents across parent turns and routing toggles', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const agents: AgentInfo[] = ['pending', 'waiting', 'idle', 'completed', 'failed', 'killed'].map((status) => ({
    id: status, description: status, type: 'general-purpose', status,
  }));
  const { tails, clock } = engine(on, env, agents);
  const row = await $.ui.mount({ ...ABOVE_PROMPT, component: 'PromptHint', props: { tail: 'theirs' } });
  const hint = async () => {
    await clock.advance(1000);
    await row.drawn();
    return tails.at(-1);
  };
  expect(await hint()).toBe('theirs · smart router ON');
  const renders = tails.length;
  await hint();
  expect(tails.length).toBe(renders);

  agents.push({ id: 'a', description: 'First', type: 'Explore', status: 'running' });
  expect(await hint()).toMatch(/^theirs · smart router ON · 1 subagent running: First \d+s$/);
  agents.push({ id: 'b', description: 'Second', type: 'general-purpose', status: 'running' });
  expect(await hint()).toMatch(/^theirs · smart router ON · 2 subagents running: First \d+s, Second \d+s$/);

  await $.prompt.submit({ text: 'Wait for the background agents.' });
  await $.turn.complete({ answer: 'Waiting.' });
  expect(await hint()).toMatch(/^theirs · smart router ON · 2 subagents running: First \d+s, Second \d+s$/);
  await $.command.run({ command: 'smart-router', args: 'off' });
  expect(await hint()).toMatch(/^theirs · smart router OFF · 2 subagents running: First \d+s, Second \d+s$/);

  agents[agents.length - 1].status = 'completed';
  expect(await hint()).toMatch(/^theirs · smart router OFF · 1 subagent running: First \d+s$/);
  agents[agents.length - 2].status = 'killed';
  expect(await hint()).toBe('theirs · smart router OFF');
  await row.unmount();
});

test('the hint row lists each running helper with its elapsed time', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const agents: AgentInfo[] = [
    { id: 'a', description: 'Alpha', type: 'Explore', status: 'running' },
    { id: 'b', description: 'Beta', type: 'Explore', status: 'running' },
    { id: 'c', description: 'Gamma', type: 'Explore', status: 'running' },
  ];
  const { tails, clock } = engine(on, env, agents);
  const row = await $.ui.mount({ ...ABOVE_PROMPT, component: 'PromptHint', props: { tail: '' } });
  const hint = async () => {
    await clock.advance(1000);
    await row.drawn();
    return String(tails.at(-1));
  };
  expect(await hint()).toMatch(/3 subagents running: Alpha 0s, Beta 0s, Gamma 0s$/);
  await clock.advance(64_000);
  expect(await hint()).toMatch(/3 subagents running: Alpha 1m, Beta 1m, Gamma 1m$/);
  agents[0].status = 'completed';
  expect(await hint()).toMatch(/2 subagents running: Beta 1m, Gamma 1m$/);
  // A finished parent turn must not restart the helpers' timers.
  await $.prompt.submit({ text: 'Still waiting on the helpers.' });
  await $.turn.complete({ answer: 'Waiting.' });
  expect(await hint()).toMatch(/2 subagents running: Beta 1m, Gamma 1m$/);
  agents[1].status = 'completed';
  agents[2].status = 'completed';
  expect(await hint()).toBe('smart router ON');
  await row.unmount();
});

for (const fails of [false, true]) {
  test(`the hint row shows a helper's in-flight tool and clears it on ${fails ? 'error' : 'completion'}`, { options: ROUTED }, async ($, on) => {
    const { env } = setup(on);
    const agents: AgentInfo[] = [{ id: 'a', description: 'Alpha', type: 'Explore', status: 'running' }];
    const { tails, clock } = engine(on, env, agents);
    let finish!: () => void;
    let entered!: () => void;
    const started = new Promise<void>(resolve => { entered = resolve; });
    on('tool.call', async () => {
      entered();
      await new Promise<void>(resolve => { finish = resolve; });
      if (fails) throw new Error('tool failed');
      return { result: 'done' };
    });
    const row = await $.ui.mount({ ...ABOVE_PROMPT, component: 'PromptHint', props: { tail: '' } });
    const initialRenders = tails.length;
    const tool = $.tool.call({ tool: 'Bash', command: 'do not display this private command', tool_use_id: 'work', agentId: 'a' });
    // Attach the rejection handler before letting the controlled tool fail.
    const outcome = tool.then(() => 'completed', () => 'failed');
    await started;
    await row.drawn();
    expect(tails.length).toBe(initialRenders);
    await clock.advance(12_000);
    await row.drawn();
    const active = String(tails.at(-1));
    expect(active).toContain('Alpha');
    expect(active).toContain('Bash');
    expect(active).toContain('10s');
    expect(active).not.toContain('private command');
    const activeRenders = tails.length;
    finish();
    expect(await outcome).toBe(fails ? 'failed' : 'completed');
    await row.drawn();
    expect(tails.length).toBe(activeRenders);
    await clock.advance(1000);
    await row.drawn();
    expect(String(tails.at(-1))).toContain('Alpha');
    expect(String(tails.at(-1))).not.toContain('Bash');
    await row.unmount();
  });
}

test('a stopped helper does not retain an unsettled tool when its id returns', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const agents: AgentInfo[] = [{ id: 'a', description: 'Alpha', type: 'Explore', status: 'running' }];
  const { tails, clock } = engine(on, env, agents);
  let finish!: () => void;
  let entered!: () => void;
  const started = new Promise<void>(resolve => { entered = resolve; });
  on('tool.call', async () => {
    entered();
    await new Promise<void>(resolve => { finish = resolve; });
    return { result: 'done' };
  });
  const tool = $.tool.call({ tool: 'Bash', command: 'work', tool_use_id: 'work', agentId: 'a' });
  await started;
  await clock.advance(1000);
  expect(String(await hintTail($, tails))).toContain('Bash');
  agents[0].status = 'killed';
  await hintTail($, tails);
  agents[0].status = 'running';
  expect(String(await hintTail($, tails))).not.toContain('Bash');
  finish();
  await tool;
});

test('a helper stopped before any hint render does not retain an unsettled tool when its id returns', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const agents: AgentInfo[] = [{ id: 'a', description: 'Alpha', type: 'Explore', status: 'running' }];
  const { tails } = engine(on, env, agents);
  let finish!: () => void;
  let entered!: () => void;
  const started = new Promise<void>(resolve => { entered = resolve; });
  on('tool.call', async () => {
    entered();
    await new Promise<void>(resolve => { finish = resolve; });
    return { result: 'done' };
  });
  const tool = $.tool.call({ tool: 'Bash', command: 'work', tool_use_id: 'work', agentId: 'a' });
  await started;
  agents[0].status = 'killed';
  await hintTail($, tails);
  agents[0].status = 'running';
  expect(String(await hintTail($, tails))).not.toContain('Bash');
  finish();
  await tool;
});

test('finishing one parallel tool leaves the other helper activity visible', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const agents: AgentInfo[] = [{ id: 'a', description: 'Alpha', type: 'Explore', status: 'running' }];
  const { tails, clock } = engine(on, env, agents);
  const finishes = new Map<string, () => void>();
  on('tool.call', async ($, e) => {
    await new Promise<void>(resolve => { finishes.set(e.tool_use_id!, resolve); });
    return { result: 'done' };
  });
  const first = $.tool.call({ tool: 'Bash', command: 'first', tool_use_id: 'first', agentId: 'a' });
  const second = $.tool.call({ tool: 'Bash', command: 'second', tool_use_id: 'second', agentId: 'a' });
  const root = $.tool.call({ tool: 'Read', file_path: '/private', tool_use_id: 'root' });
  await clock.advance(1000);
  expect(String(await hintTail($, tails))).toContain('Bash');
  expect(String(tails.at(-1))).not.toContain('Read');
  finishes.get('first')!();
  await first;
  expect(String(await hintTail($, tails))).toContain('Bash');
  finishes.get('second')!();
  finishes.get('root')!();
  await Promise.all([second, root]);
  expect(String(await hintTail($, tails))).not.toContain('Bash');
});

test('the hint row folds helpers past the width budget into +N more', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const long = 'N'.repeat(20);
  const agents: AgentInfo[] = Array.from({ length: 8 }, (_, index): AgentInfo => ({
    id: `wide-${index}`, description: `${long}${index}`, type: 'Explore', status: 'running',
  }));
  const { tails, clock } = engine(on, env, agents);
  const row = await $.ui.mount({ ...ABOVE_PROMPT, component: 'PromptHint', props: { tail: '' } });
  await clock.advance(1000);
  await row.drawn();
  const tail = String(tails.at(-1));
  expect(tail).toContain('8 subagents running');
  expect(tail).toContain(`${long}0`);
  const listed = tail.slice(tail.indexOf('running: ') + 'running: '.length);
  const folded = listed.match(/, \+(\d+) more$/);
  expect(folded).not.toBeNull();
  const shownNames = listed.slice(0, listed.length - folded![0].length).split(', ');
  expect(shownNames.length + Number(folded![1])).toBe(8);
  await row.unmount();
});

test('formatElapsed rounds down so the row stays still', () => {
  expect(formatElapsed(0)).toBe('0s');
  expect(formatElapsed(7)).toBe('5s');
  expect(formatElapsed(59)).toBe('55s');
  expect(formatElapsed(60)).toBe('1m');
  expect(formatElapsed(3599)).toBe('59m');
  expect(formatElapsed(3600)).toBe('1h00m');
  expect(formatElapsed(-3)).toBe('0s');
});

test('helperSummary truncates names and folds entries past the budget', () => {
  expect(helperSummary([{ name: 'N'.repeat(30) }])).toBe('N'.repeat(24));
  expect(helperSummary([{ name: 'Otter', model: 'glm-5', seconds: 12 }])).toBe('Otter glm-5 10s');
  expect(helperSummary([{ name: 'Alone' }])).toBe('Alone');
  const entry = { name: 'N'.repeat(24), seconds: 0 };
  expect(helperSummary([entry, entry, entry, entry]))
    .toBe([`${entry.name} 0s`, `${entry.name} 0s`, `${entry.name} 0s`].join(', ') + ', +1 more');
  // A first entry that alone passes the budget still shows rather than folding everything.
  const huge = { name: 'N'.repeat(24), model: 'M'.repeat(80), seconds: 0 };
  expect(helperSummary([huge, entry])).toBe(`${huge.name} ${huge.model} 0s, +1 more`);
});

test('the band is gone by the second turn after either toggle', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const { tails } = engine(on, env);
  const band = await $.ui.mount(ABOVE_PROMPT);
  const turn = async (text: string) => {
    await $.prompt.submit({ text });
    await $.turn.complete({ answer: 'done' });
  };
  await turn('launch turn');
  expect(hasBand(await band.drawn())).toBe(false);

  for (const [action, pill] of [['off', ' OFF '], ['on', ' ON ']] as const) {
    expect((await $.command.run({ command: 'smart-router', args: action })).text).toBe(`Smart Router is ${action}`);
    const shown = await band.drawn();
    expect(hasBand(shown)).toBe(true);
    expect(JSON.stringify(shown)).toContain(pill);

    // First turn after the toggle: the band shows while it runs, then hides.
    await $.prompt.submit({ text: `first after ${action}` });
    expect(hasBand(await band.drawn())).toBe(true);
    await $.turn.complete({ answer: 'done' });
    expect(hasBand(await band.drawn())).toBe(false);

    // Second turn: the band stays gone throughout.
    await $.prompt.submit({ text: `second after ${action}` });
    expect(hasBand(await band.drawn())).toBe(false);
    await $.turn.complete({ answer: 'done' });
    expect(hasBand(await band.drawn())).toBe(false);
  }
});

const ORCHESTRATED = { ...ROUTED, orchestratorInstructions: 'Delegate under the orchestrator.' };
const RECORDED = { ...ORCHESTRATED, installedSkillRecord: '/session/env.installed-skills.json' };
const CONTINUE = 'To continue a previously spawned agent, use SendMessage';
const ROUTING_GUIDANCE = "Smart Router selects the execution model for each task-role subagent. This tool's built-in model choices are not Smart Router's model catalog. Do not infer that a requested model is unavailable because it is absent from this tool's choices. For a requested name outside those choices, launch a general-purpose subagent without the model argument. Do not refuse a requested spawn on that basis. After launch, use the launch receipt to identify the model actually used. In ordinary progress updates and answers, identify only the model actually launched. Do not repeat or contrast the requested model, or discuss model availability or tool limitations, unless the user explicitly asks about that difference.";

// The orchestrator replaces the host's Agent advice but keeps its Usage notes section.
function agentDescriber($: any, on: On) {
  setup(on);
  on('tool.describe', ($, e) => ({ description: e.description }));
  return async (host: string): Promise<string> =>
    (await $.tool.describe({ tool: 'Agent', description: host })).description;
}

test('the host Usage notes survive the orchestrator description', { options: ORCHESTRATED }, async ($, on) => {
  const describe = agentDescriber($, on);
  const host = 'When in doubt, don\'t spawn.\n## Usage notes\n- Runs in the background.\n- Resume with SendMessage.\n## When to fork\nPolicy.';
  expect(await describe(host))
    .toBe(`Delegate under the orchestrator.\n\n## Usage notes\n\n- Runs in the background.\n- Resume with SendMessage.\n\n${ROUTING_GUIDANCE}`);
});

test('a host description without Usage notes keeps the continuation note', { options: ORCHESTRATED }, async ($, on) => {
  const describe = agentDescriber($, on);
  // Neither a missing section nor an empty one may drop the continuation mechanics.
  for (const host of ['Policy only.', 'Policy.\n## Usage notes\n\n## When to fork\nPolicy.']) {
    const description = await describe(host);
    expect(description.startsWith('Delegate under the orchestrator.\n\n## Usage notes\n\n- ')).toBe(true);
    expect(description).toContain(CONTINUE);
    expect(description).toContain('starts a fresh agent with no memory of prior runs');
    expect(description).not.toContain('Policy');
    expect(description).not.toContain('fork');
  }
});

test('the continuation note keeps the fork exception when the host offers forks', { options: ORCHESTRATED }, async ($, on) => {
  const describe = agentDescriber($, on);
  const host = 'Policy.\n- Use SendMessage; a new call starts fresh (except subagent_type: "fork", which inherits your context).';
  const description = await describe(host);
  expect(description).toContain('starts a fresh agent with no memory of prior runs (except subagent_type: "fork"), so the prompt');
  expect(description).not.toContain('Policy');
});


test('subagent routing guidance preserves the host description and is absent when routing is off', {options: ROUTED}, async ($, on) => {
  const {env} = setup(on);
  on('tool.describe', ($, e) => ({description: e.description}));
  const host = 'Native tool instructions and permissions.';
  const describe = () => $.tool.describe({tool: 'Agent', description: host});
  const routed = (await describe()).description;
  expect(routed).toBe(`${host}\n\n${ROUTING_GUIDANCE}`);
  env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY = '0';
  expect((await describe()).description).toBe(host);
});

const NATIVE_OFF = ['/ug/python', '-P', '-m', 'ucode.smart_routing.session_env', '--disable-smart-routing'];
const WITH_ISAAC = { ...ROUTED, isaacExecutable: '/isaac/bin/isaac', isaacFeedbackDirectory: '/isaac/feedback' };
// Only the native engine's process, environment and UI boundaries are replaced.
type FeedbackSessionOptions = {
  environment?: Record<string, string>;
  offExitCode?: number;
  offStderr?: string;
  offAlreadyChanged?: boolean;
  offReply?: string;
  collector?: 'ready' | 'failed' | 'unsupported' | Promise<void>;
  onCommit?: () => void;
  savedOff?: boolean;
};

function feedbackSession(
  on: On,
  { environment = {}, offExitCode = 0, offStderr = '', offAlreadyChanged = false, offReply, collector = 'ready', onCommit, savedOff }: FeedbackSessionOptions = {},
) {
  const { env, writes, sessionId } = setup(on, { savedOff });
  Object.assign(env, {
    ISAAC_SMART_ROUTER_FEEDBACK: '1',
    UCODE_SMART_ROUTER_PYTHON: '/ug/python',
    UCODE_SESSION_ENV_FILE: '/session/env.json',
    ...environment,
  });
  const controls: Record<string, string> = {};
  on('fs.read', ($, e) => ({ value: e.path === env.UCODE_SESSION_ENV_FILE ? JSON.stringify(controls) : '{}' }));
  on('ui.invalidate', () => ({ value: undefined }));
  const runs: (readonly string[])[] = [];
  const controlTimeouts: (number | undefined)[] = [];
  const feedbackEnvironments: Record<string, string>[] = [];
  const observations: {payload: RoutingOffObservation; env: Record<string, string>}[] = [];
  const handoffs: {payload: RoutingOffObservation; routing: string | undefined}[] = [];
  const logs: string[] = [];
  const debugLogs: string[] = [];
  const panes: string[] = [];
  let offError: Error | undefined;
  on('process.run', ($, e) => {
    runs.push(e.argv);
    if (e.argv.includes('--with-evidence') || e.argv.includes('--automatic-observation')) {
      feedbackEnvironments.push(e.init?.env ?? {});
    }
    if (e.argv.includes('--automatic-observation')) {
      const payload = JSON.parse(e.init?.stdin ?? '{}');
      handoffs.push({payload, routing: env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY});
      if (payload.stage === 'commit') {
        observations.push({payload, env: e.init?.env ?? {}});
        onCommit?.();
      }
      if (typeof collector !== 'string' && payload.stage === 'prepare') {
        return collector.then(() => ({ value: { exitCode: 0, stdout: '', stderr: '' } }));
      }
      if (collector === 'failed') throw new Error('collector unavailable');
      if (collector === 'unsupported') return { value: { exitCode: 2, stdout: '', stderr: 'No such option: --automatic-observation' } };
    }
    if (e.argv.includes('--disable-smart-routing')) {
      controlTimeouts.push(e.init?.timeoutMs);
      if (offError) return Promise.reject(offError);
      if (offExitCode !== 0) {
        return { value: { exitCode: offExitCode, stdout: offReply ?? '', stderr: offStderr } };
      }
      const unchanged = offAlreadyChanged || (controls.ENABLE_SMART_ROUTING_V2 === '0'
        && controls.ENABLE_SMART_ROUTING_SUBAGENT_ONLY === '0');
      controls.ENABLE_SMART_ROUTING_V2 = '0';
      controls.ENABLE_SMART_ROUTING_SUBAGENT_ONLY = '0';
      return { value: { exitCode: 0, stdout: offReply ?? offReplies[unchanged ? 'unchanged' : 'changed'], stderr: '' } };
    }
    if (e.argv.includes('--enable-smart-routing')) {
      for (const key of Object.keys(controls)) delete controls[key];
    }
    return { value: { exitCode: 0, stdout: e.argv.includes('--inspect-target') ? '{"message_id":"m1"}' : '', stderr: '' } };
  });
  on('ui.log', ($, e) => {
    logs.push(e.text);
    if (e.to === 'debug') debugLogs.push(e.text);
    return { value: undefined };
  });
  on('ui.toast', () => ({ value: undefined }));
  on('ui.open', ($, e) => {
    panes.push(e.id);
    return { value: { isPlaced: true } };
  });
  on('ui.close', () => ({ value: undefined }));
  return { sessionId, env, writes, controls, runs, logs, debugLogs, panes, observations, handoffs, feedbackEnvironments, controlTimeouts,
    setOffExitCode: (code: number) => { offExitCode = code; },
    setOffError: (error?: Error) => { offError = error; } };
}

async function feedbackPrompt($: EngineInterface, uuid: string): Promise<void> {
  try {
    await $.session.append({
      door: 'prompt', origin: { kind: 'person' }, uuid,
      message: { type: 'user', content: [{ type: 'text', text: 'A task in this session' }] },
    });
  } catch (error) {
    // Claude 2.1.290 runs the prompt hooks but has no transcript sink in its test runner.
    if (!String(error).includes('no implementation for session.append')) throw error;
  }
}

for (const binding of ['UCODE_SESSION_ENV_FILE', 'UCODE_SMART_ROUTER_PYTHON']) {
  test(`off without ${binding} prepares no evidence and can retry after binding`, { options: WITH_ISAAC }, async ($, on) => {
    const { env, handoffs, observations, runs } = feedbackSession(on);
    const original = env[binding];
    delete env[binding];
    expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toContain('Could not update Smart Router');
    expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
    expect(handoffs).toEqual([]);
    expect(runs).toEqual([]);

    env[binding] = original;
    expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBe('Smart Router is off');
    expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
    expect(handoffs.map(item => item.payload.stage)).toEqual(['prepare', 'commit']);
    expect(observations[0].payload.feedback_id).toBe(handoffs[0].payload.feedback_id);
  });
}

test('off uses an observed prompt without inspecting the session', { options: WITH_ISAAC }, async ($, on) => {
  const { env, runs, observations, handoffs } = feedbackSession(on);
  await feedbackPrompt($, 'observed-task');
  await $.command.run({ command: 'smart-router', args: 'off' });
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(runs.some(argv => argv.includes('--inspect-target'))).toBe(false);
  expect(handoffs.map(item => item.payload.run_id)).toEqual(['observed-task', 'observed-task']);
  expect(observations).toHaveLength(1);
});

test('restoring a saved OFF on resume neither opens feedback nor records an observation', { options: WITH_ISAAC }, async ($, on) => {
  const { env, runs, panes, observations, handoffs } = feedbackSession(on, { savedOff: true });
  on('session.start', () => ({ cwd: '/work' }));
  await $.session.start(start);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(runs.some(argv => argv.includes('--disable-smart-routing'))).toBe(true);
  expect(panes).toEqual([]);
  expect(handoffs).toEqual([]);
  expect(observations).toEqual([]);
});

for (const mode of ['direct', 'omni']) {
  test(`off in ${mode} queues evidence without a form`, { options: WITH_ISAAC }, async ($, on) => {
    const { env, runs, panes, observations, handoffs, sessionId } = feedbackSession(on, { environment: { ISAAC_LAUNCH_MODE: mode } });
    expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBe('Smart Router is off');
    expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
    expect(panes).toEqual([]);
    expect(runs).toContainEqual(NATIVE_OFF);
    expect(observations).toHaveLength(1);
    expect(Object.keys(observations[0].payload).sort()).toEqual([...observationContract.fields].sort());
    expect(observations[0].payload.schema_version).toBe(observationContract.schema_version);
    expect(observations[0].payload.trigger).toBe(observationContract.trigger);
    expect(observations[0].payload.session_id).toBe(sessionId);
    expect('message' in observations[0].payload).toBe(false);
    expect(observations[0].env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
    expect(observations[0].env.UCODE_SESSION_ENV_FILE).toBe('');
    expect(handoffs.map(item => [item.payload.stage, item.routing])).toEqual([['prepare', '1'], ['commit', '0']]);
    expect(handoffs.map(item => item.payload.stage)).toEqual(observationContract.stages);
    expect(handoffs[0].payload.feedback_id).toBe(handoffs[1].payload.feedback_id);
    expect(handoffs.map(item => item.payload.run_id)).toEqual([null, null]);
    await feedbackPrompt($, 'new-task-after-off');
    expect(observations).toHaveLength(1);
    expect(observations[0].payload.run_id).toBe(null);
  });
}

test('off without a collector still changes routing', { options: ROUTED }, async ($, on) => {
  const { env, observations, panes } = feedbackSession(on);
  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBe('Smart Router is off');
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(observations).toEqual([]);
  expect(panes).toEqual([]);
});

test('--feedback-collected remains an off-only compatibility marker', { options: WITH_ISAAC }, async ($, on) => {
  const { env, writes, runs, observations } = feedbackSession(on, { environment: { ISAAC_LAUNCH_MODE: 'omni' } });
  const initial = { ...env };
  for (const args of [
    'explain on', 'explain off', 'explain latest',
    ' explain\t on ', ' explain\t latest ', ' explain\t off ',
    'on --feedback-collected', 'off --feedback-collected now', 'off --feedback', '--feedback-collected',
  ]) {
    expect(parseSmartRouterCommand(args)).toBeUndefined();
    expect((await $.command.run({ command: 'smart-router', args })).text).toBe('Usage: /smart-router on|off|logs|usage');
  }
  expect(env).toEqual(initial);
  expect(writes).toEqual([]);
  expect(runs).toEqual([]);
  expect((await $.command.run({ command: 'smart-router', args: 'off --feedback-collected' })).text).toBe('Smart Router is off');
  // The existing Omni UI already saved feedback for this action.
  expect(observations).toEqual([]);
});

test('a late off reports its own control failure after confirmation', { options: WITH_ISAAC }, async ($, on) => {
  let lateReply: Promise<string | undefined> | undefined;
  const { env, observations, panes, setOffExitCode } = feedbackSession(on, {
    environment: { ISAAC_LAUNCH_MODE: 'omni' },
    onCommit: () => {
      setOffExitCode(1);
      lateReply = $.command.run({ command: 'smart-router', args: 'off --feedback-collected' }).then(reply => reply.text);
    },
  });
  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBe('Smart Router is off');
  expect(lateReply).toBeDefined();
  expect(await lateReply).toContain('Could not update Smart Router');
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(observations).toHaveLength(1);
  expect(panes).toEqual([]);
});

for (const { mode, commands, reports } of [
  { mode: 'direct', commands: ['off --feedback-collected', 'off'], reports: 1 },
  { mode: 'omni', commands: ['off', 'off'], reports: 1 },
  { mode: 'omni', commands: ['off', 'off --feedback-collected'], reports: 0 },
  { mode: 'omni', commands: ['off --feedback-collected', 'off'], reports: 0 },
]) {
  test(`concurrent ${commands.join(' then ')} in ${mode} preserves the feedback marker`, { options: WITH_ISAAC }, async ($, on) => {
    const { env, observations, panes } = feedbackSession(on, { environment: { ISAAC_LAUNCH_MODE: mode } });
    const replies = await Promise.all(commands.map(args => $.command.run({ command: 'smart-router', args })));
    expect(replies.map(reply => reply.text)).toEqual(['Smart Router is off', 'Smart Router is off']);
    expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
    expect(panes).toEqual([]);
    expect(observations).toHaveLength(reports);
    await $.command.run({ command: 'smart-router', args: 'off' });
    expect(observations).toHaveLength(reports);

    // A marker for the completed transition must not suppress a later one.
    await $.command.run({ command: 'smart-router', args: 'on' });
    await $.command.run({ command: 'smart-router', args: 'off' });
    expect(observations).toHaveLength(reports + 1);
    expect(new Set(observations.map(item => item.payload.feedback_id)).size).toBe(reports + 1);
  });
}

test('an external off between preparation and the native write is not confirmed', { options: WITH_ISAAC }, async ($, on) => {
  const { env, observations, handoffs } = feedbackSession(on, { offAlreadyChanged: true });
  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBe('Smart Router is off');
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(handoffs.map(item => item.payload.stage)).toEqual(['prepare']);
  expect(observations).toEqual([]);
});

for (const { name, environment, args, capture } of [
  { name: 'capture enabled', environment: {}, args: 'off', capture: true },
  { name: 'feedback disabled', environment: { ISAAC_SMART_ROUTER_FEEDBACK: '0' }, args: 'off', capture: false },
  { name: 'sampling disabled', environment: { ISAAC_FEEDBACK_SAMPLING_DISABLED: ' true ' }, args: 'off', capture: false },
  { name: 'Omni feedback collected', environment: { ISAAC_LAUNCH_MODE: 'omni' }, args: 'off --feedback-collected', capture: false },
]) {
  test(`an unreadable acknowledgement with ${name} warns only for attempted capture`, { options: WITH_ISAAC }, async ($, on) => {
    const { env, observations, handoffs, panes, logs, debugLogs } = feedbackSession(on, { environment, offReply: 'not-json' });
    expect((await $.command.run({ command: 'smart-router', args })).text).toBe('Smart Router is off');
    expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
    expect(panes).toEqual([]);
    expect(observations).toEqual([]);
    expect(handoffs.map(item => item.payload.stage)).toEqual(capture ? ['prepare'] : []);
    expect(logs.filter(message => !debugLogs.includes(message))).toEqual(capture
      ? [expect.stringMatching(/automatic.*capture.*not confirmed/i)] : []);
    if (!capture) expect(debugLogs.length).toBeGreaterThan(0);
  });
}

test('a warning before the control acknowledgement does not lose capture', { options: WITH_ISAAC }, async ($, on) => {
  const { env, observations, panes } = feedbackSession(on, { offReply: `Python warning\n${offReplies.changed}\n\n` });
  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBe('Smart Router is off');
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(panes).toEqual([]);
  expect(observations).toHaveLength(1);
});

test('off freezes routing context before clearing the environment', { options: WITH_ISAAC }, async ($, on) => {
  const routingContext = Object.fromEntries(ROUTING_CONTROL_KEYS.map(
    key => [key, key === 'ROUTER_POLICIES_VERSION' ? 'router-policies-v1' : '1'],
  ));
  const { env, observations } = feedbackSession(on, { environment: routingContext });
  await $.command.run({ command: 'smart-router', args: 'off' });
  expect(env.ENABLE_SMART_ROUTING_SAVINGS).toBe('0');
  expect(env.ENABLE_SMART_ROUTING_EFFORT).toBe('0');
  expect(observations).toHaveLength(1);
  expect(observations[0].env).toMatchObject(routingContext);
});

for (const savedRouting of ['0', '1']) {
  test(`off honors saved routing=${savedRouting} when process flags are stale`, { options: WITH_ISAAC }, async ($, on) => {
    const { env, controls, observations, handoffs } = feedbackSession(on);
    // A CLI toggle updates the controls file without changing the parent Claude process.
    env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY = savedRouting === '1' ? '0' : '1';
    Object.assign(controls, {
      ENABLE_SMART_ROUTING_V2: '0',
      ENABLE_SMART_ROUTING_SUBAGENT_ONLY: savedRouting,
    });

    expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBe('Smart Router is off');
    expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
    if (savedRouting === '0') {
      expect(handoffs).toEqual([]);
      expect(observations).toEqual([]);
    } else {
      expect(handoffs.map(item => item.payload.stage)).toEqual(['prepare', 'commit']);
      expect(observations).toHaveLength(1);
      expect(observations[0].env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
      expect(observations[0].payload.feedback_id).toBe(handoffs[0].payload.feedback_id);
    }
  });
}

for (const mode of ['manual', 'automatic']) {
  for (const { name, flag, policy, valid } of [
    { name: 'binary off and no policy', flag: '0', policy: '', valid: true },
    { name: 'binary on and a policy version', flag: '1', policy: 'router-policies-v1', valid: true },
    { name: 'a nonbinary flag', flag: 'yes', policy: 'router-policies-v1', valid: false },
    { name: 'an empty binary flag', flag: '', policy: 'router-policies-v1', valid: false },
  ]) {
    // Automatic mode covers every input; manual mode needs both validation outcomes.
    if (mode === 'manual' && (flag === '0' || flag === '')) continue;
    test(`${mode} feedback validates saved controls with ${name}`, { options: WITH_ISAAC }, async ($, on) => {
      const { env, controls, panes, feedbackEnvironments } = feedbackSession(on);
      const inheritedFlag = flag === '0' ? '1' : '0';
      env.ENABLE_SMART_ROUTING_V2 = inheritedFlag;
      Object.assign(controls, {
        ENABLE_SMART_ROUTING_V2: flag,
        ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1',
        ROUTER_POLICIES_VERSION: policy,
      });

      await $.command.run(mode === 'manual'
        ? { command: 'isaac-feedback', args: '--category smart-routing A task used the wrong model.' }
        : { command: 'smart-router', args: 'off' });

      expect(panes).toEqual([]);
      expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe(mode === 'manual' ? '1' : '0');
      expect(feedbackEnvironments).toHaveLength(mode === 'manual' ? 1 : 2);
      for (const captured of feedbackEnvironments) {
        // Only valid controls can be frozen as verified evidence. Invalid files
        // must remain available to Isaac's verification instead of being masked.
        expect(captured.UCODE_SESSION_ENV_FILE).toBe(valid ? '' : '/session/env.json');
        expect(captured.ENABLE_SMART_ROUTING_V2).toBe(valid ? flag : inheritedFlag);
        expect(captured.ROUTER_POLICIES_VERSION).toBe(valid ? policy : '');
        expect(captured.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
      }
    });
  }
}

for (const outcome of ['failed', 'unsupported', 'delayed success', 'delayed failure'] as const) {
  test(`a ${outcome} collector cannot delay off`, { options: WITH_ISAAC }, async ($, on) => {
    let finishPreparation = () => {};
    const collector = outcome === 'failed' || outcome === 'unsupported' ? outcome
      : new Promise<void>((resolve, reject) => {
        finishPreparation = () => outcome === 'delayed failure' ? reject(new Error('collector timed out')) : resolve();
      });
    let onCommit = () => {};
    const committed = new Promise<void>((resolve) => { onCommit = resolve; });
    const { env, panes, observations, handoffs } = feedbackSession(on, { collector, onCommit });

    try {
      expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBe('Smart Router is off');
      expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
      expect(panes).toEqual([]);
      expect(handoffs.map(item => item.payload.stage)).toEqual(['prepare', 'commit']);
      expect(observations).toHaveLength(1);
    } finally {
      finishPreparation();
    }
    await committed;
    expect(observations).toHaveLength(1);
    expect(observations[0].payload.feedback_id).toBe(handoffs[0].payload.feedback_id);
    expect(observations[0].env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
    expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  });
}

test('native off preserves actionable control errors without raw diagnostics', { options: WITH_ISAAC }, async ($, on) => {
  const userMessage = 'Could not lock Smart Router session controls at /session/env.json. Request native command approval to retry this command.';
  const offStderr = 'Traceback (most recent call last):\nRuntimeError: internal control diagnostics';
  const { env, observations, debugLogs } = feedbackSession(on, {
    offExitCode: 1, offReply: `Python warning\n${JSON.stringify({ error: userMessage })}\n`, offStderr,
  });

  const result = await $.command.run({ command: 'smart-router', args: 'off' });
  expect(result.text).toContain(userMessage);
  expect(result.text).not.toContain(offStderr);
  expect(debugLogs.at(-1)).toContain(offStderr);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
  expect(observations).toEqual([]);
});

test('native off bounds failed writes and never reuses an observation', { options: WITH_ISAAC }, async ($, on) => {
  const offStderr = 'Traceback (most recent call last):\nRuntimeError: synthetic session-control failure';
  const routingContext = Object.fromEntries(ROUTING_CONTROL_KEYS.map(
    key => [key, key === 'ROUTER_POLICIES_VERSION' ? 'router-policies-v1' : '1'],
  ));
  const { env, observations, handoffs, controlTimeouts, debugLogs, setOffExitCode, setOffError } = feedbackSession(on, {
    environment: routingContext, offExitCode: 1, offStderr,
  });
  for (let i = 0; i < 2; i++) {
    if (i === 1) setOffError(new Error(offStderr));
    debugLogs.length = 0;
    const result = await $.command.run({ command: 'smart-router', args: 'off' });
    expect(result.text).toContain('Could not update Smart Router');
    expect(result.text).not.toContain(offStderr);
    expect(debugLogs.at(-1)).toContain(i === 0 ? offStderr : 'Could not update Smart Router');
    expect(env).toMatchObject(routingContext);
  }
  expect(controlTimeouts).toEqual([30000, 30000]);
  expect(observations).toHaveLength(0);
  expect(handoffs.map(item => item.payload.stage)).toEqual(['prepare', 'prepare']);
  setOffError();
  setOffExitCode(0);
  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBe('Smart Router is off');
  expect(observations).toHaveLength(1);
  const successfulObservation = observations[0];
  expect(successfulObservation.env).toMatchObject(routingContext);
  expect(successfulObservation.payload.feedback_id).toBe(handoffs[2].payload.feedback_id);
  await $.command.run({ command: 'smart-router', args: 'on' });
  setOffExitCode(1);
  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toContain('Could not update Smart Router');
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
  expect(observations).toEqual([successfulObservation]);
  expect(controlTimeouts).toEqual([30000, 30000, 30000, 30000]);
  expect(handoffs.map(item => item.payload.stage)).toEqual(['prepare', 'prepare', 'prepare', 'commit', 'prepare']);
  const preparations = handoffs.filter(item => item.payload.stage === 'prepare');
  expect(new Set(preparations.map(item => item.payload.feedback_id)).size).toBe(4);
});

test('environment booleans accept only normalized truthy values', () => {
  for (const value of ['1', 'true', 'yes', 'on', ' TRUE ']) expect(envBool(value)).toBe(true);
  for (const value of [undefined, '', '0', 'false', 'no', 'off', 'anything']) expect(envBool(value)).toBe(false);
});

for (const [enabled, skip, disabled] of [
  // Prompt exemption neither grants collection nor overrides the sampling kill switch.
  ['0', '1', '0'], ['1', '1', '0'], ['1', '1', ' TRUE '],
]) {
  test(`off honors collection=${enabled} prompt-skip=${skip} sampling-disabled=${disabled}`, { options: WITH_ISAAC }, async ($, on) => {
    const { env, panes, observations, handoffs } = feedbackSession(on, {
      environment: {
        ISAAC_SMART_ROUTER_FEEDBACK: enabled,
        SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING: skip,
        ISAAC_FEEDBACK_SAMPLING_DISABLED: disabled,
      },
    });
    const collect = enabled === '1' && disabled === '0';
    expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBe('Smart Router is off');
    expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
    expect(panes).toEqual([]);
    expect(observations).toHaveLength(collect ? 1 : 0);
    expect(handoffs).toHaveLength(collect ? 2 : 0);
    expect(env.ISAAC_SMART_ROUTER_FEEDBACK).toBe(enabled);
    expect(env.SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING).toBe(skip);
    expect(env.ISAAC_FEEDBACK_SAMPLING_DISABLED).toBe(disabled);
    if (collect) {
      const captureEnvironment = { ...env, ...observations[0].env };
      expect(captureEnvironment.ISAAC_SMART_ROUTER_FEEDBACK).toBe('1');
      expect(captureEnvironment.SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING).toBe(skip);
      expect(observations[0].payload.feedback_id).toBe(handoffs[0].payload.feedback_id);
      expect('message' in observations[0].payload).toBe(false);
    }
  });
}

test('an installed skill replaces the orchestrator advice with the routing guidance', { options: RECORDED }, async ($, on) => {
  const { sessionId } = setup(on);
  let installed = false;
  on('fs.read', ($, e) => ({ value: e.path === '/session/env.installed-skills.json' ? JSON.stringify({ installed, session_id: sessionId, transcript: `/projects/p/${sessionId}.jsonl` }) : '{}' }));
  on('tool.describe', ($, e) => ({ description: e.description }));
  const host = 'Native tool instructions and permissions.';
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: host })).description;
  expect(await describe()).toContain('Delegate under the orchestrator.');
  installed = true;
  expect(await describe()).toBe(`${host}\n\n${ROUTING_GUIDANCE}`);
});

test('an unreadable or foreign installed-skill record keeps the orchestrator advice', { options: RECORDED }, async ($, on) => {
  setup(on);
  let record: string | Error = '{not json';
  on('fs.read', () => {
    if (record instanceof Error) throw record;
    return { value: record };
  });
  on('tool.describe', ($, e) => ({ description: e.description }));
  const host = 'Native tool instructions and permissions.';
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: host })).description;
  // The malformed record is read before it is replaced, so the parse failure is what this checks.
  expect(await describe()).toContain('Delegate under the orchestrator.');
  record = new Error('record unreadable');
  expect(await describe()).toContain('Delegate under the orchestrator.');
  record = JSON.stringify({ installed: true, session_id: 'earlier-session', transcript: '/projects/p/earlier-session.jsonl' });
  expect(await describe()).toContain('Delegate under the orchestrator.');
});

test('a record reset to not installed restores the orchestrator advice', { options: RECORDED }, async ($, on) => {
  const { sessionId } = setup(on);
  let installed = true;
  on('fs.read', ($, e) => {
    if (!e.path.endsWith('.installed-skills.json')) return { value: '{}' };
    return { value: JSON.stringify({ installed, session_id: sessionId, transcript: `/projects/p/${sessionId}.jsonl` }) };
  });
  on('tool.describe', ($, e) => ({ description: e.description }));
  const host = 'Native tool instructions and permissions.';
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: host })).description;
  expect(await describe()).toBe(`${host}\n\n${ROUTING_GUIDANCE}`);
  installed = false;
  expect(await describe()).toContain('Delegate under the orchestrator.');
});

test('a step after the record changes refreshes the Agent description', { options: RECORDED }, async ($, on) => {
  const { sessionId } = setup(on);
  let installed = false;
  let invalidations = 0;
  on('fs.read', ($, e) => ({ value: e.path === '/session/env.installed-skills.json' ? JSON.stringify({ installed, session_id: sessionId }) : '{}' }));
  on('ui.invalidate', { event: 'tool.describe' }, () => { invalidations += 1; return { value: undefined }; });
  on('turn.step', async function* ($, e) {
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], usage: null };
  });
  const step = async (turnId: string) => { await $.turn.step({ turnId, index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next(); };
  await step('before');
  const before = invalidations;
  installed = true;
  await step('after');
  expect(invalidations).toBe(before + 1);
  await step('unchanged');
  expect(invalidations).toBe(before + 1);
});

test('a removed installed-skill record restores the orchestrator advice', { options: RECORDED }, async ($, on) => {
  const { sessionId } = setup(on);
  let present = true;
  on('fs.read', ($, e) => {
    if (!e.path.endsWith('.installed-skills.json')) return { value: '{}' };
    if (!present) throw new Error('no such record');
    return { value: JSON.stringify({ installed: true, session_id: sessionId, transcript: `/projects/p/${sessionId}.jsonl` }) };
  });
  on('tool.describe', ($, e) => ({ description: e.description }));
  const host = 'Native tool instructions and permissions.';
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: host })).description;
  expect(await describe()).toBe(`${host}\n\n${ROUTING_GUIDANCE}`);
  present = false;
  expect(await describe()).toContain('Delegate under the orchestrator.');
});

// Isaac's stderr is never shown: a known failure maps to fixed text, and anything else names no cause.
const openFailure = (cause?: string) => `Could not open the feedback form: could not identify the feedback target${cause ? ` (${cause})` : ''}. Retry /isaac-feedback in the Claude terminal.`;
const directFailure = (cause?: string) => `Could not prepare feedback: could not identify the feedback target${cause ? ` (${cause})` : ''}. Nothing was uploaded; retry /isaac-feedback.`;
for (const [index, [stderr, cause]] of ([
  ['Usage: isaac feedback [OPTIONS]\nError: No such option: --inspect-target', FEEDBACK_OUTDATED_ISAAC_CAUSE],
  ['\u001b[31mNo such option: --inspect-target\u001b[0m', FEEDBACK_OUTDATED_ISAAC_CAUSE],
  ['usage: isaac feedback [-h] --inspect-target\nisaac feedback: error: unrecognized arguments: --inspect-target', FEEDBACK_OUTDATED_ISAAC_CAUSE],
  ['invalid api key sk-ab12cd34', undefined],
  ['inspection of --inspect-target failed', undefined],
] as const).entries()) {
  const openText = openFailure(cause);
  const directText = directFailure(cause);
  test(`inspection failure ${index} keeps the form closed and never echoes stderr`, { options: WITH_ISAAC }, async ($, on) => {
    const { env } = setup(on);
    env.ISAAC_SMART_ROUTER_FEEDBACK = '1';
    const runs: string[][] = [];
    on('process.run', ($, e) => {
      runs.push(e.argv);
      return { value: { exitCode: e.argv.includes('--inspect-target') ? 1 : 0, stdout: '', stderr } };
    });
    on('ui.invalidate', () => ({ value: undefined }));
    let opened = false;
    on('ui.open', () => { opened = true; return { value: { isPlaced: true } }; });
    const result = await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
    expect(result.text).toBe(openText);
    expect(opened).toBe(false);
    expect(runs.some(argv => argv.includes('--with-evidence'))).toBe(false);

    const direct = await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing The routed answer was wrong' });
    expect(direct.text).toBe(directText);
    expect(runs.some(argv => argv.includes('--with-evidence'))).toBe(false);
  });
}

// A project package such as `types/` must not shadow the stdlib in UG's Python.
test('every session-control Python module runs with -P before -m', { options: WITH_ISAAC }, async ($, on) => {
  const { runs } = feedbackSession(on);
  await $.command.run({ command: 'smart-router', args: 'off' });
  await $.command.run({ command: 'smart-router', args: 'on' });
  const python = runs.filter(argv => argv[0] === '/ug/python');
  expect([...new Set(python.map(argv => argv[3]))].sort()).toEqual(['ucode.cli', 'ucode.smart_routing.session_env']);
  for (const argv of python) expect(argv.slice(1, 3)).toEqual(['-P', '-m']);
});
