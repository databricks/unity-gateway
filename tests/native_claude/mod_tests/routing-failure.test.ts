import { expect, mock, test } from 'claude-code/testing';
import { registerSubagentRouting, routeAgentStream } from '../hooks/subagent-routing.ts';
import * as routingModule from '../hooks/subagent-routing.ts';
import * as registerModule from '../hooks/register.ts';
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

// Route one streamed Agent call through routeAgentStream and drain its output.
async function drainStream(io: any, input: { tool_use_id: string; prompt: string }) {
  async function* source() {
    yield { kind: 'tool', index: 0, id: input.tool_use_id, name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify({ prompt: input.prompt }) };
    yield { kind: 'stop' };
  }
  for await (const _chunk of routeAgentStream(io, {}, source())) { /* drain */ }
}

function toolHook(revision = incident.fail_closed_revision, controls?: any, wait?: () => Promise<void>) {
  let hook: any;
  (registerSubagentRouting as any)(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
  }), { routeCommand: ['/bin/ug'], routingRevision: revision }, undefined, wait, controls);
  return hook;
}

test('mod constants match the incident fixture', () => {
  expect(routingModule.FAIL_CLOSED_REVISION).toBe(incident.fail_closed_revision);
  expect(routingModule.ROUTER_SPAWN_FAILURE_REASON).toBe(incident.router_reason); expect(routingModule.REVIEW_ROUTER_FAILURE_REASON).toBe(incident.reviewer_reason);
});

test('an on-time route is kept despite a router warning', async () => {
  let hook: any;
  let spawn: any;
  registerSubagentRouting(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
    if (event === 'agent.spawn') spawn = args.at(-1);
  }) as any, { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any);
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }),
      stderr: 'Smart Router could not route subagent: router returned HTTP 503; using the original model' }) },
  };
  const result = await hook(engine, { tool: 'Agent', tool_use_id: 'warning-pick', prompt: 'inspect' },
    async () => ({ result: 'launched' }));
  expect(result).toEqual({ result: 'launched' });
  let child: any;
  await spawn(engine, { tool_use_id: 'warning-pick', parentModel: 'root', resume: false, tool_input: { prompt: 'inspect' } },
    async (input: any) => { child = input; return { agentId: 'child-1' }; });
  expect(child.model).toBe('sonnet');
});

test('a guarded pick shows no model until its brief is read', async () => {
  let hook: any;
  let row: any;
  registerSubagentRouting(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
    if (event === 'ui.render' && args[0]?.component === 'ToolUse') row = args.at(-1);
  }) as any, { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any);
  let reading = () => {};
  const read = new Promise<void>(resolve => { reading = resolve; });
  let finishRead = (_task: string) => {};
  const engine = { ...baseEngine(),
    env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json'
      : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    fs: { read: (path: string) => path.includes('orchestrator-task-')
      ? new Promise<string>(resolve => { finishRead = resolve; reading(); }) : Promise.reject(new Error('absent')) },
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

test('a guarded deny keeps the router warning', async () => {
  const logs: string[] = [];
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: '',
      stderr: 'Smart Router could not route subagent: router returned HTTP 503; using the original model' }) },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  const result = await toolHook()(engine, { tool: 'Agent', tool_use_id: 'warned', prompt: 'inspect' }, async () => ({ result: 'launched' }));
  expect(result.deny).toBe(incident.router_reason);
  expect(logs.some(text => text.includes('HTTP 503'))).toBe(true);
  expect(logs.some(text => text.includes('spawn was denied'))).toBe(true);
});

test('an on-time pick without a tool_use_id keeps the original settings', async () => {
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }), stderr: '' }) },
  };
  expect(await toolHook()(engine, { tool: 'Agent', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
});

test('a refusal without a tool_use_id is denied without the fallback log', async () => {
  const logs: string[] = [];
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ deny: 'refused' }), stderr: '' }) },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  expect((await toolHook()(engine, { tool: 'Agent', prompt: 'inspect' }, async () => ({ result: 'launched' }))).deny).toBe('refused');
  expect(logs.some(text => text.includes('original settings'))).toBe(false);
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

test('an unguarded call with only marker reserve logs its fallback', async () => {
  let hook: any;
  let now = 0;
  const logs: string[] = [];
  registerSubagentRouting(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
  }) as any, { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any, undefined,
    async () => { now = 8000; });
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: '', stderr: '' }) },
    clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  const result = await hook(engine, { tool: 'Agent', tool_use_id: 'reserve', prompt: 'inspect', model: 'sonnet' },
    async () => ({ result: 'launched' }));
  expect(result).toEqual({ result: 'launched' });
  expect(logs).toContain('Smart Router could not route this subagent; using its original settings.');
});

for (const picked of incident.wave_one_routes) {
  test(`revision-gated captured pick ${picked.selected_model} at ${picked.latency_s}s is denied after cutoff`, async () => {
    expect(picked.status).toBe(200);
    let now = 0;
    let launched = false;
    const logs: string[] = [];
    const hook = toolHook();
    const engine = { ...baseEngine(),
      process: { run: async () => {
        // Pre-router time is simulated; the incident did not record the budget start.
        now = 6500 + picked.latency_s * 1000;
        return { exitCode: 0, stdout: JSON.stringify({ model: picked.selected_model, rationale: '' }), stderr: '' };
      } },
      clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const result = await hook(engine, { tool: 'Agent', tool_use_id: `wave-${picked.latency_s}`, prompt: 'inspect' },
      async () => { launched = true; return { result: 'launched' }; });
    expect(result.deny).toBe(incident.router_reason);
    expect(launched).toBe(false);
    expect(logs.some(text => text.includes('spawn was denied'))).toBe(true);
  });
}

for (const revision of ['', 'subagent_orch_v0_router_policies_v3']) {
  test(`legacy revision ${revision || 'absent'} retains exact 503 fallback`, async () => {
    const logs: string[] = [];
    const warning = 'Smart Router could not route subagent: router returned HTTP 503; using the original model';
    const hook = toolHook(revision);
    const engine = { ...baseEngine(),
      process: { run: async () => ({ exitCode: 0, stdout: '', stderr: warning }) },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    expect(await hook(engine, { tool: 'Agent', tool_use_id: `legacy-${revision}`, prompt: 'inspect' },
      async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
    expect(logs).toEqual([warning]);
  });
}

for (const kind of ['late', 'exception', 'reserve'] as const) {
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
        return { exitCode: 0, stdout: '', stderr: '' };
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

test('gated empty-catalog marker keeps the spawn at marker reserve', async () => {
  let hook: any;
  let now = 0;
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any, undefined,
    async () => { now = 8000; });
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ routing_skip: 'empty_catalog' }), stderr: '' }) },
    clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
  };
  expect(await hook(engine, { tool: 'Agent', tool_use_id: 'empty-catalog', prompt: 'inspect' },
    async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
});

for (const kind of ['helper-failure', 'late-pick'] as const) {
  test(`gated ${kind} keeps the original spawn while routing is off`, async () => {
    let now = 0;
    const logs: string[] = [];
    const hook = toolHook();
    const engine = { ...baseEngine(),
      env: { get: async () => '0' },
      process: { run: async () => {
        if (kind === 'helper-failure') return { exitCode: 1, stdout: '', stderr: '' };
        now = 10500;
        return { exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }), stderr: '' };
      } },
      clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const result = await hook(engine, { tool: 'Agent', tool_use_id: `off-${kind}`, prompt: 'inspect' },
      async () => ({ result: 'launched' }));
    expect(result).toEqual({ result: 'launched' });
    expect(logs).toEqual(['Smart Router could not route this subagent; using its original settings.']);
  });
}

for (const kind of ['helper-failure', 'late-pick'] as const) {
  for (const path of ['tool', 'stream'] as const) for (const sessionOn of [false, true]) {
    test(`session-file ${sessionOn ? 'ON' : 'OFF'} controls the ${path} spawn on ${kind}`, async () => {
      let now = 0;
      let runs = 0;
      const logs: string[] = [];
      const hook = toolHook(incident.fail_closed_revision, registerModule.readSessionControls);
      const engine = { ...baseEngine(),
        env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' && !sessionOn ? '1' : '0' },
        fs: { read: async (name: string) => name === '/session/env.json' ? JSON.stringify({ ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: sessionOn ? '1' : '0' }) : '' },
        process: { run: async () => {
          runs++;
          if (kind === 'helper-failure') return { exitCode: 1, stdout: '', stderr: '' };
          now = 10500;
          return { exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }), stderr: '' };
        } },
        clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
        ui: { invalidate() {}, log: (text: string) => logs.push(text) },
      };
      const input = { tool: 'Agent', tool_use_id: `file-off-${path}-${kind}`, prompt: 'inspect' };
      if (path === 'stream') {
        const io = { ...registerModule.streamRouteIo(engine), reviewableSpawn: async () => true };
        async function* source() {
          yield { kind: 'tool', index: 0, id: input.tool_use_id, name: 'Agent' };
          yield { kind: 'input', index: 0, json: JSON.stringify({ prompt: input.prompt }) };
          yield { kind: 'stop' };
        }
        const streamed: any[] = [];
        for await (const chunk of routeAgentStream(io, {}, source())) streamed.push(chunk);
        // The stream pass routed the call and left its input as written; the tool hook below reuses that outcome.
        expect(runs).toBe(1);
        expect(streamed.find(chunk => chunk.kind === 'input').json).toBe(JSON.stringify({ prompt: input.prompt }));
      }
      const result = await hook(engine, input, async () => ({ result: 'launched' }));
      expect(runs).toBe(1);
      expect(result).toEqual(sessionOn ? { deny: incident.router_reason } : { result: 'launched' });
      expect(logs.some(text => text.includes(sessionOn ? 'spawn was denied' : 'original settings'))).toBe(true);
    });
  }
}

for (const state of ['environment-unreadable', 'file-off-environment-unreadable', 'file-missing', 'file-unreadable', 'file-unreadable-environment-off'] as const) {
  test(`gated failure respects ${state}`, async () => {
    const logs: string[] = [];
    const fileFails = state === 'file-missing' || state.startsWith('file-unreadable');
    const hook = toolHook(incident.fail_closed_revision, registerModule.readSessionControls);
    const engine = { ...baseEngine(),
      env: { get: async (name: string) => {
        if (name === 'UCODE_SESSION_ENV_FILE') return '/session/env.json';
        if (name === 'UCODE_SESSION_CONTROLS_DIR') return undefined;
        if (!fileFails) throw new Error('environment unavailable');
        return state !== 'file-unreadable-environment-off' && name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : '0';
      } },
      fs: { read: async () => {
        if (fileFails) throw new Error('file unavailable');
        return state === 'file-off-environment-unreadable'
          ? JSON.stringify({ ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' }) : '{}';
      }, exists: async () => state !== 'file-missing' },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const result = await hook(engine, { tool: 'Agent', tool_use_id: state, prompt: 'inspect' }, async () => ({ result: 'launched' }));
    // An unreadable environment or existing file leaves the call unguarded.
    if (state !== 'file-missing') {
      expect(result).toEqual({ result: 'launched' });
      expect(logs).toEqual(['Smart Router could not route this subagent; using its original settings.']);
    } else {
      expect(result).toEqual({ deny: incident.router_reason });
      expect(logs).toEqual(['Smart Router could not route this subagent; the spawn was denied.']);
    }
  });
}

for (const input of [{ prompt: 'gAAAAAopaque' }, { prompt: 'inspect', model: 'sonnet' }]) {
  test(`an unguarded empty-catalog response keeps the spawn ${JSON.stringify(input)}`, async () => {
    const logs: string[] = [];
    const hook = toolHook();
    const engine = { ...baseEngine(),
      process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ routing_skip: 'empty_catalog' }), stderr: '' }) },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const result = await hook(engine, { tool: 'Agent', tool_use_id: 'unguarded-skip', ...input },
      async () => ({ result: 'launched' }));
    expect(result).toEqual({ result: 'launched' });
    expect(logs).toEqual([]);
  });
}

test('native launch honors session-file OFF while environment stays on', {
  options: { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision },
}, async ($, on) => {
  mock.clock(on);
  const logs: string[] = [];
  on('session.id', () => ({ value: 's1' }));
  on('session.model', () => ({ value: 'root' }));
  on('env.get', (_$, e) => ({ value: e.name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : e.name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : '0' }));
  on('fs.read', (_$, e) => e.path === '/session/env.json'
    ? { value: JSON.stringify({ ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' }) }
    : { deny: 'not found' });
  on('settings.read', () => ({ value: {} }));
  on('process.run', () => ({ value: { exitCode: 1, stdout: '', stderr: '' } }));
  on('ui.log', (_$, e) => { logs.push(e.text); return { value: undefined }; });
  on('tool.call', () => ({ result: 'launched' }));
  expect(await $.tool.call({ tool: 'Agent', tool_use_id: 'native-file-off', prompt: 'inspect' })).toEqual({ result: 'launched' });
  expect(logs).toContain('Smart Router could not route this subagent; using its original settings.');
});

for (const state of ['environment', 'session-control']) test(`a ${state} read stalled past the cutoff leaves the spawn unguarded`, async () => {
  let now = 0;
  let releaseRead!: (value: string) => void;
  let timer: (() => void) | undefined;
  let guardCancelled = false;
  const blocked = new Promise<string>(resolve => { releaseRead = resolve; });
  const hook = toolHook(incident.fail_closed_revision, registerModule.readSessionControls);
  const engine = { ...baseEngine(),
    env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : state === 'environment' ? blocked : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : '0' },
    fs: { read: async () => state === 'session-control' ? blocked : '{}' },
    clock: { now: () => now, after: (_ms: number, fire: () => void) => { const first = !timer; timer ??= fire; return { cancel() { if (first) guardCancelled = true; } }; }, every: () => ({ cancel() {} }) },
  };
  const input = { tool: 'Agent', tool_use_id: `stalled-${path}`, prompt: 'inspect' };
  const call = (async () => {
    if (path === 'stream') {
      const io = { ...registerModule.streamRouteIo(engine), reviewableSpawn: async () => true };
      await drainStream(io, input);
    }
    return hook(engine, input, async () => ({ result: 'launched' }));
  })();
  await new Promise(resolve => setTimeout(resolve, 0));
  try {
    expect(timer).toBeDefined();
    now = 10001;
    timer!();
    expect(await call).toEqual({ result: 'launched' });
    expect(guardCancelled).toBe(true);
  } finally { releaseRead('{}'); await call; }
});

for (const stage of ['root wait', 'controls read'] as const) test(`a cutoff during the ${stage} leaves the spawn unguarded`, async () => {
  let timer: (() => void) | undefined;
  const logs: string[] = [];
  const hook = toolHook(incident.fail_closed_revision, registerModule.readSessionControls,
    stage === 'root wait' ? async () => { timer!(); } : undefined);
  const engine = { ...baseEngine(),
    env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    fs: { read: async () => { if (stage === 'controls read') timer!(); return '{}'; }, exists: async () => true },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    clock: { now: () => 0, after: (_ms: number, tick: () => void) => { timer ??= tick; return { cancel() {} }; }, every: () => ({ cancel() {} }) },
  };
  expect(await hook(engine, { tool: 'Agent', tool_use_id: `cutoff-${stage}`, prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
  expect(logs).toEqual(['Smart Router could not route this subagent; using its original settings.']);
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
  expect(logs).toEqual(['Smart Router could not route this subagent; the spawn was denied.']);
});

for (const skip of ['', 'no_assignment', 'not_a_spawn', 'explicit_model', 'fork_resume']) {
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

for (const state of ['unresolved', 'unreadable', 'malformed', 'invalid-value'] as const) {
  for (const path of ['tool', 'stream'] as const) {
    // Unreadable controls stay guarded and deny; an invalid session-file value is a definite OFF.
    test(`unknown ${state} controls ${state === 'invalid-value' ? 'keep' : 'deny'} the ${path} spawn on 503`, async () => {
      const logs: string[] = [];
      const hook = toolHook(incident.fail_closed_revision, registerModule.readSessionControls);
      const engine = { ...baseEngine(),
        env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE'
          ? state === 'unresolved' ? undefined : '/session/env.json'
          : name === 'ENABLE_SMART_ROUTING_V2' ? '1' : '0' },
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
      if (state === 'invalid-value') {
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

test('revision-off unexpected skip retains the main fallback log', async () => {
  const logs: string[] = [];
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ routing_skip: 'not_a_spawn' }), stderr: '' }) },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  const result = await toolHook('subagent_orch_v0_router_policies_v3')(engine,
    { tool: 'Agent', tool_use_id: 'revision-off-skip', prompt: 'inspect' }, async () => ({ result: 'launched' }));
  expect(result).toEqual({ result: 'launched' });
  expect(logs).toEqual(['Smart Router could not route this subagent; using its original settings.']);
});

test('revision-off marked refusal keeps main behavior', async () => {
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ deny: 'main refusal', gate: 'fail_closed' }), stderr: '' }) },
  };
  const result = await toolHook('subagent_orch_v0_router_policies_v3')(engine,
    { tool: 'Agent', tool_use_id: 'revision-off-marker', prompt: 'inspect' }, async () => ({ result: 'launched' }));
  expect(result).toEqual({ deny: 'main refusal' });
});

for (const shape of [{ fork: true }, { subagentType: 'fork' }, { subagent_type: 'fork' }, { resume: 'prior-child' }]) {
  test(`nested continuation ${JSON.stringify(shape)} keeps the spawn on failure`, async () => {
    const result = await toolHook()(baseEngine(), { tool: 'Agent', tool_use_id: `shape-${JSON.stringify(shape)}`,
      agentId: 'child', prompt: 'inspect', ...shape }, async () => ({ result: 'launched' }));
    expect(result).toEqual({ result: 'launched' });
  });
}

for (const stage of ['root-wait', 'post-route-ui'] as const) for (const path of ['tool', 'stream'] as const) {
  test(`gated ${stage} exception denies the ${path} spawn`, async () => {
    let invalidations = 0, waits = 0;
    const hook = toolHook(undefined, registerModule.readSessionControls, async () => {
      waits++; if (stage === 'root-wait') throw new Error('root failed');
    });
    const engine = { ...baseEngine(),
      env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : '1' },
      fs: { read: async () => '{}' },
      process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }), stderr: '' }) },
      ui: { invalidate() { if (stage === 'post-route-ui' && ++invalidations === 2) throw new Error('UI failed'); }, log() {} },
    };
    const input = { tool: 'Agent', tool_use_id: `exception-${stage}-${path}`, prompt: 'inspect' };
    if (path === 'stream') {
      const io = { ...registerModule.streamRouteIo(engine), reviewableSpawn: async () => true };
      await drainStream(io, input);
    }
    expect(await hook(engine, input, async () => ({ result: 'launched' }))).toEqual({ deny: incident.router_reason });
    if (path === 'stream') expect(waits).toBe(1);
  });
}

for (const state of ['revision-off', 'unknown'] as const) test(`${state} root-wait exception ${state === 'revision-off' ? 'retains main behavior' : 'denies the guarded spawn'}`, async () => {
  const logs: string[] = [];
  const hook = toolHook(state === 'revision-off' ? 'subagent_orch_v0_router_policies_v3' : incident.fail_closed_revision,
    registerModule.readSessionControls, async () => { throw new Error('root failed'); });
  const engine = { ...baseEngine(), env: { get: async () => undefined },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) } };
  let error: unknown, result: unknown;
  try { result = await hook(engine, { tool: 'Agent', tool_use_id: `root-${state}`, prompt: 'inspect' }, async () => ({ result: 'launched' })); }
  catch (caught) { error = caught; }
  if (state === 'revision-off') {
    expect(error instanceof Error && error.message).toBe('root failed');
    expect(logs).toEqual([]);
  } else {
    // Unknown controls stay guarded under the fail-closed revision, so the failure denies.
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
