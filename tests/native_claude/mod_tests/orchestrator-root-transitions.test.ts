import type { On } from 'claude-code';
import { expect, test } from 'claude-code/testing';
import { register } from '../hooks/register.ts';

type Run = { argv: readonly string[]; stdin: unknown };

function switchEngine(
  runs: Run[],
  { model = 'switched-model', withPython = true }: { model?: string; withPython?: boolean } = {},
) {
  const env: Record<string, string | undefined> = {
    UCODE_SMART_ROUTER_PYTHON: withPython ? '/ug/python' : undefined,
    UCODE_SESSION_ENV_FILE: undefined,
    ENABLE_SMART_ROUTING_V2: '1',
    ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0',
    ENABLE_SMART_ROUTER_ORCHESTRATOR: '1',
  };
  return {
    session: { model: async () => model, id: async () => 'session-1' },
    clock: { after: () => ({ cancel() {} }) },
    env: { get: async (name: string) => env[name] },
    process: {
      run: async (argv: readonly string[], init: { stdin: unknown }) => {
        runs.push({ argv, stdin: init.stdin });
        return { exitCode: 0 };
      },
    },
    ui: { log: () => {} },
    runs,
  };
}

function modelSetEvent(model: string) {
  return {
    door: 'command', origin: { kind: 'engine' }, uuid: 'model-confirmation',
    message: { type: 'system', content: [{ type: 'text', text: `<local-command-stdout>Set model to \`${model}\`</local-command-stdout>` }] },
  };
}

// The command-door append handlers, driven by what they do: the root recorder is the
// handler that starts a record run, so renaming the helper it calls cannot break the
// tests. Each handler is probed once on a throwaway engine with a working environment;
// the one that records is then driven on the real engine under test.
function captureSwitchHandlers(options: Record<string, unknown>): any[] {
  const hooks: any[] = [];
  const capture = ((event: string, filter: any, handler: any) => {
    if (event === 'session.append' && filter?.door === 'command') hooks.push(handler);
  }) as On;
  register(capture, options as never);
  return hooks;
}

// The recorder's position among the command-door handlers, found by what it does.
async function recorderIndexFor(hooks: any[], model: string): Promise<number> {
  const next = async () => ({ value: undefined });
  for (let index = 0; index < hooks.length; index += 1) {
    const probe = switchEngine([], { model });
    try {
      await hooks[index](probe, modelSetEvent(model), next);
      // The record run starts in a later chain link; a tick lands it deterministically.
      await new Promise(resolve => setTimeout(resolve, 0));
    } catch {
      // A non-recorder handler may need engine parts this test does not provide.
      continue;
    }
    if (probe.runs.length > 0) return index;
  }
  throw new Error('no command-append handler starts a record run');
}

async function recorderHandlerFor(options: Record<string, unknown>, model: string): Promise<any> {
  const hooks = captureSwitchHandlers(options);
  return hooks[await recorderIndexFor(hooks, model)];
}

async function recordOnModelConfirm(
  engine: any, event: any, options: Record<string, unknown>, model: string,
): Promise<void> {
  const next = async () => ({ value: undefined });
  await (await recorderHandlerFor(options, model))(engine, event, next);
  // The record run starts in a later chain link; a tick lands it deterministically.
  await new Promise(resolve => setTimeout(resolve, 0));
}

test('a model switch records the root for this session through UG', async () => {
  const runs: Run[] = [];
  const options = { orchestratorInstructions: 'Delegate under the orchestrator.' };
  await recordOnModelConfirm(switchEngine(runs), modelSetEvent('switched-model'), options, 'switched-model');
  expect(runs).toEqual([{
    argv: ['/ug/python', '-m', 'ucode.smart_routing.orchestrator', '--agent', 'claude', '--record-root-model', 'switched-model'],
    stdin: JSON.stringify({ session_id: 'session-1' }),
  }]);
});

// The off→on transition has no record site of its own, so the root the reactivated
// orchestrator reads is whatever the switches recorded — they must record while off.
test('a switch while the orchestrator is off still records the root', async () => {
  const runs: Run[] = [];
  const engine = switchEngine(runs);
  const engineBaseGet = engine.env.get;
  // The launch python stays set so only the session flag can differ.
  engine.env.get = async (name: string) =>
    name === 'ENABLE_SMART_ROUTER_ORCHESTRATOR' ? '0' : await engineBaseGet(name);
  await recordOnModelConfirm(
    engine, modelSetEvent('switched-model'),
    { orchestratorInstructions: 'Delegate under the orchestrator.' }, 'switched-model',
  );
  expect(runs.map(run => run.argv[run.argv.length - 1])).toEqual(['switched-model']);
});

test('switches around an off→on transition record in order', async () => {
  const runs: Run[] = [];
  const engine = switchEngine(runs);
  const engineBaseGet = engine.env.get;
  const withFlag = (flag: string) => async (name: string) =>
    name === 'ENABLE_SMART_ROUTER_ORCHESTRATOR' ? flag : await engineBaseGet(name);
  // The session model mirrors what the session reports after each switch lands.
  const atModel = (model: string) => { engine.session.model = async () => model; };
  const options = { orchestratorInstructions: 'Delegate under the orchestrator.' };
  const next = async () => ({ value: undefined });
  const handler = await recorderHandlerFor(options, 'switched-model');
  engine.env.get = withFlag('0');
  atModel('off-main');
  await handler(engine, modelSetEvent('off-main'), next);
  engine.env.get = withFlag('1');
  atModel('on-main');
  await handler(engine, modelSetEvent('on-main'), next);
  // One macrotask lets the chained second record start and push its run.
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(runs.map(run => run.argv[run.argv.length - 1])).toEqual(['off-main', 'on-main']);
});

test('an ineligible launch never records even with the session flag on', async () => {
  const runs: Run[] = [];
  const engine = switchEngine(runs);
  const next = async () => ({ value: undefined });
  const ineligible = captureSwitchHandlers({});
  const eligible = captureSwitchHandlers({ orchestratorInstructions: 'Delegate under the orchestrator.' });
  expect(eligible.length).toBe(ineligible.length + 1);
  let missing = '';
  try { await recorderIndexFor(ineligible, 'switched-model'); } catch (error) { missing = String(error); }
  expect(missing).toContain('no command-append handler starts a record run');
  for (const handler of ineligible) await handler(engine, modelSetEvent('switched-model'), next);
  expect(runs).toEqual([]);
});

test('a model switch without the launch python records nothing', async () => {
  const runs: Run[] = [];
  await recordOnModelConfirm(
    switchEngine(runs, { withPython: false }), modelSetEvent('switched-model'),
    { orchestratorInstructions: 'Delegate under the orchestrator.' }, 'switched-model',
  );
  expect(runs).toEqual([]);
});

test('an Auto alias records the serving main model, not the alias', async () => {
  const runs: Run[] = [];
  const auto = {
    models: [{ model: 'serving-main', label: 'Serving', autoModel: 'ug-auto-alias' }],
    mainModel: 'serving-main',
    storeKey: 'main-model',
  };
  await recordOnModelConfirm(
    switchEngine(runs, { model: 'ug-auto-alias' }), modelSetEvent('ug-auto-alias'),
    {
      orchestratorInstructions: 'Delegate under the orchestrator.',
      ENABLE_SMART_ROUTER_AUTO_MODE: '1',
      autoPicker: JSON.stringify(auto),
    },
    'ug-auto-alias',
  );
  expect(runs).toEqual([{
    argv: ['/ug/python', '-m', 'ucode.smart_routing.orchestrator', '--agent', 'claude', '--record-root-model', 'serving-main'],
    stdin: JSON.stringify({ session_id: 'session-1' }),
  }]);
});

test('a non-model command append records nothing', async () => {
  const runs: Run[] = [];
  const options = { orchestratorInstructions: 'Delegate under the orchestrator.' };
  const handler = await recorderHandlerFor(options, 'switched-model');
  await handler(switchEngine(runs), {
    door: 'command', origin: { kind: 'engine' }, uuid: 'plain-command',
    message: { type: 'system', content: [{ type: 'text', text: '<local-command-stdout>compacted 3 turns</local-command-stdout>' }] },
  }, async () => ({ value: undefined }));
  expect(runs).toEqual([]);
});

// The session model is the authoritative ID: a native confirmation
// that backticks a display label or a [1m] form must never record that text as the root.
test('a confirmation carrying a display label records the session model', async () => {
  const runs: Run[] = [];
  await recordOnModelConfirm(
    switchEngine(runs, { model: 'session-model' }), {
      door: 'command', origin: { kind: 'engine' }, uuid: 'model-confirmation',
      message: { type: 'system', content: [{ type: 'text', text: '<local-command-stdout>Set model to ``Sonnet 5 (Comfort)``</local-command-stdout>' }] },
    },
    { orchestratorInstructions: 'Delegate under the orchestrator.' }, 'session-model',
  );
  expect(runs.map(run => run.argv[run.argv.length - 1])).toEqual(['session-model']);
});

test('a later record waits for a slow earlier interpreter', async () => {
  const runs: Run[] = [];
  let releaseFirst!: () => void;
  let markFirstStarted!: () => void;
  const firstRelease = new Promise<void>(resolve => { releaseFirst = resolve; });
  const firstStarted = new Promise<void>(resolve => { markFirstStarted = resolve; });
  const engine = switchEngine(runs);
  let started = 0;
  engine.process.run = async (argv: readonly string[], init: { stdin: unknown }) => {
    started += 1;
    runs.push({ argv, stdin: init.stdin });
    if (started === 1) {
      markFirstStarted();
      await firstRelease;
    }
    return { exitCode: 0 };
  };
  const options = { orchestratorInstructions: 'Delegate under the orchestrator.' };
  const next = async () => ({ value: undefined });
  const handler = await recorderHandlerFor(options, 'switched-model');
  // The session model mirrors what the session reports after each switch lands.
  const atModel = (model: string) => { engine.session.model = async () => model; };
  atModel('old-main');
  await handler(engine, modelSetEvent('old-main'), next);
  await firstStarted;
  try {
    atModel('fresh-main');
    await handler(engine, modelSetEvent('fresh-main'), next);
    await new Promise(resolve => setTimeout(resolve, 0));
    // Only the first interpreter has started; the second record waits for its chain link.
    expect(runs.length).toBe(1);
  } finally {
    releaseFirst();
  }
  // One macrotask lets the chained second record start and push its run.
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(runs.map(run => run.argv[run.argv.length - 1])).toEqual(['old-main', 'fresh-main']);
});

test('a static Auto variant records the variant\'s fresh main model', async () => {
  const runs: Run[] = [];
  const auto = {
    models: [{ model: 'previous-main', label: 'Previous', autoModel: 'ug-auto-alias' }],
    mainModel: 'previous-main',
    variant: 'fresh-main',
    staticModel: 'ug-auto-alias',
    storeKey: 'main-model',
  };
  await recordOnModelConfirm(
    switchEngine(runs, { model: 'ug-auto-alias' }), modelSetEvent('ug-auto-alias'),
    {
      orchestratorInstructions: 'Delegate under the orchestrator.',
      ENABLE_SMART_ROUTER_AUTO_MODE: '1',
      autoPicker: JSON.stringify(auto),
    },
    'ug-auto-alias',
  );
  expect(runs.map(run => run.argv[run.argv.length - 1])).toEqual(['fresh-main']);
});

test('a model confirmation does not wait for the record interpreter', async () => {
  const runs: Run[] = [];
  let release!: () => void;
  const started = new Promise<void>(resolve => { release = resolve; });
  const engine = switchEngine(runs);
  engine.process.run = async (argv: readonly string[], init: { stdin: unknown }) => {
    runs.push({ argv, stdin: init.stdin });
    await started;
    return { exitCode: 0 };
  };
  // The run never resolves before release(), so awaiting the handler's own promise
  // here proves the confirmation path does not wait on the interpreter startup.
  await recordOnModelConfirm(
    engine, modelSetEvent('switched-model'),
    { orchestratorInstructions: 'Delegate under the orchestrator.' }, 'switched-model',
  );
  expect(runs.length).toBe(1);
  release();
});
