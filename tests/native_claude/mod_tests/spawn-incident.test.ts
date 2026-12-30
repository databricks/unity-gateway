import { expect, test } from 'claude-code/testing';
import { isForkOrResume, registerSubagentRouting, routeAgentStream, routedSpawnEffort } from '../hooks/subagent-routing.ts';
import { forkResumeCases, incident, nestedSpawnDenial, refusals } from './spawn-incident-fixture.ts';

// Incident-shaped, redacted from the pr_review_30000281 transcript (agent and tool_use IDs kept).

function inputForShape(shape: 'fork' | 'resume') {
  return shape === 'fork' ? { subagent_type: 'fork' } : { subagent_type: 'general-purpose', resume: 'prior-child' };
}

function routingHarness(run: (_command: unknown, init: { stdin: string }) => Promise<{ exitCode: number; stdout: string; stderr: string }>) {
  let hook: any;
  const handlers: Record<string, any> = {};
  registerSubagentRouting(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
    if (event === 'agent.spawn') handlers.spawn = args.at(-1);
    if (event === 'ui.render' && args[0]?.component === 'ToolUse') handlers.toolUse = args.at(-1);
  }) as any, { routeCommand: ['/bin/ug'] } as any);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    settings: { read: async () => ({}) },
    process: { run },
    clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  return { hook, engine, handlers };
}

for (const row of forkResumeCases) {
  test(`fork/resume predicate handles ${row.name}`, async () => {
    expect(isForkOrResume(row.input)).toBe(row.expected);
  });
}

for (const shape of ['fork', 'resume'] as const) {
  test(`tool.call skips root ${shape} at the router`, async () => {
    let requests = 0;
    const { hook, engine } = routingHarness(async () => {
      requests++;
      return { exitCode: 0, stdout: JSON.stringify({ deny: 'unexpected' }), stderr: '' };
    });
    const input = { tool: 'Agent', tool_use_id: `root-${shape}`, prompt: 'inspect', ...inputForShape(shape) };
    const result = await hook(engine, input, async () => ({ result: 'launched' }));
    expect(requests).toBe(0);
    expect(result).toEqual({ result: 'launched' });
  });
}

for (const shape of ['fork', 'resume'] as const) {
  for (const nested of [false, true]) {
    test(`stream keeps a ${nested ? 'nested' : 'root'} ${shape} input and model unchanged`, async () => {
      let requests = 0;
      const { engine } = routingHarness(async (_, init) => {
        requests++;
        expect(JSON.parse(init.stdin).agent_id).toBe(incident.agent_id);
        return { exitCode: 0, stdout: JSON.stringify({ model: 'other-model', rationale: 'picked' }), stderr: '' };
      });
      const input = { prompt: 'inspect', description: 'Inspect', ...(nested ? {} : { model: 'inherited-model' }),
        ...inputForShape(shape) };
      async function* source() {
        yield { kind: 'tool', index: 0, id: `stream-${shape}-${nested}`, name: 'Agent' };
        yield { kind: 'input', index: 0, json: JSON.stringify(input) };
        yield { kind: 'stop' };
      }
      const chunks: any[] = [];
      for await (const chunk of routeAgentStream({ ...engine, reviewableSpawn: async () => true },
        nested ? { agentId: incident.agent_id } : {}, source())) chunks.push(chunk);
      expect(requests).toBe(nested ? 1 : 0);
      const received = JSON.parse(chunks.find(chunk => chunk.kind === 'input').json);
      expect(received).toEqual(input);
      if (!nested) expect(received.model).toBe('inherited-model');
    });
  }
}

for (const shape of ['fork', 'resume'] as const) {
  for (const nested of [false, true]) {
    test(`agent.spawn keeps a ${nested ? 'nested' : 'root'} ${shape} model despite a recorded route`, async ($, on) => {
      on('session.id', () => ({ value: 's1' }));
      on('session.model', () => ({ value: 'root' }));
      on('env.get', () => ({ value: undefined }));
      on('process.run', () => ({ value: { exitCode: 0, stderr: '',
        stdout: JSON.stringify({ model: 'other-model', rationale: 'picked' }) } }));
      on('tool.call', () => ({ result: 'launched' }));
      let received: any;
      on('agent.spawn', (_, e) => { received = e; return { agentId: 'new-child', model: e.model ?? e.parentModel }; });
      const id = `recorded-${shape}-${nested}`;
      await $.tool.call({ tool: 'Agent', tool_use_id: id, ...(nested ? { agentId: incident.agent_id } : {}),
        subagent_type: 'general-purpose', prompt: 'inspect' });
      const common = { tool_use_id: id, prompt: 'inspect', description: 'Inspect', parentModel: 'parent-model',
        ...(nested ? { parentAgentId: incident.agent_id } : {}),
        provider: { plugin: 'engine', tier: 'core' as const }, background: false,
        permissionMode: 'default' as const, cwd: '/workspace' };
      await $.agent.spawn({ ...common, subagentType: 'general-purpose', fork: false });
      expect(received.model).toBe('other-model');
      await $.agent.spawn({ ...common, subagentType: shape === 'fork' ? 'fork' : 'general-purpose',
        fork: shape === 'fork', ...(shape === 'resume' ? { resume: { agentId: 'prior-child' } } : {}) });
      expect(received.model).toBeUndefined();
      expect(received.parentModel).toBe('parent-model');
      if (shape === 'resume') expect(received.resume).toEqual({ agentId: 'prior-child' });
    });
  }
}

for (const nested of [false, true]) {
  for (const shape of ['object', 'string', 'empty-object'] as const) {
    test(`agent.spawn forwards ${nested ? 'nested' : 'root'} resume ${shape} without a model rewrite`, async () => {
      const { hook, engine, handlers } = routingHarness(async () => ({ exitCode: 0, stderr: '',
        stdout: JSON.stringify({ model: 'other-model', rationale: 'picked' }) }));
      const id = `resume-${shape}-${nested}`;
      await hook(engine, { tool: 'Agent', tool_use_id: id, ...(nested ? { agentId: incident.agent_id } : {}),
        subagent_type: 'general-purpose', prompt: 'inspect' }, async () => ({ result: 'ready' }));
      expect(routedSpawnEffort('s1', id)).toEqual({ kind: 'none' });
      const resume = shape === 'object' ? { agentId: 'prior-child' } : shape === 'string' ? 'prior-child' : {};
      let received: any;
      await handlers.spawn(engine, { tool_use_id: id, ...(nested ? { parentAgentId: incident.agent_id } : {}),
        parentModel: 'parent-model', subagentType: 'general-purpose', fork: false, resume },
        async (event: any) => { received = event; return { agentId: 'prior-child', model: 'parent-model' }; });
      expect(received.model).toBeUndefined();
      expect(received.resume).toEqual(resume);
    });
  }
}

for (const shape of ['fork', 'resume'] as const) {
  test(`nested ${shape} ignores a routed pick and unattached brief`, async () => {
    const { hook, engine, handlers } = routingHarness(async () => ({ exitCode: 0, stderr: '',
      stdout: JSON.stringify({ model: 'other-model', rationale: 'picked', prompt: 'Parent task\n\nParent note: inspect' }) }));
    const id = `nested-pick-${shape}`;
    const input = { prompt: 'inspect', description: 'Inspect',
      ...inputForShape(shape) };
    async function* source() {
      yield { kind: 'tool', index: 0, id, name: 'Agent' };
      yield { kind: 'input', index: 0, json: JSON.stringify(input) };
      yield { kind: 'stop' };
    }
    for await (const _chunk of routeAgentStream({ ...engine, readTask: async () => 'Parent task',
      reviewableSpawn: async () => true }, { agentId: incident.agent_id }, source())) { /* consume */ }
    const leaf = { type: 'Text', children: ['original'] };
    const uiEngine = { ...engine, ui: { ...engine.ui, resolve: () => ({
      Box: (props: any) => ({ type: 'Box', ...props }), Text: (props: any) => ({ type: 'Text', ...props }),
    }) } };
    const row = { requestId: id, props: { tool: 'Agent', input } };
    const view = await handlers.toolUse(uiEngine, row, async () => leaf);
    let spawned: any;
    const result = await hook(engine, { tool: 'Agent', tool_use_id: id, agentId: incident.agent_id, ...input }, async () => {
      await handlers.spawn(engine, { tool_use_id: id, parentAgentId: incident.agent_id, parentModel: 'parent-model',
        subagentType: shape === 'fork' ? 'fork' : 'general-purpose', fork: shape === 'fork',
        ...(shape === 'resume' ? { resume: { agentId: 'prior-child' } } : {}) },
        async (event: any) => { spawned = event; return { agentId: 'child', model: 'parent-model' }; });
      return { result: 'launched' };
    });
    expect(result).toEqual({ result: 'launched' });
    expect(routedSpawnEffort('s1', id)).toEqual({ kind: 'unknown' });
    expect(spawned.model).toBeUndefined();
    expect(spawned.parentModel).toBe('parent-model');
    expect(view).toEqual(leaf);
  });
}

for (const shape of ['fork', 'resume'] as const) {
  for (const lowBudget of [false, true]) {
    test(`nested ${shape} treats an empty object as a silent pass-through (${lowBudget ? 'marker' : 'normal'} budget)`, async () => {
      const logs: string[] = [];
      const { hook, engine } = routingHarness(async () => ({ exitCode: 0, stdout: '{}', stderr: '' }));
      let now = 0;
      engine.clock.now = () => now;
      if (lowBudget) engine.settings.read = async () => { now = 8200; return {}; };
      engine.ui.log = (text: string) => { logs.push(text); };
      const input = { tool: 'Agent', tool_use_id: `empty-${shape}-${lowBudget}`, agentId: incident.agent_id,
        prompt: 'inspect', ...inputForShape(shape) };
      expect(await hook(engine, input, async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
      expect(logs).toEqual([]);
    });
  }

  for (const response of ['empty', 'invalid'] as const) {
    test(`nested ${shape} keeps its inherited model on ${response} output`, async () => {
      const logs: string[] = [];
      const { hook, engine, handlers } = routingHarness(async () => ({ exitCode: 0,
        stdout: response === 'empty' ? '' : '{invalid', stderr: '' }));
      engine.ui.log = (text: string) => { logs.push(text); };
      const id = `${response}-${shape}`;
      const input = { tool: 'Agent', tool_use_id: id, agentId: incident.agent_id, prompt: 'inspect',
        ...inputForShape(shape) };
      let spawned: any;
      const result = await hook(engine, input, async () => {
        await handlers.spawn(engine, { tool_use_id: id, parentAgentId: incident.agent_id, parentModel: 'parent-model',
          subagentType: shape === 'fork' ? 'fork' : 'general-purpose', fork: shape === 'fork',
          ...(shape === 'resume' ? { resume: { agentId: 'prior-child' } } : {}) },
          async (event: any) => { spawned = event; return { agentId: 'child', model: 'parent-model' }; });
        return { result: 'launched' };
      });
      expect(result).toEqual({ result: 'launched' });
      expect(routedSpawnEffort('s1', id)).toEqual({ kind: 'unknown' });
      expect(spawned.model).toBeUndefined();
      expect(spawned.parentModel).toBe('parent-model');
      expect(logs).toEqual([]);
    });
  }
}

for (const shape of ['fork', 'resume'] as const) {
  for (const failure of ['nonzero', 'cutoff'] as const) {
    for (const elapsed of failure === 'cutoff' ? [0, 9000] : [0]) {
      test(`nested ${shape} keeps ${failure} fallback silent after ${elapsed} ms`, async () => {
        const logs: string[] = [];
        let requests = 0;
        let cutoffFired = false;
        const { hook, engine } = routingHarness(async () => {
          requests++;
          return failure === 'nonzero' ? { exitCode: 1, stdout: '', stderr: '' } : new Promise(() => {});
        });
        engine.ui.log = (text: string) => { logs.push(text); };
        let now = 0;
        engine.clock.now = () => now;
        // The settings read stands in for time spent before the router call starts.
        engine.settings.read = async () => { now = elapsed; return {}; };
        const deadlines: number[] = [];
        (engine.clock as any).after = (ms: number, fire: () => void) => {
          deadlines.push(now + ms);
          if (failure === 'cutoff') Promise.resolve().then(() => { now += ms; cutoffFired = true; fire(); });
          return { cancel() {} };
        };
        const input = { tool: 'Agent', tool_use_id: `${failure}-${shape}`, agentId: incident.agent_id,
          prompt: 'inspect', ...inputForShape(shape) };
        let guard: ReturnType<typeof setTimeout> | undefined;
        try {
          const bounded = new Promise<never>((_, reject) => {
            guard = setTimeout(() => reject(new Error('cutoff callback did not fire')), 1000);
          });
          expect(await Promise.race([hook(engine, input, async () => ({ result: 'launched' })), bounded]))
            .toEqual({ result: 'launched' });
        } finally { if (guard !== undefined) clearTimeout(guard); }
        expect(requests).toBe(1);
        if (failure === 'cutoff') { expect(cutoffFired).toBe(true); expect(deadlines).toContain(10000); expect(now).toBe(10000); }
        expect(logs).toEqual([]);
      });
    }
  }
}

for (const shape of ['fork', 'resume'] as const) {
  test(`nested ${shape} ignores a valid pick with an empty deny silently`, async () => {
    const { hook, engine, handlers } = routingHarness(async () => ({ exitCode: 0, stderr: '',
      stdout: JSON.stringify({ deny: '', model: 'other-model', rationale: 'picked' }) }));
    const logs: string[] = [];
    engine.ui.log = (text: string) => { logs.push(text); };
    const id = `empty-deny-pick-${shape}`;
    const input = { tool: 'Agent', tool_use_id: id, agentId: incident.agent_id, prompt: 'inspect', ...inputForShape(shape) };
    expect(await hook(engine, input, async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
    expect(logs).toEqual([]);
    const uiEngine = { ...engine, ui: { ...engine.ui, resolve: () => ({
      Box: (props: any) => ({ type: 'Box', ...props }), Text: (props: any) => ({ type: 'Text', ...props }),
    }) } };
    const leaf = { type: 'Text', children: ['original'] };
    const view = await handlers.toolUse(uiEngine, { requestId: id, props: { tool: 'Agent', input } }, async () => leaf);
    expect(view).toEqual(leaf);
    expect(routedSpawnEffort('s1', id)).toEqual({ kind: 'unknown' });
    let spawned: any;
    await handlers.spawn(engine, { tool_use_id: id, parentAgentId: incident.agent_id, parentModel: 'parent-model',
      subagentType: shape === 'fork' ? 'fork' : 'general-purpose', fork: shape === 'fork',
      ...(shape === 'resume' ? { resume: { agentId: 'prior-child' } } : {}) },
      async (event: any) => { spawned = event; return { agentId: 'child', model: 'parent-model' }; });
    expect(spawned.model).toBeUndefined();
    expect(spawned.parentModel).toBe('parent-model');
  });

  test(`nested ${shape} still logs invalid-denial`, async () => {
    const logs: string[] = [];
    const { hook, engine } = routingHarness(async () => ({ exitCode: 0, stdout: JSON.stringify({ deny: '' }), stderr: '' }));
    engine.ui.log = (text: string) => { logs.push(text); };
    const input = { tool: 'Agent', tool_use_id: `invalid-denial-${shape}`, agentId: incident.agent_id,
      prompt: 'inspect', ...inputForShape(shape) };
    expect(await hook(engine, input, async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
    expect(logs).toEqual(['Smart Router could not route this subagent; using its original settings.']);
  });

  for (const clock of ['clock', 'no-clock'] as const) {
    test(`nested ${shape} keeps a rejected process silent (${clock})`, async () => {
      const logs: string[] = [];
      let requests = 0;
      const { hook, engine } = routingHarness(async () => { requests++; throw new Error('process timed out'); });
      // Without a clock there is no budget start, so no cutoff timer can mark the failure.
      if (clock === 'no-clock') engine.clock.now = () => { throw new Error('no clock'); };
      engine.ui.log = (text: string) => { logs.push(text); };
      const input = { tool: 'Agent', tool_use_id: `rejected-${clock}-${shape}`, agentId: incident.agent_id,
        prompt: 'inspect', ...inputForShape(shape) };
      expect(await hook(engine, input, async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
      expect(requests).toBe(1);
      expect(logs).toEqual([]);
    });
  }
}

test('a root empty object still logs an invalid routing response', async () => {
  const logs: string[] = [];
  const { hook, engine } = routingHarness(async () => ({ exitCode: 0, stdout: '{}', stderr: '' }));
  engine.ui.log = (text: string) => { logs.push(text); };
  const input = { tool: 'Agent', tool_use_id: 'empty-root', subagent_type: 'general-purpose', prompt: 'inspect' };
  expect(await hook(engine, input, async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
  expect(logs).toEqual(['Smart Router could not route this subagent; using its original settings.']);
});

test('invalid JSON for a root spawn still logs a warning', async () => {
  const logs: string[] = [];
  const { hook, engine } = routingHarness(async () => ({ exitCode: 0, stdout: '{invalid', stderr: '' }));
  engine.ui.log = (text: string) => { logs.push(text); };
  const input = { tool: 'Agent', tool_use_id: 'invalid-json-root', subagent_type: 'general-purpose', prompt: 'inspect' };
  expect(await hook(engine, input, async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
  expect(logs).toEqual(['Smart Router could not route this subagent; using its original settings.']);
});

test('a non-empty invalid routing response still logs a warning', async () => {
  const logs: string[] = [];
  const { hook, engine } = routingHarness(async () => ({ exitCode: 0, stdout: '{"unexpected":true}', stderr: '' }));
  engine.ui.log = (text: string) => { logs.push(text); };
  const input = { tool: 'Agent', tool_use_id: 'invalid-route', agentId: incident.agent_id,
    subagent_type: 'general-purpose', prompt: 'inspect' };
  expect(await hook(engine, input, async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
  expect(logs).toEqual(['Smart Router could not route this subagent; using its original settings.']);
});


for (const shape of ['new', 'fork', 'resume'] as const) {
  test(`Python denial stops nested ${shape} before agent.spawn`, async ($, on) => {
    on('session.id', () => ({ value: 's1' }));
    on('session.model', () => ({ value: 'root' }));
    on('env.get', () => ({ value: undefined }));
    let requests = 0;
    on('process.run', (_, e) => {
      requests++;
      const request = JSON.parse(e.init.stdin);
      expect(request.agent_id).toBe(incident.agent_id);
      expect(request.tool_use_id).toBe(incident.tool_use_id);
      expect(request.tool_input).toEqual(input);
      return { value: { exitCode: 0, stdout: JSON.stringify(refusals[shape]), stderr: '' } };
    });
    let nextCalls = 0;
    let spawns = 0;
    on('tool.call', async ($) => {
      nextCalls++;
      await $.agent.spawn({ prompt: 'Should not launch', subagentType: 'general-purpose' });
      return { result: 'launched' };
    });
    on('agent.spawn', (_, e) => { spawns++; return { agentId: 'unexpected', model: e.model ?? e.parentModel }; });
    const input = { ...incident.tool_input,
      ...(shape === 'fork' ? { subagent_type: 'fork' } : {}),
      ...(shape === 'resume' ? { resume: 'prior-child' } : {}) };
    const result = await $.tool.call({ tool: 'Agent', tool_use_id: incident.tool_use_id,
      agentId: incident.agent_id, ...input });
    expect(result.deny).toBe(nestedSpawnDenial);
    expect(requests).toBe(1);
    expect(nextCalls).toBe(0);
    expect(spawns).toBe(0);
  });
}
