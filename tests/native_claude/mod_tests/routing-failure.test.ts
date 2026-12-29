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
  const call = hook(engine, { tool: 'Agent', tool_use_id: 'stalled-controls', prompt: 'inspect' }, async () => ({ result: 'launched' }));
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
