import { expect, test } from 'claude-code/testing';
import { register } from '../hooks/register.ts';

// The root record runs detached off the command path; wait out its chain, bounded.
// One bounded wait: a missing signal resolves the marker at the deadline, so the
// assert that follows fails on empty evidence instead of hanging the case.
const within = async <T>(signal: Promise<T>, ms = 500): Promise<T | undefined> => {
  const marker = Symbol('deadline');
  const outcome = await Promise.race([
    signal.then((value) => value, () => marker),
    new Promise((resolve) => setTimeout(() => resolve(marker), ms)),
  ]);
  return outcome === marker ? undefined : (outcome as T);
};
const recordedRoot = (model: string) => ({
  argv: ['/ug/python', '-P', '-m', 'ucode.smart_routing.orchestrator', '--agent', 'claude', '--record-root-model', model],
  stdin: JSON.stringify({ session_id: 'session-1' }),
});

// The double append is driven through captured hooks, not two harness dispatches:
// the second command-door append must record nothing, and a hand-rolled engine keeps
// that second dispatch off the harness's per-append machinery entirely.
test('a non-model command append records nothing', async () => {
  const hooks: any[] = [];
  const capture = ((event: string, filter: any, handler: any) => {
    if (event === 'session.append' && filter?.door === 'command') hooks.push(handler);
  }) as any;
  register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.' });
  const runs: { argv: readonly string[]; stdin: unknown }[] = [];
  let firstRecorded!: () => void;
  const recorded = new Promise<void>((resolve) => { firstRecorded = resolve; });
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'switched-model' },
    env: { get: async (name: string) => name === 'UCODE_SMART_ROUTER_PYTHON' ? '/ug/python'
      : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    clock: { now: () => 0, every: () => ({ cancel() {} }), after: () => ({ cancel() {} }) },
    process: { run: async (argv: readonly string[], init: { stdin: unknown }) => {
      runs.push({ argv, stdin: init.stdin });
      firstRecorded();
      return { exitCode: 0 };
    } },
    ui: { log: () => {} },
  };
  const modelEvent = { message: { content: [{ type: 'text', text: '<local-command-stdout>Set model to `switched-model`</local-command-stdout>' }] } };
  const plainEvent = { message: { content: [{ type: 'text', text: '<local-command-stdout>Command queued</local-command-stdout>' }] } };
  const next = async () => ({});
  await Promise.all(hooks.map(hook => hook(engine, modelEvent, next)));
  // The control record is waited out deterministically before the plain append runs;
  // a recorder that never lands fails the count assert at the deadline above.
  await within(recorded);
  await Promise.all(hooks.map(hook => hook(engine, plainEvent, next)));
  // A spurious second record lands within this bounded window or not at all.
  for (let i = 0; i < 40; i++) await new Promise((resolve) => setTimeout(resolve, 5));
  expect(runs).toEqual([recordedRoot('switched-model')]);
});

// The recorder's own positive case runs with instructions above; this one proves
// the gate, so an empty record is the contract, not a late one. A hand-rolled
// registration keeps the second engine dispatch out of the harness entirely.
test('a launch without orchestration instructions records nothing', async () => {
  const hooks: any[] = [];
  const capture = ((event: string, filter: any, handler: any) => {
    if (event === 'session.append' && filter?.door === 'command') hooks.push(handler);
  }) as any;
  const baseline: any[] = [];
  register(((event: string, filter: any, handler: any) => {
    if (event === 'session.append' && filter?.door === 'command') baseline.push(handler);
  }) as any, {});
  register(capture, { ENABLE_SMART_ROUTING_SAVINGS: '1' });
  expect(hooks.length).toBeGreaterThan(baseline.length);
  const runs: { argv: readonly string[]; stdin: unknown }[] = [];
  const engine = {
    session: { id: async () => 'session-1', model: async () => 'switched-model' },
    env: { get: async (name: string) => name === 'UCODE_SMART_ROUTER_PYTHON' ? '/ug/python'
      : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
    clock: { now: () => 0, every: () => ({ cancel() {} }), after: () => ({ cancel() {} }) },
    process: { run: async (argv: readonly string[], init: { stdin: unknown }) => {
      runs.push({ argv, stdin: init.stdin });
      return { exitCode: 0 };
    } },
    ui: { log: () => {} },
  };
  const modelEvent = { message: { content: [{ type: 'text', text: '<local-command-stdout>Set model to `switched-model`</local-command-stdout>' }] } };
  await Promise.all(hooks.map(hook => hook(engine, modelEvent, async () => ({}))));
  for (let i = 0; i < 40; i++) await new Promise((resolve) => setTimeout(resolve, 5));
  expect(runs).toEqual([]);
});

// A record that fails must log once and never disturb the confirmation it rode.
for (const [label, answer] of [
  ['exits nonzero', () => ({ exitCode: 1 })],
  ['is rejected', () => Promise.reject(new Error('record failed'))],
] as const) {
  test(`a root record that ${label} logs once and leaves the confirmation alone`, async () => {
    const hooks: any[] = [];
    const capture = ((event: string, filter: any, handler: any) => {
      if (event === 'session.append' && filter?.door === 'command') hooks.push(handler);
    }) as any;
    register(capture, { orchestratorInstructions: 'Delegate under the orchestrator.' });
    const runs: { argv: readonly string[]; stdin: unknown }[] = [];
    const logs: string[] = [];
    let logged!: () => void;
    const logReceived = new Promise<void>((resolve) => { logged = resolve; });
    const engine = {
      session: { id: async () => 'session-1', model: async () => 'switched-model' },
      env: { get: async (name: string) => name === 'UCODE_SMART_ROUTER_PYTHON' ? '/ug/python'
        : name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? '1' : undefined },
      clock: { now: () => 0, every: () => ({ cancel() {} }), after: () => ({ cancel() {} }) },
      process: { run: async (argv: readonly string[], init: { stdin: unknown }) => {
        runs.push({ argv, stdin: init.stdin });
        const result = await (answer as () => Promise<{ exitCode: number }>)();
        if (result.exitCode !== 0) logged();
        return result;
      } },
      ui: { log: (text: string) => { logs.push(text); logged(); } },
    };
    const modelEvent = { message: { content: [{ type: 'text', text: '<local-command-stdout>Set model to `switched-model`</local-command-stdout>' }] } };
    await Promise.all(hooks.map(hook => hook(engine, modelEvent, async () => ({}))));
    // The first log arrives at the deadline or not at all, and the window after it
    // holds for a late duplicate before the once assert runs.
    await within(logReceived);
    for (let i = 0; i < 20; i++) await new Promise((resolve) => setTimeout(resolve, 5));
    expect(runs).toEqual([recordedRoot('switched-model')]);
    expect(logs).toEqual(['Smart Router could not record the orchestrator root model.']);
  });
}
