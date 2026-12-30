import { expect, mock, test } from 'claude-code/testing';
import { registerSubagentRouting, routeAgentStream } from '../hooks/subagent-routing.ts';
import * as routingModule from '../hooks/subagent-routing.ts';
import * as registerModule from '../hooks/register.ts';
import { readControls } from '../hooks/routing-state.ts';
import { incident } from './routing-failure-fixture.ts';

// A routed session always has a controls file; without one the gate falls back.
const baseEngine = () => ({
  session: { id: async () => 's1', model: async () => 'root' },
  env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1'
    : name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : undefined },
  fs: { read: async () => '{}', exists: async () => true },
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

test('an unguarded pick without a tool_use_id is not applied', async () => {
  const hook = toolHook('');
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }), stderr: '' }) },
  };
  expect(await hook(engine, { tool: 'Agent', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
  let child: any;
  await hook.spawn(engine, { parentModel: 'root', resume: false, tool_input: { prompt: 'inspect' } },
    async (input: any) => { child = input; return { agentId: 'child-1' }; });
  expect(child.model).not.toBe('sonnet');
});

test('a verified parallel route card attaches to only one reply', async () => {
  // Exercise reply renders at each microtask boundary while the first route settles.
  for (let delay = 0; delay < 80; delay++) {
    let hook: any, render: any;
    registerSubagentRouting(((event: string, ...args: any[]) => {
      if (event === 'tool.call') hook = args.at(-1);
      if (event === 'ui.render' && args[0]?.component === 'AssistantMessage') render = args.at(-1);
    }) as any, { routeCommand: ['/bin/ug'], routingRevision: routingModule.FAIL_CLOSED_REVISION } as any,
    undefined, undefined, registerModule.readSessionControls);
    const releases = new Map<string, () => void>();
    let bothStarted = () => {};
    const ready = new Promise<void>(resolve => { bothStarted = resolve; });
    const engine = { ...baseEngine(),
      process: { run: async (_command: any, { stdin }: any) => {
        const { tool_use_id } = JSON.parse(stdin);
        await new Promise<void>(resolve => { releases.set(tool_use_id, resolve); if (releases.size === 2) bothStarted(); });
        return { exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '', gate_verified: true }), stderr: '' };
      } },
      ui: { ...baseEngine().ui, resolve: () => ({ Box: (props: any) => props, Text: (props: any) => props }) },
    };
    const first = hook(engine, { tool: 'Agent', tool_use_id: 'gap-a', prompt: 'first-task' }, async () => ({ result: 'launched' }));
    const second = hook(engine, { tool: 'Agent', tool_use_id: 'gap-b', prompt: 'second-task' }, async () => ({ result: 'launched' }));
    await ready;
    releases.get('gap-a')!();
    for (let step = 0; step < delay; step++) await Promise.resolve();
    const firstReply = await render(engine, { requestId: 'reply-one' }, async () => ({ text: 'reply' }));
    await first;
    releases.get('gap-b')!();
    await second;
    const nextReply = await render(engine, { requestId: 'reply-two' }, async () => ({ text: 'reply' }));
    const count = Number(JSON.stringify(firstReply).includes('first-task')) + Number(JSON.stringify(nextReply).includes('first-task'));
    if (count !== 1) throw new Error(`first-task appeared on ${count} replies after ${delay} microtasks`);
    expect(JSON.stringify(nextReply)).toContain('second-task');
  }
});

test('a refusal without a tool_use_id is denied without the fallback log', async () => {
  const logs: string[] = [];
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ deny: 'refused' }), stderr: '' }) },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  expect((await toolHook()(engine, { tool: 'Agent', prompt: 'inspect' }, async () => ({ result: 'launched' }))).deny).toBe('refused');
  expect(logs.some(text => text.includes(routingModule.FALLBACK_LOG) || text.includes(routingModule.DENIED_LOG))).toBe(false);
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
    process: { run: async () => { reads = 0; return { ...PICK, stdout: JSON.stringify({ model: 'sonnet', rationale: '', gate_verified: true, ...(during === 'readTask' ? { prompt: 'brief' } : {}) }) }; } },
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
      env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : name === 'UCODE_SESSION_CONTROLS_DIR' ? (state === 'unreadable' || state === 'missing' ? '/session/controls' : undefined) : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' && state !== 'on' ? '1' : '0' },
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
    if (state === 'unreadable') expect(guarded).toBe(false);
    expect(logs.some(text => text.includes(state === 'on' || state === 'missing' ? routingModule.DENIED_LOG : routingModule.FALLBACK_LOG))).toBe(true);
  });
}
for (const inherited of ['', 'true']) test(`inherited V2 ${JSON.stringify(inherited)} leaves the gate unknown`, async () => {
  let guarded: unknown;
  const engine = { ...baseEngine(),
    env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json'
      : name === 'ENABLE_SMART_ROUTING_V2' ? inherited : undefined },
    fs: { read: async () => JSON.stringify({ ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1' }), exists: async () => true },
    process: { run: async (_command: unknown, init: { stdin: string }) => {
      guarded = JSON.parse(init.stdin)._guarded;
      return { exitCode: 0, stdout: '', stderr: 'Smart Router could not route subagent: router returned HTTP 503; using the original model' };
    } },
  };
  expect(await routingModule.routeIo(engine, registerModule.readSessionControls).sessionRoutingEnabled()).toBeUndefined();
  expect(await toolHook()(engine, { tool: 'Agent', tool_use_id: `inherited-${inherited}`, prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
  expect(guarded).toBe(false);
});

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

test('a failed controls read leaves the spawn unguarded and drops a gated deny', async () => {
  let sent: any;
  const engine = lockedEngine(async (_command, { stdin }) => {
    sent = JSON.parse(stdin);
    return { exitCode: 0, stdout: JSON.stringify({ deny: incident.router_reason, fail_closed: true }), stderr: '' };
  });
  expect(await toolHook()(engine, { tool: 'Agent', tool_use_id: 'transient', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
  expect(sent._guarded).toBe(false);
});

test('an agent-view session whose id names no controls file is unknown, not the launch ON', async () => {
  const engine = { ...baseEngine(),
    session: { id: async () => '../escape', model: async () => 'root' },
    env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json'
      : name === 'UCODE_SESSION_CONTROLS_DIR' ? '/session/controls' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    fs: { read: async () => '{}', exists: async () => true },
    // The hook denies whenever the mod does not say the spawn is unguarded.
    process: { run: async (_command: unknown, init: { stdin: string }) => ({ exitCode: 0,
      stdout: JSON.parse(init.stdin)._guarded === false ? '' : JSON.stringify({ deny: incident.router_reason, fail_closed: true }), stderr: '' }) },
  };
  expect(await toolHook(routingModule.FAIL_CLOSED_REVISION, registerModule.readSessionControls)(engine,
    { tool: 'Agent', tool_use_id: 'unresolvable-session', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
});
test('an unmarked reviewer refusal is kept when the controls are unreadable', async () => {
  const engine = lockedEngine(async () => ({ exitCode: 0, stdout: JSON.stringify({ deny: incident.reviewer_reason }), stderr: '' }));
  expect(await toolHook()(engine, { tool: 'Agent', tool_use_id: 'reviewer-refusal', subagent_type: 'ug-smart-router:reviewer', prompt: 'inspect' },
    async () => ({ result: 'launched' }))).toEqual({ deny: incident.reviewer_reason });
});

test('an empty reply and a stripped gated deny take main fallback', async () => {
  const warning = 'Smart Router could not route subagent: router returned HTTP 503; using the original model';
  const run = async (revision: string, stdout: string, locked = true) => {
    const logs: string[] = [], reply = async () => ({ exitCode: 0, stdout, stderr: warning });
    const engine = { ...(locked ? lockedEngine(reply) : { ...baseEngine(), process: { run: reply } }),
      ui: { invalidate() {}, log: (text: string) => logs.push(text) } };
    const result = await toolHook(revision)(engine, { tool: 'Agent', tool_use_id: `strip-${revision}`, prompt: 'inspect' }, async () => ({ result: 'launched' }));
    return { result, logs };
  };
  const main = await run('', '');
  const gated = await run(routingModule.FAIL_CLOSED_REVISION, JSON.stringify({ deny: incident.router_reason, fail_closed: true }));
  expect(gated).toEqual(main);
  expect(await run(routingModule.FAIL_CLOSED_REVISION, '', false)).toEqual(main);
  expect(main.result).toEqual({ result: 'launched' });
  expect(main.logs.some(text => text.includes(warning))).toBe(true);
  expect(main.logs.some(text => text.includes(routingModule.FALLBACK_LOG) || text.includes(routingModule.DENIED_LOG))).toBe(false);
});

for (const path of ['tool', 'stream'] as const) for (const state of ['launch_missing', 'unresolvable', 'invalid_flag', 'stalled'] as const) {
  test(`unknown controls (${state}) never deny the ${path} spawn`, async () => {
    const logs: string[] = [];
    // An inherited V2 ON would hide a malformed SUBAGENT_ONLY value that the controls file sets.
    const env: Record<string, string | undefined> = { ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1' };
    if (state === 'invalid_flag') env.ENABLE_SMART_ROUTING_V2 = '1';
    if (state !== 'unresolvable') env.UCODE_SESSION_ENV_FILE = '/session/env.json';
    const hook = toolHook(routingModule.FAIL_CLOSED_REVISION, registerModule.readSessionControls);
    const engine = { ...baseEngine(),
      env: { get: async (name: string) => env[name] },
      fs: { read: (name: string) => state === 'stalled' ? new Promise<string>(() => {})
        : state === 'invalid_flag' ? Promise.resolve('{"ENABLE_SMART_ROUTING_SUBAGENT_ONLY":"not-a-boolean"}')
          : Promise.reject(Object.assign(new Error('absent'), { code: 'ENOENT' })), exists: async () => false },
      // The hook denies whenever the mod does not say the spawn is unguarded.
      process: { run: async (_command: unknown, init: { stdin: string }) => ({ exitCode: 0,
        stdout: JSON.parse(init.stdin)._guarded === false ? '' : JSON.stringify({ deny: incident.router_reason, fail_closed: true }), stderr: '' }) },
      clock: { now: () => 0, every: () => ({ cancel() {} }), after: (ms: number, fire: () => void) => {
        if (ms === routingModule.SPAWN_ROUTE_BUDGET_MS) setTimeout(fire, 0);
        return { cancel() {} };
      } },
      ui: { invalidate() {}, log: (text: string) => logs.push(text) },
    };
    const input = { tool: 'Agent', tool_use_id: `unknown-${path}-${state}`, prompt: 'inspect' };
    if (path === 'stream') {
      const io = { ...registerModule.streamRouteIo(engine), reviewableSpawn: async () => true };
      async function* source() {
        yield { kind: 'tool', index: 0, id: input.tool_use_id, name: 'Agent' };
        yield { kind: 'input', index: 0, json: JSON.stringify({ prompt: input.prompt }) };
        yield { kind: 'stop' };
      }
      for await (const _chunk of routeAgentStream(io, {}, source())) { /* the rewrite only reads the stream */ }
    }
    expect(await hook(engine, input, async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
    expect(logs.some(text => text.includes(routingModule.DENIED_LOG))).toBe(false);
  });
}

test('revision off propagates a failed initial redraw without the fallback log', async () => {
  const logs: string[] = [];
  const engine = { ...baseEngine(), ui: { invalidate() { throw new Error('redraw failed'); }, log: (text: string) => logs.push(text) } };
  await expect(toolHook('')(engine, { tool: 'Agent', tool_use_id: 'off-redraw', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .rejects.toThrow('redraw failed');
  expect(logs.some(text => text.includes(routingModule.FALLBACK_LOG))).toBe(false);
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
const parityPick = (hookGuards: boolean) => hookGuards ? { ...PICK, stdout: JSON.stringify({ model: 'sonnet', rationale: '', gate_verified: true }) } : PICK;
const parityReplies: Record<string, [number, (hookGuards: boolean) => typeof PICK]> = {
  pick_on_time: [0, parityPick], pick_late: [1, parityPick], pick_just_in_time: [-1, parityPick],
  timeout: [0, () => { throw new Error('hook timed out'); }],
  // A guarded router failure reaches the mod as the hook's gated denial, marker included.
  http_503: [0, hookGuards => ({ exitCode: 0, stdout: hookGuards ? JSON.stringify({ deny: incident.router_reason, fail_closed: true }) : '', stderr: 'Smart Router could not route subagent: router returned HTTP 503; using the original model' })],
  empty_reply: [0, hookGuards => ({ exitCode: 0, stdout: hookGuards ? JSON.stringify({ deny: incident.router_reason, fail_closed: true }) : '{}', stderr: '' })],
  no_pick_no_reason: [0, hookGuards => ({ exitCode: 0, stdout: hookGuards ? JSON.stringify({ deny: incident.router_reason, fail_closed: true }) : '', stderr: '' })],
  explicit_model: [0, () => ({ exitCode: 0, stdout: JSON.stringify({ routing_skip: 'explicit_model' }), stderr: '' })],
};
const parityReads: Record<string, () => string | Promise<string>> = { on: () => '{}', file_unreadable: () => '{not json', read_stalls: () => new Promise<string>(() => {}),
  off: () => JSON.stringify({ ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' }) };
test('parity replies cover every outcome', () => { expect(Object.keys(parityReplies).sort()).toEqual(Object.keys(incident.parity.outcomes).sort()); });
for (const [state, kind] of Object.entries(incident.parity.states) as [string, string][]) {
  for (const [outcome, expected] of Object.entries(incident.parity.outcomes).filter(([outcome]) => !incident.parity.mod_read_fails.includes(state) || outcome === 'http_503') as [string, any][]) for (const withId of [true, false]) {
    test(`parity ${state} x ${outcome}${withId ? '' : ' without a tool_use_id'}`, async () => {
      let now = 0, stalled = false;
      const logs: string[] = [];
      const hook = toolHook();
      const [offset, reply] = parityReplies[outcome];
      const engine = { ...baseEngine(),
        env: { get: async (name: string) => name === 'UCODE_SESSION_ENV_FILE' ? '/session/env.json' : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
        fs: { read: async () => state in incident.parity.wrong_shapes ? JSON.stringify(incident.parity.wrong_shapes[state])
          : parityReads[state]?.() ?? Promise.reject(new Error('EISDIR: illegal operation on a directory')),
        exists: async () => state !== 'file_missing' },
        process: { run: async (_command: any, { stdin }: any) => {
          if (offset) now = routingModule.SPAWN_ROUTE_BUDGET_MS + offset;
          const sent = JSON.parse(stdin), hookGuards = sent._guarded === true;
          return state === 'off' ? { ...PICK, stdout: '' } : reply(hookGuards);
        } },
        clock: { now: () => now, every: () => ({ cancel() {} }), after: (_ms: number, fire: () => void) => { // The spawn's cutoff, its first timer, overtakes a stalled read.
          if (state === 'read_stalls' && !stalled) { stalled = true; setTimeout(fire, 0); }
          return { cancel() {} };
        } },
        ui: { invalidate() {}, log: (text: string) => logs.push(text) },
      };
      const input: any = { tool: 'Agent', prompt: 'inspect', ...(outcome === 'explicit_model' ? { model: 'haiku' } : {}) };
      if (withId) input.tool_use_id = `parity-${state}-${outcome}`;
      const result = await hook(engine, input, async () => ({ result: 'launched' }));
      let child: any = {};
      if (!result.deny) await hook.spawn(engine, { tool_use_id: input.tool_use_id, parentModel: 'root', resume: false, tool_input: { prompt: 'inspect' } },
        async (spawned: any) => { child = spawned; return { agentId: 'child' }; });
      const decision = result.deny ? 'deny' : child.model === 'sonnet' ? 'apply' : 'keep';
      expect(decision).toBe(!withId && expected[kind] === 'apply' ? incident.parity.unrecordable_pick[kind] : expected[kind]);
      if (state === 'on' && outcome === 'pick_late') expect(logs.some(text => text.includes(routingModule.DENIED_LOG))).toBe(true);
    });
  }
}

test('a rejected brief read for an unmarked guarded pick keeps the spawn', async () => {
  let cancelled = false;
  const logs: string[] = [], hook = toolHook();
  const engine = { ...baseEngine(),
    process: { run: async () => ({ ...PICK, stdout: JSON.stringify({ model: 'sonnet', rationale: '', prompt: 'brief' }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }), after: (ms: number) => ({ cancel() { if (ms === routingModule.SPAWN_ROUTE_BUDGET_MS) cancelled = true; } }) },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  const io = { ...registerModule.streamRouteIo(engine), reviewableSpawn: async () => true, readTask: async () => { throw new Error('read failed'); } };
  async function* source() {
    yield { kind: 'tool', index: 0, id: 'reject-brief', name: 'Agent' };
    yield { kind: 'input', index: 0, json: JSON.stringify({ prompt: 'inspect' }) };
    yield { kind: 'stop' };
  }
  for await (const _chunk of routeAgentStream(io, {}, source())) { /* consume the original spawn */ }
  expect(cancelled).toBe(true);
  expect(logs.some(text => text.includes(routingModule.FALLBACK_LOG))).toBe(true);
  expect(await hook(engine, { tool: 'Agent', tool_use_id: 'reject-brief', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
});

test('a stalled brief read for an unmarked guarded pick releases the spawn', async () => {
  let fire = () => {};
  const logs: string[] = [];
  const engine = { ...baseEngine(),
    fs: { read: (path: string) => path.includes('orchestrator-task-')
      ? (setTimeout(fire, 0), new Promise<string>(() => {})) : Promise.resolve('{}'), exists: async () => true },
    process: { run: async () => ({ ...PICK, stdout: JSON.stringify({ model: 'sonnet', rationale: '', prompt: 'brief' }) }) },
    clock: { now: () => 0, every: () => ({ cancel() {} }), after: (ms: number, tick: () => void) => { if (ms === routingModule.SPAWN_ROUTE_BUDGET_MS) fire = tick; return { cancel() {} }; } },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  const call = toolHook()(engine, { tool: 'Agent', tool_use_id: 'unmarked-stalled-brief', prompt: 'inspect' }, async () => ({ result: 'launched' }));
  expect(await Promise.race([call, new Promise(resolve => setTimeout(() => resolve('not released'), 1000))])).toEqual({ result: 'launched' });
  expect(logs.some(text => text.includes(routingModule.FALLBACK_LOG))).toBe(true);
  expect(logs.some(text => text.includes(routingModule.DENIED_LOG))).toBe(false);
});

test('an unmarked guarded pick logs fallback when the cutoff passes after the brief read', async () => {
  let fire = () => {}, readTask = false;
  const logs: string[] = [];
  const engine = { ...baseEngine(),
    fs: { read: async (path: string) => { if (path.includes('orchestrator-task-')) { readTask = true; return 'inspect'; } return '{}'; }, exists: async () => true },
    process: { run: async () => ({ ...PICK, stdout: JSON.stringify({ model: 'sonnet', rationale: '', prompt: 'brief' }) }) },
    clock: { now: () => { if (readTask) { readTask = false; fire(); } return 0; }, every: () => ({ cancel() {} }), after: (ms: number, tick: () => void) => { if (ms === routingModule.SPAWN_ROUTE_BUDGET_MS) fire = tick; return { cancel() {} }; } },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  expect(await toolHook()(engine, { tool: 'Agent', tool_use_id: 'after-brief-cutoff', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
  expect(logs.some(text => text.includes(routingModule.FALLBACK_LOG))).toBe(true);
  expect(logs.some(text => text.includes(routingModule.DENIED_LOG))).toBe(false);
});

test('an unmarked late pick falls back when Python could not verify the revision', async () => {
  let now = 0;
  const engine = { ...baseEngine(),
    process: { run: async () => { now = routingModule.SPAWN_ROUTE_BUDGET_MS + 1; return PICK; } },
    clock: { now: () => now, every: () => ({ cancel() {} }), after: () => ({ cancel() {} }) },
  };
  expect(await toolHook()(engine, { tool: 'Agent', tool_use_id: 'late-unverified', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
});

test('a verified mod whose hook answers empty keeps the spawn: the hook never routed', async () => {
  // The hook's controls read saw OFF after the mod's ON: it returns nothing, and no router failure is reported.
  const logs: string[] = [];
  const engine = { ...baseEngine(),
    process: { run: async () => ({ exitCode: 0, stdout: '', stderr: '' }) },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  expect(await toolHook()(engine, { tool: 'Agent', tool_use_id: 'verified-off', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ result: 'launched' });
  expect(logs.some(text => text.includes(routingModule.DENIED_LOG))).toBe(false);
});

test('a stalled guarded hook at the cutoff denies the spawn', async () => {
  let fire = () => {};
  const logs: string[] = [];
  const engine = { ...baseEngine(),
    clock: { now: () => 0, every: () => ({ cancel() {} }), after: (ms: number, tick: () => void) => { if (ms === routingModule.SPAWN_ROUTE_BUDGET_MS) fire = tick; return { cancel() {} }; } },
    process: { run: () => { setTimeout(fire, 0); return new Promise<never>(() => {}); } },
    ui: { invalidate() {}, log: (text: string) => logs.push(text) },
  };
  expect(await toolHook()(engine, { tool: 'Agent', tool_use_id: 'stalled-guard', prompt: 'inspect' }, async () => ({ result: 'launched' })))
    .toEqual({ deny: incident.router_reason });
  expect(logs.some(text => text.includes(routingModule.DENIED_LOG))).toBe(true);
});
