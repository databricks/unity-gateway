import { expect, test } from 'claude-code/testing';
import { registerSubagentRouting, routeAgentStream, routedSpawnEffort } from '../hooks/subagent-routing.ts';
import { incident, nestedSpawnDenial, refusals } from './spawn-incident-fixture.ts';

// Incident-shaped, redacted from the pr_review_30000281 transcript (agent and tool_use IDs kept).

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

test('the mod forwards a nested spawn hook denial', async () => {
  let launched = false;
  const { hook, engine } = routingHarness(async (_, init) => {
    const request = JSON.parse(init.stdin);
    expect(request.agent_id).toBe(incident.agent_id);
    expect(request.tool_use_id).toBe(incident.tool_use_id);
    expect(request.tool_input).toEqual(incident.tool_input);
    return { exitCode: 0, stdout: JSON.stringify({ deny: 'nested spawn denied' }), stderr: '' };
  });
  const result = await hook(engine, { tool: 'Agent', tool_use_id: incident.tool_use_id, agentId: incident.agent_id, ...incident.tool_input },
    async () => { launched = true; return { result: 'launched' }; });
  expect(result).toEqual({ deny: 'nested spawn denied' });
  expect(launched).toBe(false);
});


for (const shape of ['fork', 'resume'] as const) {
  for (const nested of [false, true]) {
    test(`tool.call ${nested ? 'forwards nested' : 'skips root'} ${shape} to the router`, async () => {
      let requests = 0;
      let agentId: string | undefined;
      const { hook, engine } = routingHarness(async (_, init) => {
        requests++;
        agentId = JSON.parse(init.stdin).agent_id;
        return { exitCode: 0, stdout: JSON.stringify({ deny: 'nested spawn denied' }), stderr: '' };
      });
      const input = { tool: 'Agent', tool_use_id: `${shape}-${nested}`, prompt: 'inspect',
        ...(nested ? { agentId: incident.agent_id } : {}),
        ...(shape === 'fork' ? { subagent_type: 'fork' } : { subagent_type: 'general-purpose', resume: 'prior-child' }) };
      const result = await hook(engine, input, async () => ({ result: 'launched' }));
      expect(requests).toBe(nested ? 1 : 0);
      expect(result).toEqual(nested ? { deny: 'nested spawn denied' } : { result: 'launched' });
      if (nested) expect(agentId).toBe(incident.agent_id);
    });
  }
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
        ...(shape === 'fork' ? { subagent_type: 'fork' } : { subagent_type: 'general-purpose', resume: 'prior-child' }) };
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
    });
  }
}

for (const shape of ['fork', 'resume'] as const) {
  test(`nested ${shape} ignores a routed pick and unattached brief`, async () => {
    const { hook, engine, handlers } = routingHarness(async () => ({ exitCode: 0, stderr: '',
      stdout: JSON.stringify({ model: 'other-model', rationale: 'picked', prompt: 'Parent task\n\nParent note: inspect' }) }));
    const id = `nested-pick-${shape}`;
    const input = { prompt: 'inspect', description: 'Inspect',
      ...(shape === 'fork' ? { subagent_type: 'fork' } : { subagent_type: 'general-purpose', resume: 'prior-child' }) };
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
  test(`nested ${shape} treats an empty object as no routing decision`, async () => {
    const logs: string[] = [];
    const { hook, engine } = routingHarness(async () => ({ exitCode: 0, stdout: '{}', stderr: '' }));
    engine.ui.log = (text: string) => { logs.push(text); };
    const input = { tool: 'Agent', tool_use_id: `empty-${shape}`, agentId: incident.agent_id, prompt: 'inspect',
      ...(shape === 'fork' ? { subagent_type: 'fork' } : { subagent_type: 'general-purpose', resume: 'prior-child' }) };
    expect(await hook(engine, input, async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
    expect(logs).toEqual([]);
  });
}

for (const shape of ['fork', 'resume'] as const) {
  test(`nested ${shape} keeps a timely pass-through silent with only marker budget`, async () => {
    const logs: string[] = [];
    const { hook, engine } = routingHarness(async () => ({ exitCode: 0, stdout: '{}', stderr: '' }));
    let now = 0;
    engine.clock.now = () => now;
    engine.settings.read = async () => { now = 8200; return {}; };
    engine.ui.log = (text: string) => { logs.push(text); };
    const input = { tool: 'Agent', tool_use_id: `low-budget-${shape}`, agentId: incident.agent_id, prompt: 'inspect',
      ...(shape === 'fork' ? { subagent_type: 'fork' } : { subagent_type: 'general-purpose', resume: 'prior-child' }) };
    expect(await hook(engine, input, async () => ({ result: 'launched' }))).toEqual({ result: 'launched' });
    expect(logs).toEqual([]);
  });

  for (const response of ['empty', 'invalid'] as const) {
    test(`nested ${shape} keeps its inherited model on ${response} output`, async () => {
      const logs: string[] = [];
      const { hook, engine, handlers } = routingHarness(async () => ({ exitCode: 0,
        stdout: response === 'empty' ? '' : '{invalid', stderr: '' }));
      engine.ui.log = (text: string) => { logs.push(text); };
      const id = `${response}-${shape}`;
      const input = { tool: 'Agent', tool_use_id: id, agentId: incident.agent_id, prompt: 'inspect',
        ...(shape === 'fork' ? { subagent_type: 'fork' } : { subagent_type: 'general-purpose', resume: 'prior-child' }) };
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
      expect(logs).toEqual(response === 'empty' ? [] : ['Smart Router could not route this subagent; using its original settings.']);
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
