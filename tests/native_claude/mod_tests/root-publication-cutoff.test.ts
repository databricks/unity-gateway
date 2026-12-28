import { expect, test } from 'claude-code/testing';
import { registerSubagentRouting } from '../hooks/subagent-routing.ts';

test('a stalled root publication releases the original spawn at the cutoff', async () => {
  let hook: any, fire: (() => void) | undefined, release!: () => void, completed = false;
  const pending = new Promise<void>(resolve => { release = resolve; });
  registerSubagentRouting(((event: string, ...args: any[]) => {
    if (event === 'tool.call') hook = args.at(-1);
  }) as any, { routeCommand: ['/bin/ug'] } as any,
  undefined, () => pending);
  const engine = {
    session: { id: async () => 's1', model: async () => 'root' },
    env: { get: async (name: string) => name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    settings: { read: async () => ({}) },
    process: { run: async () => ({ exitCode: 1, stdout: '', stderr: '' }) },
    clock: { now: () => 0, after: (_ms: number, callback: () => void) => { fire = callback; return { cancel() {} }; }, every: () => ({ cancel() {} }) },
    ui: { invalidate() {}, log() {} },
  };
  const call = hook(engine, { tool: 'Agent', tool_use_id: 'stalled-root', prompt: 'inspect' }, async () => ({ result: 'launched' }))
    .then((result: unknown) => { completed = true; return result; });
  await new Promise(resolve => setTimeout(resolve, 0));
  try {
    expect(fire).toBeDefined(); fire!();
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(completed).toBe(true);
    expect(await call).toEqual({ result: 'launched' });
  } finally { release(); await call; }
});
