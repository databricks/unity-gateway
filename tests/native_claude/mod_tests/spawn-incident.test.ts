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

