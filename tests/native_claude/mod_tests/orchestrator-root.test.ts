import type { On } from 'claude-code';
import { expect, mock, test } from 'claude-code/testing';
import { register } from '../hooks/register.ts';

function recordingEngine(on: On, model: string) {
  const runs: { argv: readonly string[]; stdin: unknown }[] = [];
  const logs: string[] = [];
  let onPythonRead: (() => void) | undefined;
  let onRecord: (() => void) | undefined;
  let complete!: () => void;
  const recorded = new Promise<void>(resolve => { complete = resolve; });
  const env: Record<string, string | undefined> = {
    UCODE_SMART_ROUTER_PYTHON: '/ug/python', UCODE_SESSION_ENV_FILE: '/session/env.json',
    ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1',
  };
  on('session.id', () => ({ value: 'session-1' }));
  on('session.model', () => ({ value: model }));
  on('session.usage', () => ({ value: { context: { window: 200000, tokens: 0 } } }));
  on('env.get', (_$, e) => {
    if (e.name === 'UCODE_SMART_ROUTER_PYTHON') onPythonRead?.();
    return { value: env[e.name] };
  });
  on('env.set', (_$, e) => { env[e.name] = e.value; return { value: undefined }; });
  on('fs.read', () => ({ value: '{}' }));
  on('fs.exists', () => ({ value: false }));
  on('settings.read', () => ({ value: {} }));
  on('store.get', () => ({ value: undefined }));
  on('store.keys', () => ({ value: [] }));
  on('store.set', () => ({ value: undefined }));
  on('process.run', (_$, e) => {
    if (e.argv.includes('--record-root-model')) {
      runs.push({ argv: e.argv, stdin: e.init?.stdin });
      complete();
      onRecord?.();
    }
    return { value: { exitCode: 0, stdout: '', stderr: '' } };
  });
  on('ui.log', (_$, e) => { logs.push(e.text); return { value: undefined }; });
  on('ui.invalidate', () => ({ value: undefined }));
  on('ui.toast', () => ({ value: undefined }));
  on('ui.close', () => ({ value: undefined }));
  return {
    runs, logs, recorded, env,
    observePython: (callback?: () => void) => { onPythonRead = callback; },
    observeRecord: (callback?: () => void) => { onRecord = callback; },
  };
}

async function confirmModel($: any, model: string) {
  try {
    await $.session.append({
      door: 'command', origin: { kind: 'engine' }, uuid: 'model-confirmation',
      message: { type: 'system', content: [{ type: 'text', text: `<local-command-stdout>Set model to \`${model}\`</local-command-stdout>` }] },
    });
  } catch (error) {
    if (!String(error).includes('no implementation for session.append')) throw error;
  }
}

const ROOT_OPTIONS = { orchestratorInstructions: 'Delegate under the orchestrator.', unset: [] } as const;

test('a model switch records the root for this session through UG', {options: ROOT_OPTIONS}, async ($, on) => {
  const state = recordingEngine(on, 'switched-model');
  await confirmModel($, 'switched-model');
  await state.recorded;
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(state.logs).toEqual([]);
  expect(state.runs).toEqual([{
    argv: ['/ug/python', '-P', '-m', 'ucode.smart_routing.orchestrator', '--agent', 'claude', '--record-root-model', 'switched-model'],
    stdin: JSON.stringify({ session_id: 'session-1' }),
  }]);
});

test('a model confirmation publishes its new model while native still reports the old one', async () => {
  const appendHooks: any[] = [];
  const capture = ((event: string, filter: any, handler: any) => {
    if (event === 'session.append' && filter?.door === 'command') appendHooks.push(handler);
  }) as On;
  register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.' });
  const published: string[] = [];
  const reads: string[] = [];
  const engine = {
    session: { id: async () => 'committed-model', model: async () => { reads.push('before'); return 'before'; } },
    env: { get: async (name: string) => name === 'UCODE_SMART_ROUTER_PYTHON' ? '/ug/python' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    clock: { after: () => ({ cancel() {} }) },
    process: { run: async (argv: string[]) => { published.push(argv.at(-1)!); return { exitCode: 0 }; } },
    ui: { log() {} },
  };
  const event = { message: { content: [{ type: 'text', text: '<local-command-stdout>Set model to `model-after`</local-command-stdout>' }] } };
  for (const hook of appendHooks) await hook(engine, event, async () => ({}));
  await new Promise(resolve => setTimeout(resolve, 0));
  expect({ published, reads }).toEqual({ published: ['model-after'], reads: [] });
});

for (const spelling of ['`opus`', 'opus']) {
  test(`a ${spelling} confirmation records the alias before the native model updates`, async () => {
    const appendHooks: any[] = [];
    const capture = ((event: string, filter: any, handler: any) => {
      if (event === 'session.append' && filter?.door === 'command') appendHooks.push(handler);
    }) as On;
    register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.' });
    const published: string[] = [];
    const engine = {
      session: { id: async () => 'alias-session', model: async () => 'old-model' },
      env: { get: async (name: string) => name === 'UCODE_SMART_ROUTER_PYTHON' ? '/ug/python' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
      clock: { after: () => ({ cancel() {} }) },
      process: { run: async (argv: string[]) => { published.push(argv.at(-1)!); return { exitCode: 0 }; } },
      ui: { log() {} },
    };
    const event = { message: { content: [{ type: 'text', text: `<local-command-stdout>Set model to ${spelling}</local-command-stdout>` }] } };
    for (const hook of appendHooks) await hook(engine, event, async () => ({}));
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(published).toEqual(['opus']);
  });
}

for (const label of ['``Sonnet 5 (Comfort)``', '`Haiku`', 'Haiku']) {
  test(`a confirmation display label ${label} records the session model`, async () => {
  const appendHooks: any[] = [];
  const capture = ((event: string, filter: any, handler: any) => {
    if (event === 'session.append' && filter?.door === 'command') appendHooks.push(handler);
  }) as On;
  register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.' });
  const published: string[] = [];
  const engine = {
    session: { id: async () => 'display-model', model: async () => 'session-model' },
    env: { get: async (name: string) => name === 'UCODE_SMART_ROUTER_PYTHON' ? '/ug/python' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    clock: { after: () => ({ cancel() {} }) },
    process: { run: async (argv: string[]) => { published.push(argv.at(-1)!); return { exitCode: 0 }; } },
    ui: { log() {} },
  };
  const event = { message: { content: [{ type: 'text', text: `<local-command-stdout>Set model to ${label}</local-command-stdout>` }] } };
  for (const hook of appendHooks) await hook(engine, event, async () => ({}));
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(published).toEqual(['session-model']);
  });
}

test('a display confirmation records the model after append settles', async () => {
  const appendHooks: any[] = [];
  const capture = ((event: string, filter: any, handler: any) => {
    if (event === 'session.append' && filter?.door === 'command') appendHooks.push(handler);
  }) as On;
  register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.' });
  let selected = 'old-model';
  const published: string[] = [];
  const engine = {
    session: { id: async () => 'display-updated', model: async () => selected },
    env: { get: async (name: string) => name === 'UCODE_SMART_ROUTER_PYTHON' ? '/ug/python' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    clock: { after: () => ({ cancel() {} }) },
    process: { run: async (argv: string[]) => { published.push(argv.at(-1)!); return { exitCode: 0 }; } },
    ui: { log() {} },
  };
  const event = { message: { content: [{ type: 'text', text: '<local-command-stdout>Set model to `Opus 4.5 (default)`</local-command-stdout>' }] } };
  for (const hook of appendHooks) await hook(engine, event, async () => { selected = 'new-model'; return {}; });
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(published).toEqual(['new-model']);
});

test('a stalled display confirmation starts recording after five seconds', async () => {
  const appendHooks: any[] = [];
  const capture = ((event: string, filter: any, handler: any) => {
    if (event === 'session.append' && filter?.door === 'command') appendHooks.push(handler);
  }) as On;
  register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.' });
  const deadlines: { ms: number; fire: () => void }[] = [];
  let releaseAppend!: () => void;
  let finishRecord!: () => void;
  const appendPending = new Promise<void>(resolve => { releaseAppend = resolve; });
  const recorded = new Promise<void>(resolve => { finishRecord = resolve; });
  const published: string[] = [];
  const engine = {
    session: { id: async () => 'display-stalled', model: async () => 'current-model' },
    env: { get: async (name: string) => name === 'UCODE_SMART_ROUTER_PYTHON' ? '/ug/python' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    clock: { after: (ms: number, fire: () => void) => { deadlines.push({ ms, fire }); return { cancel() {} }; } },
    process: { run: async (argv: string[]) => { published.push(argv.at(-1)!); finishRecord(); return { exitCode: 0 }; } },
    ui: { log() {} },
  };
  const event = { message: { content: [{ type: 'text', text: '<local-command-stdout>Set model to `Opus 4.5 (default)`</local-command-stdout>' }] } };
  const appending = Promise.all(appendHooks.map(hook => hook(engine, event, async () => { await appendPending; return {}; })));
  try {
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(published).toEqual([]);
    expect(deadlines[0].ms).toBe(5000);
    deadlines[0].fire();
    await recorded;
    expect(published).toEqual(['current-model']);
  } finally {
    releaseAppend();
    await appending;
  }
});

test('an Auto alias records the serving main model, not the alias', {
  options: {
    ...ROOT_OPTIONS,
    ENABLE_SMART_ROUTER_AUTO_MODE: '1',
    autoPicker: JSON.stringify({
      models: [{ model: 'serving-main', label: 'Serving', autoModel: 'ug-auto-alias' }],
      mainModel: 'serving-main', storeKey: 'main-model',
    }),
  },
}, async ($, on) => {
  const state = recordingEngine(on, 'ug-auto-alias');
  await confirmModel($, 'ug-auto-alias');
  await state.recorded;
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(state.logs).toEqual([]);
  expect(state.runs).toEqual([{
    argv: ['/ug/python', '-P', '-m', 'ucode.smart_routing.orchestrator', '--agent', 'claude', '--record-root-model', 'serving-main'],
    stdin: JSON.stringify({ session_id: 'session-1' }),
  }]);
});

test('model confirmations return immediately and publications remain ordered', async () => {
  const hooks: any[] = [];
  const capture = ((event: string, filter: any, handler: any) => {
    if (event === 'session.append' && filter?.door === 'command') hooks.push(handler);
  }) as On;
  register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.' });
  let model = 'A';
  let stored = '';
  let releaseFirst!: (value: string) => void;
  const firstPython = new Promise<string>(resolve => { releaseFirst = resolve; });
  const pending: { model: string; resolve: () => void }[] = [];
  const logs: string[] = [];
  const engine = {
    session: { model: async () => model, id: async () => 's1' },
    env: { get: async (name: string) => name === 'UCODE_SMART_ROUTER_PYTHON' ? (model === 'A' ? firstPython : '/ug/python') : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    clock: { after: () => ({ cancel() {} }) },
    process: { run: (argv: string[]) => new Promise(resolve => pending.push({
      model: argv.at(-1)!, resolve: () => { stored = argv.at(-1)!; resolve({exitCode: 0}); },
    })) },
    ui: { log: (message: string) => logs.push(message) },
  };
  const event = (selected: string) => ({ message: { content: [{ type: 'text', text: `<local-command-stdout>Set model to \`${selected}\`</local-command-stdout>` }] } });
  let callbacksCompleted = 0;
  const first = Promise.all(hooks.map(hook => hook(engine, event('A'), async () => ({})))).then(() => { callbacksCompleted++; });
  await new Promise(resolve => setTimeout(resolve, 0));
  model = 'B';
  const second = Promise.all(hooks.map(hook => hook(engine, event('B'), async () => ({})))).then(() => { callbacksCompleted++; });
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(callbacksCompleted).toBe(2);
  expect(pending.length).toBe(0);
  releaseFirst('/ug/python');
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(pending.length).toBe(1);
  pending[0].resolve();
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(pending.length).toBe(2);
  pending[1].resolve();
  await Promise.all([first, second]);
  expect(stored).toBe('B');
  expect(logs).toEqual([]);
});


const MAIN = 'system.ai.claude-sonnet-5';
const OTHER = 'system.ai.claude-haiku-4-5';
const DEFAULT_ALIAS = 'ug-auto-111111111111-claude-sonnet-5';
const OTHER_ALIAS = 'ug-auto-222222222222-claude-haiku-4-5';
const DESCRIPTION = 'Delivers frontier-model quality at lower cost through Smart Routing.';
const AUTO = {
  model: DEFAULT_ALIAS,
  mainModel: MAIN,
  storeKey: 'main-model-static',
  description: DESCRIPTION,
  staticModel: DEFAULT_ALIAS,
  preferSaved: true,
  models: [
    { model: MAIN, label: 'Sonnet 5', autoModel: DEFAULT_ALIAS },
    { model: OTHER, label: 'Haiku 4.5', autoModel: OTHER_ALIAS },
  ],
};
const OPTIONS = {
  ENABLE_SMART_ROUTING_V2: '0',
  ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1',
  ENABLE_SMART_ROUTER_ORCHESTRATOR: '0',
  ENABLE_SMART_ROUTER_AUTO_MODE: '1',
  autoPicker: JSON.stringify(AUTO),
  unset: [],
};
const START = { surface: 'terminal', isInteractive: true, cwd: '/work' } as const;

// The engine answers everything the Auto flow reads; the native session model is
// the static Auto row's alias, as a replacement picker's selected row resolves to.
function staticCatalogSession($: any, on: On, initial: string, saved?: string, contextTokens = 0) {
  let selected = initial;
  const store: Record<string, unknown> = saved ? { [AUTO.storeKey]: saved } : {};
  const commands: { command: string; args: string }[] = [];
  const env: Record<string, string | undefined> = {
    UCODE_AGENT_LABELS_DIR: '/plugin-data',
    ENABLE_SMART_ROUTING_V2: '0',
    ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1',
    ENABLE_SMART_ROUTER_ORCHESTRATOR: '0',
    ENABLE_SMART_ROUTER_AUTO_MODE: '1',
    UCODE_SMART_ROUTER_PYTHON: '/ug/python',
    UCODE_SESSION_ENV_FILE: '/session/env.json',
  };
  const writes: string[] = [];
  const runs: (readonly string[])[] = [];
  let completeRoot!: () => void;
  const rootRecorded = new Promise<void>(resolve => { completeRoot = resolve; });
  const opened: string[] = [];
  const closed: string[] = [];
  const toasts: string[] = [];
  const chooser: {
    beforeModel?: () => Promise<void>;
    beforeOpen?: () => Promise<void>;
    beforeClose?: () => void;
    beforeStore?: () => void;
    confirmModel?: (model: string) => Promise<void>;
    validation?: Promise<void>;
  } = {};
  on('env.get', ($, e) => ({ value: env[e.name] }));
  on('env.set', ($, e) => {
    writes.push(e.name);
    env[e.name] = e.value;
    return { value: undefined };
  });
  on('session.model', async () => { await chooser.beforeModel?.(); return {value:selected}; });
  on('session.usage', () => ({ value: { context: { window: 200000, tokens: contextTokens } } }));
  on('settings.read', () => ({
    value: { modelOverrides: { [DEFAULT_ALIAS]: MAIN, [OTHER_ALIAS]: OTHER } },
  }));
  on('store.get', ($, e) => ({ value: store[e.key] }));
  on('store.keys', () => ({ value: Object.keys(store) }));
  on('session.id', () => ({ value: 'auto-static-session' }));
  on('fs.exists', () => ({ value: false }));
  on('store.set', ($, e) => {
    chooser.beforeStore?.();
    store[e.key] = e.value;
    return { value: undefined };
  });
  on('fs.read', () => ({ value: '{}' }));
  on('process.run', async ($, e) => {
    runs.push(e.argv);
    if (e.argv.includes('--record-root-model')) completeRoot();
    if (e.argv[1] === 'validate') {
      await chooser.validation;
      return {value:{exitCode:0, stderr:'', stdout:JSON.stringify({routing_disabled:false})}};
    }
    return { value: { exitCode: 0, stderr: '', stdout: '' } };
  });
  on('command.register', () => ({ value: undefined }));
  on('command.run', async ($, e) => {
    commands.push({ command: e.command, args: e.args });
    // Native /model <id> selects that model and appends its confirmation.
    if (e.command === 'model' && e.args) {
      selected = e.args;
      await chooser.confirmModel?.(selected);
    }
    return { value: { ref: 1, text: '' } };
  });
  on('ui.open', async ($, e) => {
    if (e.id === 'auto-models') await chooser.beforeOpen?.();
    opened.push(e.id);
    return { value: { isPlaced: true } };
  });
  on('ui.close', ($, e) => {
    closed.push(e.id);
    chooser.beforeClose?.();
    return { value: undefined };
  });
  on('ui.render', {component:'Pane'}, ($, e) => $.ui.resolve(e).Box({children:[]}));
  on('ui.toast', ($, e) => { toasts.push(e.text); return {value:undefined}; });
  on('ui.invalidate', () => ({ value: undefined }));
  const clock = mock.clock(on);
  on('session.start', () => ({ cwd: '/work' }));
  on('session.end', () => ({sessionId:'session'}));
  return {
    env, writes, runs, opened, closed, toasts, store, commands, clock, chooser, rootRecorded,
    async picker() {
      return $.ui.mount({
        plugin:'ug-smart-router', component:'Pane', requestId:'auto-models', surface:'terminal',
        props:{title:'Auto mode: Choose your main model', isFocused:true, bodyColumns:80, placement:'inline', scroll:{offset:0,bodyRows:8}, view:{}},
      });
    },
    async choose(model: string) {
      const picker = await this.picker();
      const select = await picker.find({type:'Select'});
      await picker.select({key:select.props.key, value:model});
      await picker.unmount();
    },
    selected: () => selected,
    setSelected: (model: string) => { selected = model; },
  };
}

test('a static chooser save records the newly saved main model as the root', {
  options: { ...OPTIONS, orchestratorInstructions: 'Delegate under the orchestrator.' },
}, async ($, on) => {
  const session = staticCatalogSession($, on, DEFAULT_ALIAS);
  await $.session.start(START);
  await $.command.run({ command: 'model', args: 'auto' });
  await session.choose(OTHER);
  await session.rootRecorded;
  expect(session.runs.find((argv: readonly string[]) => argv.includes('--record-root-model')))
    .toEqual(['/ug/python', '-P', '-m', 'ucode.smart_routing.orchestrator', '--agent', 'claude', '--record-root-model', OTHER]);
});


test('model changes start the recorder only while routing is enabled', async () => {
  const hooks: any[] = [];
  const capture = ((event: string, filter: any, handler: any) => {
    if (event === 'session.append' && filter?.door === 'command') hooks.push(handler);
  }) as On;
  register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.' });
  let enabled = '0';
  const runs: (readonly string[])[] = [];
  const logs: string[] = [];
  const engine = {
    session: { id: async () => 'off-session', model: async () => 'model' },
    env: { get: async (name: string) => name === 'UCODE_SMART_ROUTER_PYTHON' ? '/ug/python' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? enabled : undefined },
    clock: { after: () => ({ cancel() {} }) },
    process: { run: async (argv: readonly string[]) => { runs.push(argv); return { exitCode: 0 }; } },
    ui: { log: (message: string) => logs.push(message) },
  };
  const event = {message:{content:[{type:'text', text:'<local-command-stdout>Set model to `model`</local-command-stdout>'}]}};
  await Promise.all(hooks.map(hook => hook(engine, event, async () => ({}))));
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(runs).toEqual([]);
  enabled = '1';
  await Promise.all(hooks.map(hook => hook(engine, event, async () => ({}))));
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(runs.length).toBe(1);
  expect(logs).toEqual([]);
});

test('malformed model confirmations do not interrupt session append', async () => {
  const hooks: any[] = [];
  const capture = ((event: string, filter: any, handler: any) => {
    if (event === 'session.append' && filter?.door === 'command') hooks.push(handler);
  }) as On;
  register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.', unset: [] });
  const engine = {
    session: { id: async () => 's1', model: async () => 'B' },
    env: { get: async () => undefined, set: async () => {} }, fs: { read: async () => '{}' },
    process: { run: async () => ({ exitCode: 0, stdout: '', stderr: '' }) },
    ui: { invalidate() {}, log() {} },
  };
  let forwarded = 0;
  for (const hook of hooks) {
    await hook(engine, { message: { content: [{ type: 'text', text: 123 }] } }, async () => { forwarded += 1; return {}; });
  }
  expect(forwarded).toBe(hooks.length);
});

test('enabling routing records the model selected while routing was off', async () => {
  const hooks: any[] = [];
  const options = { orchestratorInstructions: 'Delegate under the orchestrator.', unset: [], ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1', ENABLE_SMART_ROUTER_ORCHESTRATOR: '1' };
  const capture = ((event: string, filter: any, handler: any) => {
    if (event === 'command.run' && filter?.command === 'smart-router') hooks.push(handler);
  }) as On;
  register(capture, options);
  const env: Record<string, string | undefined> = { UCODE_SMART_ROUTER_PYTHON: '/ug/python', UCODE_SESSION_ENV_FILE: '/session/env.json', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' };
  const records: string[] = [];
  let finish!: () => void;
  const recorded = new Promise<void>((resolve) => { finish = resolve; });
  const engine = {
    session: { id: async () => 's1', model: async () => 'B' },
    env: { get: async (name: string) => env[name], set: async (name: string, value: string | undefined) => { env[name] = value; } },
    fs: { read: async () => '{}' }, clock: { after: () => ({ cancel() {} }) },
    process: { run: async (argv: string[]) => { if (argv.includes('--record-root-model')) { records.push(argv.at(-1)!); finish(); } return { exitCode: 0, stdout: '', stderr: '' }; } },
    ui: { invalidate() {}, log() {}, toast() {} },
  };
  await hooks.at(-1)(engine, { args: 'on' });
  await recorded;
  expect(records).toEqual(['B']);
});

test('a model confirmation settles before the next prompt is forwarded', async () => {
  const appends: any[] = [];
  let promptHook: any;
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'session.append' && args[0]?.door === 'command') appends.push(args.at(-1));
    if (event === 'prompt.submit') promptHook = args.at(-1);
  }) as On;
  register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.', unset: [], ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1', routeCommand: ['/bin/ug'] });
  let start!: () => void;
  let release!: () => void;
  const started = new Promise<void>((resolve) => { start = resolve; });
  const pending = new Promise<void>((resolve) => { release = resolve; });
  const env: Record<string, string | undefined> = { UCODE_SMART_ROUTER_PYTHON: '/ug/python', UCODE_SESSION_ENV_FILE: '/session/env.json', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1' };
  const engine = {
    session: { id: async () => 's1', model: async () => 'B' },
    env: { get: async (name: string) => env[name], set: async () => {} }, fs: { read: async () => '{}' },
    clock: { after: () => ({ cancel() {} }) },
    process: { run: async (argv: string[]) => { if (argv.includes('--record-root-model')) { start(); await pending; } return { exitCode: 0, stdout: '', stderr: '' }; } },
    ui: { invalidate() {}, log() {} },
  };
  const event = { message: { content: [{ type: 'text', text: '<local-command-stdout>Set model to `B`</local-command-stdout>' }] } };
  for (const hook of appends) await hook(engine, event, async () => ({}));
  await started;
  let forwarded = false;
  const prompt = promptHook(engine, { text: 'next request' }, async () => { forwarded = true; return {}; });
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(forwarded).toBe(false);
  release();
  await prompt;
  expect(forwarded).toBe(true);
});

for (const stalled of ['session', 'model', 'environment', 'process'] as const) {
  test(`a stalled ${stalled} operation cannot hold the next prompt beyond the recorder deadline`, async () => {
    const appends: any[] = [];
    let promptHook: any;
    let toggleHook: any;
    const capture = ((event: string, ...args: any[]) => {
      if (event === 'session.append' && args[0]?.door === 'command') appends.push(args.at(-1));
      if (event === 'prompt.submit') promptHook = args.at(-1);
      if (event === 'command.run' && args[0]?.command === 'smart-router') toggleHook = args.at(-1);
    }) as On;
    register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.', unset: [], ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1' });
    const unresolved = new Promise<never>(() => {});
    let markEntered!: () => void;
    const entered = new Promise<void>((resolve) => { markEntered = resolve; });
    const deadlines: { ms: number; fire: () => void }[] = [];
    const engine = {
      session: { id: async () => {
        if (stalled === 'session') { markEntered(); return unresolved; }
        return `stalled-${stalled}`;
      }, model: async () => {
        if (stalled === 'model') { markEntered(); return unresolved; }
        return 'model-b';
      } },
      env: { get: async (name: string) => {
        if (stalled === 'environment' && name === 'ENABLE_SMART_ROUTING_V2') { markEntered(); return unresolved; }
        return name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : '/ug/python';
      }, set: async () => {} },
      fs: { read: async () => '{}' },
      clock: { after: (ms: number, fire: () => void) => { deadlines.push({ ms, fire }); return { cancel() {} }; } },
      process: { run: async () => { if (stalled === 'process') { markEntered(); return unresolved; } return { exitCode: 0 }; } },
      ui: { invalidate() {}, log() {} },
    };
    const event = { message: { content: [{ type: 'text', text: '<local-command-stdout>Set model to `model-b`</local-command-stdout>' }] } };
    if (stalled === 'model') await toggleHook(engine, { args: 'on' });
    else for (const hook of appends) await hook(engine, event, async () => ({}));
    await entered;
    let forwarded = false;
    const prompt = promptHook(engine, { text: 'next request' }, async () => { forwarded = true; return {}; });
    expect(deadlines.map((deadline) => deadline.ms)).toEqual([5000, 5000]);
    expect(forwarded).toBe(false);
    deadlines.at(-1)!.fire();
    await prompt;
    expect(forwarded).toBe(true);
  });
}

test('a later model switch recovers after a stalled publication expires', async () => {
  const appends: any[] = [];
  let promptHook: any;
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'session.append' && args[0]?.door === 'command') appends.push(args.at(-1));
    if (event === 'prompt.submit') promptHook = args.at(-1);
  }) as On;
  register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.', unset: [] });
  let releaseFirst!: (model: string) => void;
  let enteredFirst!: () => void;
  let publishedSecond!: () => void;
  const first = new Promise<string>((resolve) => { releaseFirst = resolve; });
  const firstEntered = new Promise<void>((resolve) => { enteredFirst = resolve; });
  const secondPublished = new Promise<void>((resolve) => { publishedSecond = resolve; });
  const deadlines: { ms: number; fire: () => void }[] = [];
  const records: string[] = [];
  let pythonReads = 0;
  const engine = {
    session: { id: async () => 'recovery-session', model: async () => 'model-c' },
    env: { get: async (name: string) => {
      if (name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY') return '1';
      if (name === 'UCODE_SMART_ROUTER_PYTHON') {
        pythonReads += 1;
        if (pythonReads === 1) { enteredFirst(); return first; }
        return '/ug/python';
      }
      return undefined;
    } },
    clock: { after: (ms: number, fire: () => void) => { deadlines.push({ ms, fire }); return { cancel() {} }; } },
    process: { run: async (argv: string[]) => { records.push(argv.at(-1)!); if (argv.at(-1) === 'model-c') publishedSecond(); return { exitCode: 0 }; } },
    ui: { invalidate() {}, log() {} },
  };
  const event = (selected: string) => ({ message: { content: [{ type: 'text', text: `<local-command-stdout>Set model to \`${selected}\`</local-command-stdout>` }] } });
  for (const hook of appends) await hook(engine, event('model-b'), async () => ({}));
  await firstEntered;
  expect(deadlines.map((deadline) => deadline.ms)).toEqual([5000]);
  deadlines[0].fire();
  for (const hook of appends) await hook(engine, event('model-c'), async () => ({}));
  await secondPublished;
  await new Promise((resolve) => setTimeout(resolve, 0));
  releaseFirst('/ug/python');
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(records).toEqual(['model-c']);
  const timersBeforePrompt = deadlines.length;
  let forwarded = false;
  await promptHook(engine, { text: 'next request' }, async () => { forwarded = true; return {}; });
  expect(forwarded).toBe(true);
  expect(deadlines.length).toBe(timersBeforePrompt);
});

test('a later recorder waits for an in-flight recorder to exit', async () => {
  const appends: any[] = [];
  let promptHook: any;
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'session.append' && args[0]?.door === 'command') appends.push(args.at(-1));
    if (event === 'prompt.submit') promptHook = args.at(-1);
  }) as On;
  register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.', unset: [] });
  let releaseFirst!: () => void;
  let firstStarted!: () => void;
  let secondFinished!: () => void;
  const firstWait = new Promise<void>((resolve) => { releaseFirst = resolve; });
  const started = new Promise<void>((resolve) => { firstStarted = resolve; });
  const finished = new Promise<void>((resolve) => { secondFinished = resolve; });
  const deadlines: { ms: number; fire: () => void }[] = [];
  const starts: string[] = [];
  let model = 'A';
  let stored = '';
  const engine = {
    session: { id: async () => 'process-order', model: async () => model },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1'
      : name === 'UCODE_SMART_ROUTER_PYTHON' ? '/ug/python' : undefined },
    clock: { after: (ms: number, fire: () => void) => {
      let active = true;
      deadlines.push({ ms, fire: () => { if (active) fire(); } });
      return { cancel: () => { active = false; } };
    } },
    process: { run: async (argv: string[]) => {
      const selected = argv.at(-1)!;
      starts.push(selected);
      if (selected === 'A') { firstStarted(); await firstWait; }
      stored = selected;
      if (selected === 'B') secondFinished();
      return { exitCode: 0 };
    } },
    ui: { invalidate() {}, log() {} },
  };
  const event = (selected: string) => ({ message: { content: [{ type: 'text', text: `<local-command-stdout>Set model to \`${selected}\`</local-command-stdout>` }] } });
  for (const hook of appends) await hook(engine, event(model), async () => ({}));
  await started;
  const prompt = promptHook(engine, { text: 'next request' }, async () => ({}));
  deadlines[0].fire();
  deadlines.at(-1)!.fire();
  await prompt;
  model = 'B';
  for (const hook of appends) await hook(engine, event(model), async () => ({}));
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(starts).toEqual(['A']);
  releaseFirst();
  await finished;
  expect(starts).toEqual(['A', 'B']);
  expect(stored).toBe('B');
});

test('a prompt cannot overtake an in-flight model confirmation', async () => {
  const appends: any[] = [];
  let promptHook: any;
  const capture = ((event: string, ...args: any[]) => {
    if (event === 'session.append' && args[0]?.door === 'command') appends.push(args.at(-1));
    if (event === 'prompt.submit') promptHook = args.at(-1);
  }) as On;
  register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.', unset: [], ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1', routeCommand: ['/bin/ug'] });
  let releaseAppend!: () => void;
  let releaseRecord!: () => void;
  const appendPending = new Promise<void>((resolve) => { releaseAppend = resolve; });
  const recordPending = new Promise<void>((resolve) => { releaseRecord = resolve; });
  const env: Record<string, string | undefined> = { UCODE_SMART_ROUTER_PYTHON: '/ug/python', UCODE_SESSION_ENV_FILE: '/session/env.json', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1' };
  const engine = {
    session: { id: async () => 's1', model: async () => 'B' }, env: { get: async (name: string) => env[name] },
    fs: { read: async () => '{}' }, clock: { after: () => ({ cancel() {} }) },
    process: { run: async (argv: string[]) => { if (argv.includes('--record-root-model')) await recordPending; return { exitCode: 0, stdout: '', stderr: '' }; } },
    ui: { invalidate() {}, log() {} },
  };
  const event = { message: { content: [{ type: 'text', text: '<local-command-stdout>Set model to `B`</local-command-stdout>' }] } };
  const appending = Promise.all(appends.map((hook) => hook(engine, event, async () => { await appendPending; return {}; })));
  let forwarded = false;
  const prompt = promptHook(engine, { text: 'next request' }, async () => { forwarded = true; return {}; });
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(forwarded).toBe(false);
  releaseRecord();
  releaseAppend();
  await Promise.all([appending, prompt]);
  expect(forwarded).toBe(true);
});

test('a missing recorder interpreter adds no root record', {options: ROOT_OPTIONS}, async ($, on) => {
  const state = recordingEngine(on, 'switched-model');
  await confirmModel($, 'switched-model');
  await state.recorded;
  state.env.UCODE_SMART_ROUTER_PYTHON = undefined;
  const missingRead = new Promise<void>(resolve => { state.observePython(resolve); });
  await confirmModel($, 'switched-model');
  await missingRead;
  state.observePython();
  state.env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  const laterRecord = new Promise<void>(resolve => { state.observeRecord(resolve); });
  await confirmModel($, 'switched-model');
  await laterRecord;
  expect(state.runs).toEqual([
    { argv: ['/ug/python', '-P', '-m', 'ucode.smart_routing.orchestrator', '--agent', 'claude', '--record-root-model', 'switched-model'], stdin: JSON.stringify({ session_id: 'session-1' }) },
    { argv: ['/ug/python', '-P', '-m', 'ucode.smart_routing.orchestrator', '--agent', 'claude', '--record-root-model', 'switched-model'], stdin: JSON.stringify({ session_id: 'session-1' }) },
  ]);
});

test('a rejected transcript sink cannot lose the root record', async () => {
  const hooks: any[] = [];
  const capture = ((event: string, filter: any, handler: any) => {
    if (event === 'session.append' && filter?.door === 'command') hooks.push(handler);
  }) as On;
  register(capture, ROOT_OPTIONS);
  const runs: { argv: readonly string[]; stdin: unknown }[] = [];
  let complete!: () => void;
  const recorded = new Promise<void>(resolve => { complete = resolve; });
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'switched-model' },
    env: { get: async (name: string) => name === 'UCODE_SMART_ROUTER_PYTHON' ? '/ug/python' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    process: { run: async (argv: readonly string[], init: { stdin: unknown }) => {
      runs.push({ argv, stdin: init.stdin });
      complete();
      return { exitCode: 0 };
    } },
    ui: { log: () => {} },
    clock: { after: () => ({ cancel() {} }) },
  };
  const event = { message: { content: [{ type: 'text', text: '<local-command-stdout>Set model to `switched-model`</local-command-stdout>' }] } };
  let error: unknown;
  try {
    await Promise.all(hooks.map(hook => hook(engine, event, async () => { throw new Error('transcript sink rejected'); })));
  } catch (caught) { error = caught; }
  expect(String(error)).toContain('transcript sink rejected');
  await recorded;
  expect(runs).toEqual([{
    argv: ['/ug/python', '-P', '-m', 'ucode.smart_routing.orchestrator', '--agent', 'claude', '--record-root-model', 'switched-model'],
    stdin: JSON.stringify({ session_id: 'session-1' }),
  }]);
});
