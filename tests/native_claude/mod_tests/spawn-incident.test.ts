import { expect, test } from 'claude-code/testing';
import { registerSubagentRouting } from '../hooks/subagent-routing.ts';
import { incident } from './spawn-incident-fixture.ts';

test('a captured nested spawn honors the hook denial', async () => {
  let hook: any;
  let launched = false;
  registerSubagentRouting(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
  }) as any, { routeCommand: ['/bin/ug'] } as any);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    settings: { read: async () => ({}) },
    process: { run: async (_: unknown, init: { stdin: string }) => {
      const request = JSON.parse(init.stdin);
      expect(request.agent_id).toBe(incident.agent_id);
      expect(request.tool_use_id).toBe(incident.tool_use_id);
      expect(request.tool_input).toEqual(incident.tool_input);
      return { exitCode: 0, stdout: JSON.stringify({ deny: 'nested spawn denied' }), stderr: '' };
    } },
    clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const result = await hook(engine, { tool: 'Agent', tool_use_id: incident.tool_use_id, agentId: incident.agent_id, ...incident.tool_input },
    async () => { launched = true; return { result: 'launched' }; });
  expect(result).toEqual({ deny: 'nested spawn denied' });
  expect(launched).toBe(false);
});


for (const shape of ['fork', 'resume'] as const) {
  for (const nested of [false, true]) {
    test(`${nested ? 'nested' : 'root'} ${shape} ${nested ? 'reaches' : 'skips'} the hook`, async () => {
      let hook: any;
      let requests = 0;
      let agentId: string | undefined;
      registerSubagentRouting(((event: string, ...args: any[]) => {
        if (event === 'tool.call') hook = args.at(-1);
      }) as any, { routeCommand: ['/bin/ug'] } as any);
      const engine = {
        session: { id: async () => 's1', model: async () => 'root' },
        settings: { read: async () => ({}) },
        process: { run: async (_: unknown, init: {stdin: string}) => {
          requests++;
          agentId = JSON.parse(init.stdin).agent_id;
          return { exitCode: 0, stdout: JSON.stringify({ deny: 'nested spawn denied' }), stderr: '' };
        } },
        clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
        ui: { invalidate() {}, log() {} },
      };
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
  test(`a nested ${shape} keeps its inherited model when the router returns a pick`, async () => {
    let hook: any;
    registerSubagentRouting(((event: string, ...args: any[]) => {
      if (event === 'tool.call') hook = args.at(-1);
    }) as any, { routeCommand: ['/bin/ug'] } as any);
    const engine = {
      session: { id: async () => 's1', model: async () => 'root' },
      settings: { read: async () => ({}) },
      process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({ model: 'other-model', rationale: 'picked' }), stderr: '' }) },
      clock: { now: () => 0, after: () => ({ cancel() {} }), every: () => ({ cancel() {} }) },
      ui: { invalidate() {}, log() {} },
    };
    const input = { tool: 'Agent', tool_use_id: `keep-${shape}`, prompt: 'inspect', agentId: incident.agent_id,
      ...(shape === 'fork' ? { subagent_type: 'fork' } : { subagent_type: 'general-purpose', resume: 'prior-child' }) };
    let launched: any;
    const result = await hook(engine, input, async (next: any) => { launched = next ?? input; return { result: 'launched' }; });
    expect(result).toEqual({ result: 'launched' });
    expect(launched?.model).toBeUndefined();
  });
}
