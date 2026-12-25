import { expect, mock, test } from 'claude-code/testing';
import { registerSubagentRouting, routeAgentStream } from '../hooks/subagent-routing.ts';
import * as routingModule from '../hooks/subagent-routing.ts';
import { incident } from './routing-failure-fixture.ts';

test('an on-time route is kept despite a router warning', async () => {
  let hook: any;
  let spawn: any;
  registerSubagentRouting(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
    if (event === 'agent.spawn') spawn = args.at(-1);
  }) as any, { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    routingEnabled: async () => true,
    settings: { read: async () => ({}) },
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }),
      stderr: 'Smart Router could not route subagent: router returned HTTP 503; using the original model' }) },
    clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const result = await hook(engine, { tool: 'Agent', tool_use_id: 'warning-pick', prompt: 'inspect' },
    async () => ({ result: 'launched' }));
  expect(result).toEqual({ result: 'launched' });
  let child: any;
  await spawn(engine, { tool_use_id: 'warning-pick', parentModel: 'root', resume: false, tool_input: { prompt: 'inspect' } },
    async (input: any) => { child = input; return { agentId: 'child-1' }; });
  expect(child.model).toBe('sonnet');
});

for (const roleInput of [{ subagent_type: 'ug-smart-router:reviewer' }, { agent_type: 'reviewer' }]) {
  test(`a failed reviewer route uses the Python reviewer reason ${JSON.stringify(roleInput)}`, async () => {
    let hook: any;
    registerSubagentRouting(((event: string, ...args: any[]) => {
      if (event === 'tool.call') hook = args.at(-1);
    }) as any, { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any);
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' },
      env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
      routingEnabled: async () => true,
      settings: { read: async () => ({}) },
      process: { run: async () => ({ exitCode: 1, stdout: '', stderr: '' }) },
      clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
      ui: { invalidate() {}, log() {} },
    };
    const result = await hook(engine, { tool: 'Agent', tool_use_id: 'review-failure', prompt: 'inspect', ...roleInput },
      async () => ({ result: 'launched' }));
    expect(result.deny).toBe(incident.reviewer_reason);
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
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    routingEnabled: async () => true,
    settings: { read: async () => ({}) },
    process: { run: async () => ({ exitCode: 0, stdout: '', stderr: '' }) },
    clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  const result = await hook(engine, { tool: 'Agent', tool_use_id: 'reserve', prompt: 'inspect', model: 'sonnet' },
    async () => ({ result: 'launched' }));
  expect(result).toEqual({ result: 'launched' });
  expect(logs).toContain('Smart Router could not route this subagent; using its original settings.');
});

test('captured wave-one evidence contains six fallback notices', () => {
  expect(incident.wave_one_transcript.filter(row => row.text?.includes('using the original') || row.text?.includes('using its original')).length).toBe(6);
});

for (const picked of incident.wave_one_routes) {
  test(`revision-gated captured pick ${picked.selected_model} at ${picked.latency_s}s is denied after cutoff`, async () => {
    expect(picked.status).toBe(200);
    let hook: any;
    let now = 0;
    let launched = false;
    const logs: string[] = [];
    registerSubagentRouting(((event: string, ...args: any[]) => {
      if (event === 'tool.call') hook = args.at(-1);
    }) as any, { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any);
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' },
      env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
      routingEnabled: async () => true,
      settings: { read: async () => ({}) },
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
    let hook: any;
    const logs: string[] = [];
    const warning = 'Smart Router could not route subagent: router returned HTTP 503; using the original model';
    registerSubagentRouting(((event: string, ...args: any[]) => {
      if (event === 'tool.call') hook = args.at(-1);
    }) as any, { routeCommand: ['/bin/ug'], routingRevision: revision } as any);
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' },
      env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
      routingEnabled: async () => true,
      settings: { read: async () => ({}) },
      process: { run: async () => ({ exitCode: 0, stdout: '', stderr: warning }) },
      clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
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
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' },
      env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
      routingEnabled: async () => true,
      settings: { read: async () => ({}) },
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

test('gated 503 preserves the router warning before the denial notice', async () => {
  let hook: any;
  const logs: string[] = [];
  const warning = 'Smart Router could not route subagent: router returned HTTP 503; using the original model';
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    routingEnabled: async () => true,
    settings: { read: async () => ({}) },
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ deny: incident.reviewer_reason }), stderr: warning }) },
    clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  expect(await hook(engine, { tool: 'Agent', tool_use_id: 'gated-503', prompt: 'inspect', subagent_type: 'reviewer' },
    async () => ({ result: 'launched' }))).toEqual({ deny: incident.reviewer_reason });
  expect(logs).toEqual([warning, 'Smart Router could not route this subagent; the spawn was denied.']);
});

test('a plaintext description keeps an encrypted prompt eligible for failure denial', async () => {
  let hook: any;
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    routingEnabled: async () => true,
    settings: { read: async () => ({}) },
    process: { run: async () => ({ exitCode: 1, stdout: '', stderr: '' }) },
    clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const result = await hook(engine, { tool: 'Agent', tool_use_id: 'mixed', prompt: 'gAAAAAopaque', description: 'inspect' },
    async () => ({ result: 'launched' }));
  expect(typeof result.deny).toBe('string');
});

for (const [revision, denied] of [['subagent_orch_v0_router_policies_v3', false], [incident.fail_closed_revision, true]] as const) {
  test(`${revision} handles a stalled hook at the cutoff`, async () => {
    let hook: any;
    let release: (() => void) | undefined;
    const logs: string[] = [];
    registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
      { routeCommand: ['/bin/ug'], routingRevision: revision } as any);
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' },
      env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
      routingEnabled: async () => true,
      settings: { read: async () => ({}) },
      process: { run: () => new Promise(() => {}) },
      clock: { now: () => 0, after: (_ms: number, fire: () => void) => { release = fire; return { cancel() {} }; }, every: () => ({ cancel() {} }) },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const call = hook(engine, { tool: 'Agent', tool_use_id: revision, prompt: 'inspect' }, async () => ({ result: 'launched' }));
    await new Promise(resolve => setTimeout(resolve, 0));
    release!();
    const result = await call;
    if (denied) {
      expect(typeof result.deny).toBe('string');
      expect(logs).toEqual(['Smart Router could not route this subagent; the spawn was denied.']);
    } else {
      expect(result).toEqual({ result: 'launched' });
      expect(logs).toEqual(['Smart Router could not route this subagent; using its original settings.']);
    }
  });
}

test('gated late empty output keeps the original spawn', async () => {
  let hook: any;
  let now = 0;
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    routingEnabled: async () => true,
    settings: { read: async () => ({}) },
    process: { run: async () => { now = 10500; return { exitCode: 0, stdout: '', stderr: '' }; } },
    clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  expect(await hook(engine, { tool: 'Agent', tool_use_id: 'gated-empty', prompt: 'inspect' },
    async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
});

test('native launch options enable revision-gated denial', {
  options: { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision },
}, async ($, on) => {
  mock.clock(on);
  let launched = false;
  const warning = 'Smart Router could not route subagent: router returned HTTP 503; using the original model';
  on('session.id', () => ({ value: 's1' }));
  on('session.model', () => ({ value: 'root' }));
  on('env.get', (_$, e) => ({ value: e.name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined }));
  on('settings.read', () => ({ value: {} }));
  on('process.run', () => ({ value: { exitCode: 0, stdout: '', stderr: warning } }));
  on('ui.log', () => ({ value: undefined }));
  on('tool.call', () => { launched = true; return { result: 'launched' }; });
  const result = await $.tool.call({ tool: 'Agent', tool_use_id: 'native-revision', prompt: 'inspect', subagent_type: 'reviewer' });
  expect(result).toEqual({ deny: incident.reviewer_reason });
  expect(launched).toBe(false);
});

test('gated marker-reserve empty answer denies the spawn', async () => {
  let hook: any;
  let now = 0;
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any, undefined,
    async () => { now = 8000; });
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    routingEnabled: async () => true,
    settings: { read: async () => ({}) },
    process: { run: async () => ({ exitCode: 0, stdout: '', stderr: '' }) },
    clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const result = await hook(engine, { tool: 'Agent', tool_use_id: 'reserve-gated', prompt: 'inspect' },
    async () => ({ result: 'launched' }));
  expect(result.deny).toBe(incident.router_reason);
});

test('an on-time pick survives the cutoff while its brief is read', async () => {
  let hook: any;
  let spawn: any;
  let now = 0;
  registerSubagentRouting(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
    if (event === 'agent.spawn') spawn = args.at(-1);
  }) as any, { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    routingEnabled: async () => true,
    settings: { read: async () => ({}) },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : name === 'UCODE_SESSION_ENV_FILE' ? '/tmp/session.env' : undefined },
    fs: { read: async () => { now = 10500; return 'another task'; } },
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '', prompt: 'task\n\nParent note: inspect' }), stderr: '' }) },
    clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const result = await hook(engine, { tool: 'Agent', tool_use_id: 'slow-brief', prompt: 'inspect' },
    async () => ({ result: 'launched' }));
  expect(result).toEqual({ result: 'launched' });
  let child: any;
  await spawn(engine, { tool_use_id: 'slow-brief', parentModel: 'root', resume: false, tool_input: { prompt: 'inspect' } },
    async (input: any) => { child = input; return { agentId: 'child-1' }; });
  expect(child.model).toBe('sonnet');
});

test('streamed post-pick read failure persists a denial', async () => {
  let hook: any;
  let launched = false;
  const logs: string[] = [];
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    routingEnabled: async () => true,
    settings: { read: async () => ({}) },
    readTask: async () => { throw new Error('task read failed'); },
    reviewableSpawn: async () => true,
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '', prompt: 'task\n\nParent note: inspect' }), stderr: '' }) },
    clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  async function* source() {
    yield { kind: 'tool', index: 0, id: 'stream-read-fail', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify({ prompt: 'inspect' }) };
    yield { kind: 'stop' };
  }
  for await (const _chunk of routeAgentStream(engine, {}, source())) { /* drain */ }
  const result = await hook(engine, { tool: 'Agent', tool_use_id: 'stream-read-fail', prompt: 'inspect' },
    async () => { launched = true; return { result: 'launched' }; });
  expect(result.deny).toBe(incident.router_reason);
  expect(launched).toBe(false);
  expect(logs).toContain('Smart Router could not route this subagent; the spawn was denied.');
});

test('native revision and denial reasons match Python constants', () => {
  expect(routingModule.FAIL_CLOSED_REVISION).toBe(incident.fail_closed_revision);
  expect(routingModule.ROUTER_SPAWN_FAILURE_REASON).toBe(incident.router_reason);
  expect(routingModule.REVIEW_ROUTER_FAILURE_REASON).toBe(incident.reviewer_reason);
  expect(routingModule.EMPTY_CATALOG_SKIP).toBe(incident.empty_catalog_skip);
});

test('a gated pick without a tool id is denied rather than lost', async () => {
  let hook: any;
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    routingEnabled: async () => true,
    settings: { read: async () => ({}) },
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }), stderr: '' }) },
    clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const result = await hook(engine, { tool: 'Agent', prompt: 'inspect' }, async () => ({ result: 'launched' }));
  expect(result.deny).toBe(incident.router_reason);
});

test('gated empty-catalog marker keeps the spawn at marker reserve', async () => {
  let hook: any;
  let now = 0;
  registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
    { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any, undefined,
    async () => { now = 8000; });
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    routingEnabled: async () => true,
    settings: { read: async () => ({}) },
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ routing_skip: incident.empty_catalog_skip }), stderr: '' }) },
    clock: { now: () => now, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  expect(await hook(engine, { tool: 'Agent', tool_use_id: 'empty-catalog', prompt: 'inspect' },
    async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
});

for (const kind of ['helper-failure', 'late-pick'] as const) {
  test(`gated ${kind} keeps the original spawn while routing is off`, async () => {
    let hook: any;
    let now = 0;
    const logs: string[] = [];
    registerSubagentRouting(((event: string, ...args: any[]) => { if (event === 'tool.call') hook = args.at(-1); }) as any,
      { routeCommand: ['/bin/ug'], routingRevision: incident.fail_closed_revision } as any);
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' },
      env: { get: async () => '0' },
      settings: { read: async () => ({}) },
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
