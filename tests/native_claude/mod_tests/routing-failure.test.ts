import { expect, mock, test } from 'claude-code/testing';
import { registerSubagentRouting, routeAgentStream } from '../hooks/subagent-routing.ts';
import * as routingModule from '../hooks/subagent-routing.ts';
import * as registerModule from '../hooks/register.ts';
import { readControls } from '../hooks/routing-state.ts';
import { incident } from './routing-failure-fixture.ts';

const baseEngine = () => ({
  session: { id: async () => 's1', model: async () => 'root' },
  env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
  routingEnabled: async () => true,
  settings: { read: async () => ({}) },
  process: { run: async () => ({ exitCode: 1, stdout: '', stderr: '' }) },
  clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
  ui: { invalidate() {}, log() {} },
});

function toolHook(revision = routingModule.FAIL_CLOSED_REVISION, controls: any = registerModule.readSessionControls, wait?: () => Promise<void>) {
  let hook: any, spawn: any;
  (registerSubagentRouting as any)(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
    if (event === 'agent.spawn') spawn = args.at(-1);
  }), { routeCommand: ['/bin/ug'], routingRevision: revision }, undefined, wait, controls);
  return Object.assign(hook, { spawn });
}

// Route one streamed Agent call through routeAgentStream and drain its output.
async function drainStream(io: any, input: { tool_use_id: string; prompt: string }) {
  async function* source() {
    yield { kind: 'tool', index: 0, id: input.tool_use_id, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify({ prompt: input.prompt }) };
    yield { kind: 'stop' };
  }
  for await (const _chunk of routeAgentStream(io, {}, source())) { /* drain */ }
}

test('mod constants match the incident fixture', () => {
  expect(incident.fail_closed_revisions).toEqual([routingModule.FAIL_CLOSED_REVISION]);
  expect(routingModule.ROUTER_SPAWN_FAILURE_REASON).toBe(incident.router_reason); expect(routingModule.REVIEW_ROUTER_FAILURE_REASON).toBe(incident.reviewer_reason);
});
test('an on-time route is kept despite a router warning', async () => {
  const hook = toolHook();
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }),
      stderr: 'Smart Router could not route subagent: router returned HTTP 503; using the original model' }) },
  };
  const result = await hook(engine, { tool: 'Agent', tool_use_id: 'warning-pick', prompt: 'inspect' },
    async () => ({ result: 'launched' }));
  expect(result).toEqual({ result: 'launched' });
  let child: any;
  await hook.spawn(engine, { tool_use_id: 'warning-pick', parentModel: 'root', resume: false, tool_input: { prompt: 'inspect' } },
    async (input: any) => { child = input; return { agentId: 'child-1' }; });
  expect(child.model).toBe('sonnet');
  engine.process.run = async () => ({ exitCode: 0, stdout: JSON.stringify({ routing_skip: 'router_miss' }), stderr: '' });
  expect(await hook(engine, { tool: 'Agent', tool_use_id: 'guarded-skip', prompt: 'inspect' }, async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
});
test('a guarded pick shows no model until its brief is read', async () => {
  let hook: any;
  let row: any;
  registerSubagentRouting(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
    if (event === 'ui.render' && args[0]?.component === 'ToolUse') row = args.at(-1);
  }) as any, { routeCommand: ['/bin/ug'], routingRevision: routingModule.FAIL_CLOSED_REVISION } as any, undefined, undefined, registerModule.readSessionControls);
  let reading = () => {};
  const read = new Promise<void>(resolve => { reading = resolve; });
  let finishRead = (_task: string) => {};
  const engine = { ...baseEngine(),
    env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json'
      : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    fs: { read: (path: string) => path.includes('orchestrator-task-')
      ? new Promise<string>(resolve => { finishRead = resolve; reading(); }) : Promise.reject(new Error('absent')), exists: async () => false },
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '', prompt: 'brief' }), stderr: '' }) },
    ui: { ...baseEngine().ui, resolve: () => ({ Box: (props: any) => props, Text: (props: any) => props }) },
  };
  const description = async () => {
    let shown: any;
    await row(engine, { component: 'ToolUse', requestId: 'brief-read',
      props: { tool: 'Agent', input: { prompt: 'inspect', description: 'native' } } }, async (e: any) => { shown = e; return e; });
    return shown.props.input.description;
  };
  const call = hook(engine, { tool: 'Agent', tool_use_id: 'brief-read', prompt: 'inspect' }, async () => ({ result: 'launched' }));
  await read;
  expect(await description()).toBe('native');
  finishRead('inspect');
  expect(await call).toEqual({ result: 'launched' });
  expect(await description()).toContain('sonnet');
});

for (const [revision, denied] of [[routingModule.FAIL_CLOSED_REVISION, true], ['', false], ['unknown', false]] as const) {
  test(`${revision || 'absent'} revision ${denied ? 'denies a failed route' : 'keeps the fallback'} and keeps the router warning`, async () => {
    const logs: string[] = [], warning = 'Smart Router could not route subagent: router returned HTTP 503; using the original model';
    const engine = { ...baseEngine(), process: { run: async () => ({ exitCode: 0, stdout: '', stderr: warning }) },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) } };
    const result = await toolHook(revision)(engine, { tool: 'Agent', tool_use_id: 'warned', prompt: 'inspect' }, async () => ({ result: 'launched' }));
    if (denied) expect(result.deny).toBe(incident.router_reason); else expect(result).toEqual({ result: 'launched' });
    expect(logs.some(text => text.includes(denied ? routingModule.DENIED_LOG : warning))).toBe(true);
  });
}
test('a refusal without a tool_use_id is denied without the fallback log', async () => {
  const logs: string[] = [];
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ deny: 'refused' }), stderr: '' }) },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  expect((await toolHook()(engine, { tool: 'Agent', prompt: 'inspect' }, async () => ({ result: 'launched' }))).deny).toBe('refused');
  expect(logs.some(text => text.includes(routingModule.FALLBACK_LOG))).toBe(false);
});
test('a mod registered without a controls reader never denies a spawn', async () => {
  expect(await toolHook(routingModule.FAIL_CLOSED_REVISION, null)(baseEngine(), { tool: 'Agent', tool_use_id: 'no-reader', prompt: 'inspect' },
    async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
});
test('a clock that cannot schedule the cutoff leaves the call unguarded', async () => {
  const engine = { ...baseEngine(),
    clock: { now: () => 0, after: () => { throw new Error('clock unavailable'); }, every: () => ({ cancel() {} }) },
  };
  expect(await toolHook()(engine, { tool: 'Agent', tool_use_id: 'no-clock', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
});
test('a clock lost after the start keeps an on-time guarded pick', async () => {
  let reads = 0;
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }), stderr: '' }) },
    clock: { now: () => { if (reads++) throw new Error('clock lost'); return 0; }, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
  };
  expect(await toolHook()(engine, { tool: 'Agent', tool_use_id: 'lost-clock', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
});
for (const during of ['readTask', 'the record clock read'] as const) test(`a cutoff during ${during} denies a guarded pick and records nothing`, async () => {
  let cutoff = () => {}, reads = -Infinity, child: any = {}; const hook = toolHook(), id = `cutoff-${during}`;
  const engine = { ...baseEngine(), env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    fs: { read: async (path: string) => path.includes('orchestrator-task-') ? (cutoff(), 'inspect') : '{}', exists: async () => true },
    process: { run: async () => { reads = 0; return { ...PICK, stdout: JSON.stringify({ model: 'sonnet', rationale: '', ...(during === 'readTask' ? { prompt: 'brief' } : {}) }) }; } },
    clock: { now: () => { if (++reads === 2 && during !== 'readTask') cutoff(); return 0; }, every: () => ({ cancel() {} }), after: (ms: number, fire: () => void) => { if (ms === routingModule.SPAWN_ROUTE_BUDGET_MS) cutoff = fire; return { cancel() {} }; } },
  };
  expect(await hook(engine, { tool: 'Agent', tool_use_id: id, prompt: 'inspect' }, async () => ({ result: 'launched' }))).toEqual({ deny: incident.router_reason });
  await hook.spawn(engine, { tool_use_id: id, parentModel: 'root', resume: false, tool_input: { prompt: 'inspect' } }, async (input: any) => { child = input; return { agentId: 'c' }; }); expect(child.tool_use_id).toBe(id); expect(child.model).not.toBe('sonnet');
});
test('a failed redraw does not deny a guarded spawn', async () => {
  let redraws = 0;
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }), stderr: '' }) },
    ui: { invalidate() { if (!redraws++) throw new Error('redraw failed'); }, log() {} },
  };
  expect(await toolHook()(engine, { tool: 'Agent', tool_use_id: 'no-redraw', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
});
for (const [input, reason] of [
  [{ subagent_type: 'ug-smart-router:reviewer' }, incident.reviewer_reason],
  [{ agent_type: 'reviewer' }, incident.reviewer_reason],
  [{ prompt: 'gAAAAAopaque', description: 'inspect' }, incident.router_reason],
] as const) {
  test(`a failed route denies eligible input ${JSON.stringify(input)}`, async () => {
    const result = await toolHook()(baseEngine(), { tool: 'Agent', tool_use_id: 'failure', prompt: 'inspect', ...input },
      async () => ({ result: 'launched' }));
    expect(result.deny).toBe(reason);
  });
}

for (const fork of [{ fork: true }, { subagentType: 'fork' }]) {
  test(`a child's nested fork ${JSON.stringify(fork)} keeps its inherited model`, async () => {
    const engine = { ...baseEngine(), process: { run: async () => ({ exitCode: 0, stdout: '{}', stderr: '' }) } };
    const result = await toolHook()(engine, { tool: 'Agent', tool_use_id: `nested-${JSON.stringify(fork)}`, agentId: 'child-1', prompt: 'inspect', ...fork },
      async () => ({ result: 'launched' }));
    expect(result).toEqual({ result: 'launched' });
  });
}

for (const path of ['tool', 'stream'] as const) for (const state of ['off', 'on', 'unreadable', 'missing'] as const) {
  test(`session-file ${state} controls the ${path} spawn on helper-failure`, async () => {
    let runs = 0, guarded: unknown = true;
    const logs: string[] = [];
    const hook = toolHook(routingModule.FAIL_CLOSED_REVISION, registerModule.readSessionControls);
    const engine = { ...baseEngine(),
      env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : name === 'UCODE_SESSION_CONTROLS_DIR' && (state === 'unreadable' || state === 'missing') ? '/session/controls' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' && state !== 'on' ? '1' : '0' },
      fs: { read: async (name: string) => { if (name === '/session/controls/s1.json') throw Object.assign(new Error(state), { code: state === 'missing' ? 'ENOENT' : 'EBUSY' }); return name === '/session/env.json' ? JSON.stringify({ ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: state === 'off' ? '0' : '1' }) : ''; }, exists: async () => true },
      process: { run: async (_command: unknown, init: { stdin: string }) => { runs++; guarded = JSON.parse(init.stdin)._guarded; return { exitCode: 1, stdout: '', stderr: '' }; } },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const input = { tool: 'Agent', tool_use_id: `file-off-${path}`, prompt: 'inspect' };
    if (path === 'stream') {
      const io = { ...registerModule.streamRouteIo(engine), reviewableSpawn: async () => true };
      async function* source() {
        yield { kind: 'tool', index: 0, id: input.tool_use_id, name: 'Agent' };
        yield { kind: 'input', index: 0, json: JSON.stringify({ prompt: input.prompt }) };
        yield { kind: 'stop' };
      }
      const streamed: any[] = [];
      for await (const chunk of routeAgentStream(io, {}, source())) streamed.push(chunk);
      expect(runs).toBe(1);
      expect(streamed.find(chunk => chunk.kind === 'input').json).toBe(JSON.stringify({ prompt: input.prompt }));
    }
    const result = await hook(engine, input, async () => ({ result: 'launched' }));
    expect(runs).toBe(1);
    expect(result).toEqual(state === 'on' || state === 'missing' ? { deny: incident.router_reason } : { result: 'launched' });
    if (state === 'unreadable') expect(guarded).toBeUndefined();
    expect(logs.some(text => text.includes(state === 'on' || state === 'missing' ? routingModule.DENIED_LOG : routingModule.FALLBACK_LOG))).toBe(true);
  });
}
test('native launch honors session-file OFF while environment stays on', {
  options: { routeCommand: ['/bin/ug'], routingRevision: routingModule.FAIL_CLOSED_REVISION },
}, async ($, on) => {
  mock.clock(on);
  const logs: string[] = [];
  on('session.id', () => ({ value: 's1' }));
  on('session.model', () => ({ value: 'root' }));
  on('env.get', (_$, e) => ({ value: e.name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : e.name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : '0' }));
  on('fs.read', (_$, e) => e.path === '/session/env.json'
    ? { value: JSON.stringify({ ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0', ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT: 3 }) }
    : { deny: 'not found' });
  expect(await registerModule.readSessionControls({ env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : undefined },
    fs: { read: async () => JSON.stringify({ ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0', ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT: 3 }) } } as any)).toEqual({ ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' });
  on('settings.read', () => ({ value: {} }));
  on('process.run', () => ({ value: { exitCode: 1, stdout: '', stderr: '' } }));
  on('ui.log', (_$, e) => { logs.push(e.text); return { value: undefined }; });
  on('tool.call', () => ({ result: 'launched' }));
  expect(await $.tool.call({ tool: 'Agent', tool_use_id: 'native-file-off', prompt: 'inspect' })).toEqual({ result: 'launched' });
  expect(logs.some(text => text.includes(routingModule.FALLBACK_LOG))).toBe(true);
});

for (const lost of ['cutoff during the root wait', 'throwing environment read'] as const) test(`a ${lost} leaves the spawn unguarded, logging only the cutoff`, async () => {
  let timer: (() => void) | undefined;
  const logs: string[] = [];
  const hook = toolHook(routingModule.FAIL_CLOSED_REVISION, registerModule.readSessionControls, async () => { if (lost.startsWith('cutoff')) timer!(); });
  const engine = { ...baseEngine(),
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_V2' && lost.startsWith('throwing') ? Promise.reject(new Error('env unavailable'))
      : name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    fs: { read: async () => '{}', exists: async () => true },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    clock: { now: () => 0, after: (_ms: number, tick: () => void) => { timer ??= tick; return { cancel() {} }; }, every: () => ({ cancel() {} }) },
  };
  expect(await hook(engine, { tool: 'Agent', tool_use_id: `unguarded-${lost}`, prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
  expect(logs.filter(text => text.includes('spawn is not guarded'))).toHaveLength(lost.startsWith('cutoff') ? 1 : 0);
});
test('a root wait that throws cancels its cutoff', async () => {
  let cancelled = false;
  const engine = { ...baseEngine(), clock: { now: () => 0, after: () => ({ cancel() { cancelled = true; } }), every: () => ({ cancel() {} }) } };
  expect(await toolHook(routingModule.FAIL_CLOSED_REVISION, null, async () => { throw new Error('root'); })(engine, { tool: 'Agent', tool_use_id: 'root-throws', prompt: 'inspect' },
    async () => ({ result: 'launched' })).catch((error: Error) => error.message)).toBe('root');
  expect(cancelled).toBe(true);
});
test('a failed final redraw keeps a guarded refusal and cancels its cutoff', async () => {
  const logs: string[] = [];
  let cancelled = false;
  const engine = { ...baseEngine(),
    clock: { now: () => 0, after: () => ({ cancel() { cancelled = true; } }), every: () => ({ cancel() {} }) },
    ui: { invalidate() { throw new Error('redraw failed'); }, log: (text: string) => logs.push(text) },
  };
  expect(await toolHook()(engine, { tool: 'Agent', tool_use_id: 'final-redraw', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ deny: incident.router_reason });
  expect(cancelled).toBe(true);
  expect(logs.some(text => text.includes(routingModule.DENIED_LOG))).toBe(true);
});

test('a non-strict controls read falls back to the launch file when the own file is busy', async () => {
  const read = async (path: string) => { if (path.endsWith('s1.json')) throw Object.assign(new Error('busy'), { code: 'EBUSY' }); return '{"A":"1"}'; };
  const io = { launchFile: '/l.json', directory: '/d', sessionId: async () => 's1', read, exists: async () => true };
  expect(await readControls(io)).toEqual({ A: '1' });
  await expect(readControls({ ...io, strict: true })).rejects.toThrow('unreadable session controls');
});

const lockedEngine = (run: (command: any, init: any) => Promise<any>, after = (_ms: number, _fire: () => void) => ({ cancel() {} })) => ({ ...baseEngine(),
  env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
  fs: { read: async () => { throw new Error('EBUSY: resource busy or locked'); }, exists: async () => true },
  clock: { now: () => 0, every: () => ({ cancel() {} }), after },
  process: { run },
});

test('a failed controls read lets the hook decide, and its deny is kept', async () => {
  let sent: any;
  const engine = lockedEngine(async (_command, { stdin }) => {
    sent = JSON.parse(stdin);
    return { exitCode: 0, stdout: JSON.stringify({ deny: incident.router_reason }), stderr: '' };
  });
  expect(await toolHook()(engine, { tool: 'Agent', tool_use_id: 'transient', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ deny: incident.router_reason });
  expect('_guarded' in sent).toBe(false);
});

for (const skip of ['', 'empty_catalog', 'explicit_model']) {
  test(`gated native response ${skip || 'empty'} ${skip ? 'keeps' : 'denies'} the spawn`, async () => {
    const hook = toolHook();
    const engine = { ...baseEngine(),
      process: { run: async () => ({ exitCode: 0, stdout: skip ? JSON.stringify({ routing_skip: skip }) : '', stderr: '' }) },
    };
    expect(await hook(engine, { tool: 'Agent', tool_use_id: `skip-${skip}`, prompt: 'inspect' },
      async () => ({ result: 'launched' }))).toEqual(skip ? { result: 'launched' } : { deny: incident.router_reason });
  });
}

test('gated routing releases a late pick when its start clock is unavailable', async () => {
  let timer: (() => void) | undefined;
  let finish!: (value: any) => void;
  const pending = new Promise(resolve => { finish = resolve; });
  const hook = toolHook();
  const engine = { ...baseEngine(),
    process: { run: async () => pending },
    clock: { now: () => { throw new Error('unavailable'); }, after: (_ms: number, fire: () => void) => { timer = fire; return { cancel() {} }; }, every: () => ({ cancel() {} }) },
  };
  const call = hook(engine, { tool: 'Agent', tool_use_id: 'no-clock', prompt: 'inspect' }, async () => ({ result: 'launched' }));
  await new Promise(resolve => setTimeout(resolve, 0));
  try {
    expect(timer).toBeDefined();
    timer!();
    expect(await call).toEqual({ deny: incident.router_reason });
  } finally {
    finish({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }), stderr: '' });
    await call;
  }
});

for (const shape of ['fork', 'resume'] as const) for (const outcome of ['failure', 'late', 'timeout', 'refusal', 'late-refusal'] as const) {
  test(`nested ${shape} is not failure-guarded on ${outcome}`, async () => {
    let now = 0, fire: (() => void) | undefined, finish!: (value: any) => void;
    const pending = new Promise(resolve => { finish = resolve; });
    const hook = toolHook();
    const engine = { ...baseEngine(),
      process: { run: async () => {
        if (outcome === 'timeout') return pending;
        if (outcome === 'failure') return { exitCode: 1, stdout: '', stderr: '' };
        if (outcome.startsWith('late')) now = 10500;
        return { exitCode: 0, stdout: JSON.stringify(outcome.endsWith('refusal') ? { deny: 'nested denied' } : { model: 'other-model', rationale: '' }), stderr: '' };
      } },
      clock: { now: () => now, after: (ms: number, tick: () => void) => { if (ms >= 9000) fire = tick; return { cancel() {} }; }, every: () => ({ cancel() {} }) },
    };
    const input = { tool: 'Agent', tool_use_id: `${shape}-${outcome}`, agentId: 'child', prompt: 'inspect',
      ...(shape === 'fork' ? { subagent_type: 'fork' } : { resume: 'prior-child' }) };
    const call = hook(engine, input, async () => ({ result: 'launched' }));
    try {
      if (outcome === 'timeout') { await new Promise(resolve => setTimeout(resolve, 0)); expect(fire).toBeDefined(); fire!(); }
      expect(await call).toEqual(outcome.endsWith('refusal') ? { deny: 'nested denied' } : { result: 'launched' });
    } finally { finish({ exitCode: 1, stdout: '', stderr: '' }); await call; }
  });
}

test('the control adapter rejects unknown environment keys', async () => {
  let rejected = false;
  const engine = { ...baseEngine(), env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : '1' } };
  const io = routingModule.routeIo(engine, async control => {
    try { await control.env.get('FUTURE_KEY'); } catch { rejected = true; }
    return {};
  });
  await io.sessionRoutingEnabled();
  expect(rejected).toBe(true);
});

for (const state of ['no-file-on', 'no-file-off', 'unreadable', 'malformed', 'invalid-value'] as const) {
  for (const path of ['tool', 'stream'] as const) {
    // Unreadable controls stay guarded and deny; an invalid session-file value is a definite OFF.
    // With no session file the launch environment decides, as in the Python hook.
    const keep = state === 'invalid-value' || state === 'no-file-off';
    test(`${state} controls ${keep ? 'keep' : 'deny'} the ${path} spawn on 503`, async () => {
      const logs: string[] = [];
      const hook = toolHook(incident.fail_closed_revision, registerModule.readSessionControls);
      const engine = { ...baseEngine(),
        env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE'
          ? state.startsWith('no-file') ? undefined : '/session/env.json'
          : name === 'ENABLE_SMART_ROUTING_V2' && state !== 'no-file-off' ? '1' : '0' },
        fs: { read: async () => {
          if (state === 'unreadable') throw new Error('unreadable');
          if (state === 'malformed') return '{';
          return JSON.stringify({ ENABLE_SMART_ROUTING_SUBAGENT_ONLY: 'invalid' });
        } },
        process: { run: async () => ({ exitCode: 0, stdout: '',
          stderr: 'Smart Router could not route subagent: router returned HTTP 503; using the original model' }) },
        ui: { invalidate() {}, log: (text: string) => logs.push(text) },
      };
      const input = { tool: 'Agent', tool_use_id: `unknown-${state}-${path}`, prompt: 'inspect' };
      if (path === 'stream') {
        const io = { ...registerModule.streamRouteIo(engine), reviewableSpawn: async () => true };
        await drainStream(io, input);
      }
      const result = await hook(engine, input, async () => ({ result: 'launched' }));
      if (keep) {
        expect(result).toEqual({ result: 'launched' });
        expect(logs).toEqual(['Smart Router could not route subagent: router returned HTTP 503; using the original model']);
      } else {
        expect(result).toEqual({ deny: incident.router_reason });
        expect(logs).toEqual(['Smart Router could not route subagent: router returned HTTP 503',
          'Smart Router could not route this subagent; the spawn was denied.']);
      }
    });
  }
}

for (const marked of [false, true]) {
  test(`${marked ? 'gated' : 'reviewer'} refusal with unreadable controls`, async () => {
    const logs: string[] = [];
    const hook = toolHook(incident.fail_closed_revision, registerModule.readSessionControls);
    const engine = { ...baseEngine(),
      env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : '1' },
      fs: { read: async () => { throw new Error('unreadable'); } },
      process: { run: async () => ({ exitCode: 0,
        stdout: JSON.stringify({ deny: incident.reviewer_reason, ...(marked ? { gate: 'fail_closed' } : {}) }), stderr: '' }) },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const result = await hook(engine, { tool: 'Agent', tool_use_id: `unreadable-refusal-${marked}`, prompt: 'inspect' },
      async () => ({ result: 'launched' }));
    // Unreadable controls keep the call guarded, so even a gate-marked refusal applies.
    expect(result).toEqual({ deny: incident.reviewer_reason });
    expect(logs).toEqual([]);
  });
}

test('revision-off marked refusal keeps main behavior', async () => {
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ deny: 'main refusal', gate: 'fail_closed' }), stderr: '' }) },
  };
  const result = await toolHook('subagent_orch_v0_router_policies_v3')(engine,
    { tool: 'Agent', tool_use_id: 'revision-off-marker', prompt: 'inspect' }, async () => ({ result: 'launched' }));
  expect(result).toEqual({ deny: 'main refusal' });
});

for (const stage of ['root-wait', 'post-route-ui', 'post-skip-ui'] as const) for (const path of ['tool', 'stream'] as const) {
  // Only the root wait can still deny; the final redraw runs after the outcome is settled.
  test(`gated ${stage} exception ${stage === 'root-wait' ? 'denies' : 'keeps'} the ${path} spawn`, async () => {
    let invalidations = 0, waits = 0;
    const hook = toolHook(undefined, registerModule.readSessionControls, async () => {
      waits++; if (stage === 'root-wait') throw new Error('root failed');
    });
    const engine = { ...baseEngine(),
      env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : '1' },
      fs: { read: async () => '{}' },
      process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify(stage === 'post-skip-ui'
        ? { routing_skip: 'explicit_model' } : { model: 'sonnet', rationale: '' }), stderr: '' }) },
      ui: { invalidate() { if (stage !== 'root-wait' && ++invalidations === 2) throw new Error('UI failed'); }, log() {} },
    };
    const input = { tool: 'Agent', tool_use_id: `exception-${stage}-${path}`, prompt: 'inspect' };
    if (path === 'stream') {
      const io = { ...registerModule.streamRouteIo(engine), reviewableSpawn: async () => true };
      await drainStream(io, input);
    }
    expect(await hook(engine, input, async () => ({ result: 'launched' })))
      .toEqual(stage === 'root-wait' ? { deny: incident.router_reason } : { result: 'launched' });
    if (path === 'stream') expect(waits).toBe(1);
  });
}

for (const state of ['revision-off', 'no-file-off', 'unreadable'] as const) test(`${state} root-wait exception ${state === 'unreadable' ? 'denies the guarded spawn' : 'retains main behavior'}`, async () => {
  const logs: string[] = [];
  const hook = toolHook(state === 'revision-off' ? 'subagent_orch_v0_router_policies_v3' : incident.fail_closed_revision,
    registerModule.readSessionControls, async () => { throw new Error('root failed'); });
  const engine = { ...baseEngine(),
    env: { get: async (name: string) => state === 'unreadable' && name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : undefined },
    fs: { read: async () => { throw new Error('unreadable'); } },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) } };
  let error: unknown, result: unknown;
  try { result = await hook(engine, { tool: 'Agent', tool_use_id: `root-${state}`, prompt: 'inspect' }, async () => ({ result: 'launched' })); }
  catch (caught) { error = caught; }
  if (state !== 'unreadable') {
    expect(error instanceof Error && error.message).toBe('root failed');
    expect(logs).toEqual([]);
  } else {
    // Unreadable controls stay guarded under the fail-closed revision, so the failure denies.
    expect(result).toEqual({ deny: incident.router_reason });
    expect(logs).toEqual(['Smart Router could not route this subagent; the spawn was denied.']);
  }
});

test('revision-off initial UI exception propagates without fallback log', async () => {
  const logs: string[] = [];
  const engine = { ...baseEngine(), ui: { invalidate() { throw new Error('UI failed'); }, log: (text: string) => logs.push(text) } };
  let error: unknown;
  try { await toolHook('subagent_orch_v0_router_policies_v3')(engine,
    { tool: 'Agent', tool_use_id: 'ui-off', prompt: 'inspect' }, async () => ({ result: 'launched' })); }
  catch (caught) { error = caught; }
  expect(error instanceof Error && error.message).toBe('UI failed');
  expect(logs).toEqual([]);
});

test('inherited empty routing values follow routingEnabled; only session-file values must be 0/1', async () => {
  const environment = async () => ({ ENABLE_SMART_ROUTING_V2: '', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1' });
  expect(await routingModule.sessionRoutingEnabled({ controls: async () => ({}), environment })).toBe(true);
  expect(await routingModule.sessionRoutingEnabled({ controls: async () => ({ ENABLE_SMART_ROUTING_SUBAGENT_ONLY: 'yes' }), environment })).toBe(false);
});

test('a root-wait failure after another waiter reserved the call adds no conflicting denial', async () => {
  let rejectSecond!: (error: Error) => void;
  const second = new Promise<void>((_resolve, reject) => { rejectSecond = reject; });
  let waits = 0;
  const hook = toolHook(incident.fail_closed_revision, undefined, () => waits++ === 0 ? Promise.resolve() : second);
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }), stderr: '' }) },
  };
  const input = { tool: 'Agent', tool_use_id: 'two-waiters', prompt: 'inspect' };
  const first = hook(engine, input, async () => ({ result: 'launched' }));
  const late = hook(engine, input, async () => ({ result: 'launched' }));
  await new Promise(resolve => setTimeout(resolve, 0));
  rejectSecond(new Error('root publication failed'));
  expect(await first).toEqual({ result: 'launched' });
  expect(await late).toEqual({ result: 'launched' });
});

test('a guarded router refusal keeps its reason when the final redraw fails', async () => {
  let redraws = 0;
  const hook = toolHook();
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ deny: 'router says no' }), stderr: '' }) },
    ui: { invalidate() { if (++redraws > 1) throw new Error('unavailable'); }, log() {} },
  };
  expect(await hook(engine, { tool: 'Agent', tool_use_id: 'refusal-redraw', prompt: 'inspect' },
    async () => ({ result: 'launched' }))).toEqual({ deny: 'router says no' });
});

for (const [failure, run] of [['stalls', () => new Promise(() => {})], ['crashes', async () => ({ exitCode: 1, stdout: '', stderr: '' })]] as const) {
  test(`a hook left to decide that ${failure} releases the spawn by the cutoff`, async () => {
    const timers: { ms: number; fire: () => void }[] = [];
    const engine = lockedEngine(run, (ms, fire) => { timers.push({ ms, fire }); return { cancel() {} }; });
    const call = toolHook()(engine, { tool: 'Agent', tool_use_id: `hook-${failure}`, prompt: 'inspect' }, async () => ({ result: 'launched' }));
    for (let i = 0; !timers.length && i < 100; i++) await new Promise(resolve => setTimeout(resolve, 0));
    expect(timers.length).toBeGreaterThan(0);
    for (const timer of timers) if (timer.ms <= routingModule.SPAWN_ROUTE_BUDGET_MS) timer.fire();
    const unreleased = new Promise(resolve => setTimeout(() => resolve('not released'), 1000));
    expect(await Promise.race([call, unreleased])).toEqual({ result: 'launched' });
  });
}

const PICK = { exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }), stderr: '' };
const parityReplies: Record<string, [number, (hookGuards: boolean) => typeof PICK]> = {
  pick_on_time: [0, () => PICK], pick_late: [1, () => PICK], pick_just_in_time: [-1, () => PICK],
  timeout: [0, () => { throw new Error('hook timed out'); }],
  http_503: [0, hookGuards => ({ exitCode: 0, stdout: hookGuards ? JSON.stringify({ deny: incident.router_reason }) : '', stderr: 'Smart Router could not route subagent: router returned HTTP 503; using the original model' })],
  empty_reply: [0, () => ({ exitCode: 0, stdout: '{}', stderr: '' })],
  no_pick_no_reason: [0, () => ({ exitCode: 0, stdout: '', stderr: '' })],
  explicit_model: [0, () => ({ exitCode: 0, stdout: JSON.stringify({ routing_skip: 'explicit_model' }), stderr: '' })],
};
const parityReads: Record<string, () => string | Promise<string>> = { on: () => '{}', file_unreadable: () => '{not json', read_stalls: () => new Promise<string>(() => {}),
  off: () => JSON.stringify({ ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' }) };
test('parity replies cover every outcome', () => { expect(Object.keys(parityReplies).sort()).toEqual(Object.keys(incident.parity.outcomes).sort()); });
for (const [state, kind] of Object.entries(incident.parity.states) as [string, string][]) {
  for (const [outcome, expected] of Object.entries(incident.parity.outcomes).filter(([outcome]) => !incident.parity.mod_read_fails.includes(state) || outcome === 'http_503') as [string, any][]) for (const withId of [true, false]) {
    test(`parity ${state} x ${outcome}${withId ? '' : ' without a tool_use_id'}`, async () => {
      let now = 0, stalled = false;
      const hook = toolHook();
      const [offset, reply] = parityReplies[outcome];
      const engine = { ...baseEngine(),
        env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
        fs: { read: async () => state in incident.parity.wrong_shapes ? JSON.stringify(incident.parity.wrong_shapes[state])
          : parityReads[state]?.() ?? Promise.reject(new Error('EISDIR: illegal operation on a directory')),
        exists: async () => state !== 'file_missing' },
        process: { run: async (_command: any, { stdin }: any) => {
          if (offset) now = routingModule.SPAWN_ROUTE_BUDGET_MS + offset;
          const sent = JSON.parse(stdin), hookGuards = sent._guarded ?? state === 'read_transient';
          return state === 'off' ? { ...PICK, stdout: '' } : reply(hookGuards);
        } },
        clock: { now: () => now, every: () => ({ cancel() {} }), after: (_ms: number, fire: () => void) => { // The spawn's cutoff, its first timer, overtakes a stalled read.
          if (state === 'read_stalls' && !stalled) { stalled = true; setTimeout(fire, 0); }
          return { cancel() {} };
        } },
      };
      const input: any = { tool: 'Agent', prompt: 'inspect', ...(outcome === 'explicit_model' ? { model: 'haiku' } : {}) };
      if (withId) input.tool_use_id = `parity-${state}-${outcome}`;
      const result = await hook(engine, input, async () => ({ result: 'launched' }));
      let child: any = {};
      if (!result.deny) await hook.spawn(engine, { tool_use_id: input.tool_use_id, parentModel: 'root', resume: false, tool_input: { prompt: 'inspect' } },
        async (spawned: any) => { child = spawned; return { agentId: 'child' }; });
      const decision = result.deny ? 'deny' : child.model === 'sonnet' ? 'apply' : 'keep';
      expect(decision).toBe(!withId && expected[kind] === 'apply' ? incident.parity.unrecordable_pick[kind] : expected[kind]);
    });
  }
}

for (const kind of ['late', 'exception', 'reserve', 'skip'] as const) {
  test(`legacy ${kind} keeps the original spawn and fallback log`, async () => {
    let hook: any;
    let now = 0;
    const logs: string[] = [];
    registerSubagentRouting(((event: string, ...args: any[]) => {
      if (event === 'tool.call') hook = args.at(-1);
    }) as any, { routeCommand: ['/bin/ug'], routingRevision: 'subagent_orch_v0_router_policies_v3' } as any, undefined,
    async () => { if (kind === 'reserve') now = 8000; });
    const engine = { ...baseEngine(),
      process: { run: async () => {
        if (kind === 'exception') throw new Error('unavailable');
        if (kind === 'late') { now = 10500; return { exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }), stderr: '' }; }
        return { exitCode: 0, stdout: kind === 'skip' ? JSON.stringify({ routing_skip: 'not_a_spawn' }) : '', stderr: '' };
      } },
      clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const result = await hook(engine, { tool: 'Agent', tool_use_id: `legacy-${kind}`, prompt: 'inspect' },
      async () => ({ result: 'launched' }));
    expect(result).toEqual({ result: 'launched' });
    expect(logs).toEqual(['Smart Router could not route this subagent; using its original settings.']);
  });
}

test('gated 503 reports denial without a contradictory fallback warning', async () => {
  const logs: string[] = [];
  const warning = 'Smart Router could not route subagent: router returned HTTP 503; using the original model';
  const hook = toolHook();
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ deny: incident.reviewer_reason }), stderr: warning }) },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  expect(await hook(engine, { tool: 'Agent', tool_use_id: 'gated-503', prompt: 'inspect', subagent_type: 'reviewer' },
    async () => ({ result: 'launched' }))).toEqual({ deny: incident.reviewer_reason });
  // The router's cause is kept without its fallback clause, then the denial is reported.
  expect(logs).toEqual(['Smart Router could not route subagent: router returned HTTP 503', 'Smart Router could not route this subagent; the spawn was denied.']);
});

for (const [revision, denied] of [['subagent_orch_v0_router_policies_v3', false], [incident.fail_closed_revision, true]] as const) {
  test(`${revision} handles a stalled hook at the cutoff`, async () => {
    let release: (() => void) | undefined, finish!: (value: any) => void;
    const pending = new Promise(resolve => { finish = resolve; });
    const logs: string[] = [];
    const hook = toolHook(revision);
    const engine = { ...baseEngine(),
      process: { run: () => pending },
      clock: { now: () => 0, after: (ms: number, fire: () => void) => { if (ms >= 9000) release = fire; return { cancel() {} }; }, every: () => ({ cancel() {} }) },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const call = hook(engine, { tool: 'Agent', tool_use_id: revision, prompt: 'inspect' }, async () => ({ result: 'launched' }));
    await new Promise(resolve => setTimeout(resolve, 0));
    try {
      expect(release).toBeDefined(); release!();
      const result = await call;
      expect(result).toEqual(denied ? { deny: incident.router_reason } : { result: 'launched' });
      expect(logs).toEqual([denied ? 'Smart Router could not route this subagent; the spawn was denied.' : 'Smart Router could not route this subagent; using its original settings.']);
    } finally { finish({ exitCode: 1, stdout: '', stderr: '' }); await call; }
  });
}

for (const mode of ['late', 'reserve'] as const) test(`gated ${mode} empty output denies the spawn`, async () => {
  let now = 0;
  const hook = toolHook(undefined, undefined, async () => { if (mode === 'reserve') now = 8000; });
  const engine = { ...baseEngine(),
    process: { run: async () => { if (mode === 'late') now = 10500; return { exitCode: 0, stdout: '', stderr: '' }; } },
    clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
  };
  expect(await hook(engine, { tool: 'Agent', tool_use_id: `gated-empty-${mode}`, prompt: 'inspect' },
    async () => ({ result: 'launched' }))).toEqual({ deny: incident.router_reason });
});

test('native launch options enable revision-gated denial', {
  options: { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision },
}, async ($, on) => {
  mock.clock(on);
  let launched = false;
  const warning = 'Smart Router could not route subagent: router returned HTTP 503; using the original model';
  on('session.id', () => ({ value: 's1' }));
  on('session.model', () => ({ value: 'root' }));
  on('env.get', (_$, e) => ({ value: e.name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : e.name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined }));
  on('fs.read', () => ({ value: '{}' }));
  on('settings.read', () => ({ value: {} }));
  on('process.run', () => ({ value: { exitCode: 0, stdout: '', stderr: warning } }));
  on('ui.log', () => ({ value: undefined }));
  on('tool.call', () => { launched = true; return { result: 'launched' }; });
  const result = await $.tool.call({ tool: 'Agent', tool_use_id: 'native-revision', prompt: 'inspect', subagent_type: 'reviewer' });
  expect(result).toEqual({ deny: incident.reviewer_reason });
  expect(launched).toBe(false);
});

test('an on-time pick survives the cutoff while its brief is read', async () => {
  let hook: any;
  let spawn: any;
  let cutoff: (() => void) | undefined, fired = false;
  let finishRead!: (value: string) => void;
  const stalledRead = new Promise<string>(resolve => { finishRead = resolve; });
  registerSubagentRouting(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
    if (event === 'agent.spawn') spawn = args.at(-1);
  }) as any, { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any);
  const engine = { ...baseEngine(),
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : name === 'UCODE_SESSION_ENV_FILE' ? '/tmp/session.env' : undefined },
    // The task read stalls and the spawn's cutoff fires while it is still running.
    fs: { read: async () => { cutoff!(); fired = true; return stalledRead; } },
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '', prompt: 'task\n\nParent note: inspect' }), stderr: '' }) },
    clock: { now: () => 0, after: (ms: number, fire: () => void) => { if (ms >= 9000) cutoff = fire; return { cancel() {} }; }, every: () => ({ cancel() {} }) },
  };
  try {
    const result = await hook(engine, { tool: 'Agent', tool_use_id: 'slow-brief', prompt: 'inspect' },
      async () => ({ result: 'launched' }));
    expect(fired).toBe(true);
    expect(result).toEqual({ result: 'launched' });
    let child: any;
    await spawn(engine, { tool_use_id: 'slow-brief', parentModel: 'root', resume: false, tool_input: { prompt: 'inspect' } },
      async (input: any) => { child = input; return { agentId: 'child-1' }; });
    expect(child.model).toBe('sonnet');
    // The brief was dropped, so the child does not get the routed prompt.
    expect(child.prompt).not.toBe('task\n\nParent note: inspect');
  } finally { finishRead('task'); }
});

for (const failure of ['pre-router-ui', 'post-pick-read', 'stalled-task']) test(`streamed ${failure} ${failure === 'stalled-task' ? 'keeps the on-time pick' : 'persists a denial'}`, async () => {
  let launched = false, first = true, timer: (() => void) | undefined, finish!: (value: string) => void, started!: () => void;
  const pending = new Promise<string>(resolve => { finish = resolve; });
  const reading = new Promise<void>(resolve => { started = resolve; });
  const logs: string[] = [];
  const hook = toolHook();
  const engine = { ...baseEngine(),
    readTask: async () => { if (failure === 'stalled-task') { started(); return pending; } throw new Error('task read failed'); },
    clock: { now: () => 0, after: (ms: number, fire: () => void) => { if (ms >= 9000) timer = fire; return { cancel() {} }; }, every: () => ({ cancel() {} }) },
    reviewableSpawn: async () => true,
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '', prompt: 'task\n\nParent note: inspect' }), stderr: '' }) },
    ui: { invalidate() { if (failure === 'pre-router-ui' && first) { first = false; throw new Error('unavailable'); } }, log: (text: string) => logs.push(text) },
  };
  const stream = drainStream(engine, { tool_use_id: 'stream-read-fail', prompt: 'inspect' });
  try { if (failure === 'stalled-task') { await reading; expect(timer).toBeDefined(); timer!(); } await stream; }
  finally { finish('task'); await stream; }
  const result = await hook(engine, { tool: 'Agent', tool_use_id: 'stream-read-fail', prompt: 'inspect' },
    async () => { launched = true; return { result: 'launched' }; });
  if (failure === 'stalled-task') {
    // A task read still running at the cutoff drops only the optional brief.
    expect(result).toEqual({ result: 'launched' });
    expect(launched).toBe(true);
    expect(logs).not.toContain('Smart Router could not route this subagent; the spawn was denied.');
    return;
  }
  expect(result.deny).toBe(incident.router_reason);
  expect(launched).toBe(false);
  expect(logs).toContain('Smart Router could not route this subagent; the spawn was denied.');
});

      let runs = 0;
          runs++;
