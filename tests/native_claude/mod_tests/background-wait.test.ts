import type { AgentInfo, EngineInterface, On, PromptOrigin } from 'claude-code';
import { expect, mock, test } from 'claude-code/testing';

const IDLE = 'UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_MS';
const CEILING = 'CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS';
const child = (id: string, extra: Partial<AgentInfo> = {}): AgentInfo => ({
  id, description: id, type: 'worker', status: 'running', ...extra,
});

function setup(on: On, settings: Record<string, string | undefined> = {}, version = '2.1.325') {
  const env = { [IDLE]: '3000', ...settings };
  const state = {
    agents: [child('slow')], prompts: [] as string[], aborted: [] as string[],
    modelSteps: 0, failList: false, failAbort: false, failEnv: false, failVersion: false,
    abort: undefined as (() => Promise<void>) | undefined,
    stepBarrier: null as Promise<void> | null,
    inspectionMarkerBarrier: null as Promise<void> | null,
    inspectionMarkerStarted: undefined as (() => void) | undefined,
    sentValues: [] as unknown[],
    streamError: undefined as string | undefined,
  };
  const clock = mock.clock(on);
  on('env.get', (_, e) => {
    if (state.failEnv && e.name === IDLE) throw new Error('environment unavailable');
    return { value: env[e.name] };
  });
  on('env.set', async (_, e) => {
    if (e.name === 'UCODE_CLAUDE_INSPECTION_TEXT' && e.value && state.inspectionMarkerBarrier) {
      state.inspectionMarkerStarted?.();
      await state.inspectionMarkerBarrier;
    }
    env[e.name] = e.value;
    return { value: undefined };
  });
  on('session.id', () => ({ value: 'wait-test' }));
  on('session.version', () => {
    if (state.failVersion) throw new Error('version unavailable');
    return { value: { version } };
  });
  on('session.start', () => ({ cwd: '/work' }));
  on('session.end', () => ({ sessionId: 'wait-test' }));
  on('fs.exists', () => ({ value: false }));
  on('ui.invalidate', () => ({ value: undefined }));
  on('ui.log', () => ({ value: undefined }));
  on('agent.list', () => {
    if (state.failList) throw new Error('host unavailable');
    return { value: state.agents };
  });
  on('turn.start', (_, e) => ({ turnId: e.turnId }));
  on('turn.complete', (_, e) => ({ text: e.answer }));
  on('turn.abort', async (_, e) => {
    state.aborted.push(e.turnId);
    if (state.failAbort) throw new Error('host abort unavailable');
    await state.abort?.();
    return { value: undefined };
  });
  on('prompt.submit', (_, e) => { state.prompts.push(e.text); return { text: e.text }; });
  on('turn.step', async function* (_, e) {
    state.modelSteps++;
    try {
      const sent = yield { kind: 'text' as const, index: 0, text: 'progress' };
      state.sentValues.push(sent);
      if (state.stepBarrier) await state.stepBarrier;
      return { turnId: e.turnId, index: e.index, answer: 'progress', toolUses: [] };
    } catch (error) {
      state.streamError = String(error);
      throw error;
    }
  });
  return { env, state, clock };
}

async function start($: EngineInterface, interactive = false) {
  await $.session.start({ surface: 'terminal', isInteractive: interactive, cwd: '/work' });
  await $.turn.complete({ answer: '', isAborted: false });
}

async function step($: EngineInterface, agentId?: string, turnId = 'turn') {
  const chunks = [];
  for await (const chunk of $.turn.step({ turnId, index: 0, messageCount: 1, model: 'claude-sonnet-4-6', agentId })) chunks.push(chunk);
  return chunks;
}

async function appendInspection($: EngineInterface, text: string, origin: PromptOrigin | null, door: 'prompt' | 'attachment' = 'prompt', uuid = `inspection-${door}`) {
  const wrapped = `Native plugin attribution\n${text}\nNative delivery instructions`;
  try {
    await $.session.append({
      // null exercises a host event that arrives without prompt provenance.
      door, origin: (origin ?? undefined) as PromptOrigin, uuid,
      message: { type: 'user', content: [{ type: 'text', text: wrapped }] },
    });
  } catch (error) {
    // The component harness runs append hooks without a transcript sink.
    if (!String(error).includes('no implementation for session.append')) throw error;
  }
  return wrapped;
}

async function inspection($: EngineInterface, text: string, origin: PromptOrigin | null = { kind: 'plugin', name: 'ug-smart-router' }) {
  const wrapped = await appendInspection($, text, origin);
  await $.turn.start({ turnId: 'inspection', text: wrapped });
}

for (const [name, settings, interactive] of [
  ['off', { [IDLE]: undefined }, false],
  ['invalid', { [IDLE]: 'NaN' }, false],
  ['interactive', {}, true],
  ['explicit finite native limit', { [CEILING]: '30000' }, false],
  ['explicit unlimited native limit', { [CEILING]: '0' }, false],
] as const) {
  test(`background supervision preserves ${name}`, async ($, on) => {
    const { env, state, clock } = setup(on, settings);
    await start($, interactive);
    await clock.advance(10_000);
    expect(env[CEILING]).toBe(settings[CEILING]);
    expect(state.prompts).toEqual([]);
  });
}

test('interactive child completion forwards its native notification without an inspection or wait override', async ($, on) => {
  const { env, state, clock } = setup(on);
  await start($, true);
  state.agents[0].status = 'completed';
  await $.turn.complete({ answer: 'child result', agentId: 'slow', isAborted: false });
  const notification = '<task-notification><task-id>slow</task-id><tool-use-id>spawn</tool-use-id>child result</task-notification>';
  const forwarded = await $.prompt.submit({ text: notification });
  expect(forwarded).toEqual({ text: notification });
  await clock.advance(3 * 60 * 60 * 1000);
  expect(state.prompts).toEqual([notification]);
  expect(env[CEILING]).toBeUndefined();
});

for (const lookup of ['environment', 'version'] as const) {
  test(`a failed ${lookup} lookup preserves normal startup`, async ($, on) => {
    const { env, state, clock } = setup(on);
    state.failEnv = lookup === 'environment';
    state.failVersion = lookup === 'version';
    await start($);
    await clock.advance(10_000);
    await step($);
    expect(state.modelSteps).toBe(1);
    expect(env[CEILING]).toBeUndefined();
    expect(state.prompts).toEqual([]);
  });
}

for (const [version, supported] of [
  ['2.1.290', false],
  ['2.1.324', false],
  ['2.1.324-beta', false],
  ['2.1.325-beta', false],
  ['2.1.325', true],
  ['2.1.325+build-1', true],
  ['2.1.330-beta', true],
  ['2.2.0', true],
  ['3.0.0', true],
] as const) {
  test(`background supervision respects host version ${version}`, async ($, on) => {
    const { env, state, clock } = setup(on, {}, version);
    await start($);
    await clock.advance(5000);
    if (supported) {
      expect(Number(env[CEILING])).toBeGreaterThan(0);
      expect(state.prompts.length).toBe(1);
    } else {
      expect(env[CEILING]).toBeUndefined();
      expect(state.prompts).toEqual([]);
    }
  });
}

test('a quiet Bash operation keeps its deadline and delivery allowance before inspection', async ($, on) => {
  const { env, state, clock } = setup(on);
  let finish!: () => void;
  on('tool.call', async () => { await new Promise<void>(resolve => { finish = resolve; }); return { result: 'done' }; });
  await start($);
  const tool = $.tool.call({ tool: 'Bash', command: 'sleep 120', timeout: 120_000, tool_use_id: 'sleep', agentId: 'slow' });
  await clock.advance(120_000);
  expect(state.prompts).toEqual([]);
  await clock.advance(9000);
  expect(state.prompts).toEqual([]);
  await clock.advance(1000);
  expect(state.prompts.length).toBe(1);
  expect(state.prompts[0]).toContain('slow');
  finish();
  await tool;
  state.agents = [];
  await clock.advance(1000);
  expect(env[CEILING]).toBeUndefined();
});

test('progress renews waiting, but a busy sibling cannot hide an inactive child', async ($, on) => {
  const { env, state, clock } = setup(on);
  state.agents = [child('slow'), child('busy')];
  await start($);
  for (let i = 0; i < 8; i++) {
    await step($, 'busy');
    await clock.advance(1000);
  }
  expect(state.prompts.length).toBe(1);
  expect(state.prompts[0]).toContain('slow');
  expect(state.prompts[0]).not.toContain('busy');
  const ceiling = env[CEILING];
  await clock.advance(20_000);
  expect(state.prompts.length).toBe(1);
  expect(env[CEILING]).toBe(ceiling);
  expect(Number(ceiling)).toBeGreaterThan(0);
});

test('observed progress extends the watchdog beyond the native floor', async ($, on) => {
  const { env, clock } = setup(on, { [IDLE]: '600000' });
  await start($);
  await clock.advance(1000);
  const first = Number(env[CEILING]);
  expect(first).toBeGreaterThanOrEqual(600_000);
  await step($, 'slow');
  await clock.advance(1000);
  expect(Number(env[CEILING])).toBeGreaterThan(first);
});

test('a waiting child follows its descendant while running ancestors retain their deadlines', async ($, on) => {
  const { env, state, clock } = setup(on);
  let finish!: () => void;
  on('tool.call', async () => { await new Promise<void>(resolve => { finish = resolve; }); return { result: 'done' }; });
  state.agents = [child('waiting', { status: 'waiting' }), child('worker', { parentId: 'waiting' })];
  await start($);
  for (let i = 0; i < 8; i++) { await step($, 'worker'); await clock.advance(1000); }
  expect(state.prompts).toEqual([]);
  state.agents.push(child('productive'), child('stalled', { parentId: 'productive' }));
  const tool = $.tool.call({ tool: 'Bash', command: 'sleep 690', timeout: 700_000, tool_use_id: 'ancestor-work', agentId: 'productive' });
  for (let i = 0; i < 8; i++) { await step($, 'worker'); await clock.advance(1000); }
  expect(state.prompts.length).toBe(1);
  expect(state.prompts[0]).toContain('stalled');
  expect(state.prompts[0]).not.toContain('productive');
  expect(state.prompts[0]).not.toContain('waiting');
  expect(state.prompts[0]).not.toContain('worker');
  // The ancestor's tool deadline must extend the ceiling beyond its native floor.
  expect(Number(env[CEILING])).toBeGreaterThan(770_000);
  finish();
  await tool;
  state.agents = [];
  await clock.advance(10_000);
  expect(state.prompts.length).toBe(1);
  expect(env[CEILING]).toBeUndefined();
});

test('no check is sent during parent work or after the child completes', async ($, on) => {
  const { state, clock } = setup(on);
  await start($);
  await $.turn.start({ turnId: 'normal', text: 'ordinary work' });
  await clock.advance(10_000);
  expect(state.prompts).toEqual([]);
  state.agents = [];
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(10_000);
  expect(state.prompts).toEqual([]);
});

test('the automatic inspection cannot exceed two model steps or leak into a later turn', async ($, on) => {
  const { state, clock } = setup(on);
  await start($);
  await clock.advance(5000);
  await inspection($, state.prompts[0]);
  await step($, undefined, 'inspection');
  await step($, undefined, 'inspection');
  expect(state.aborted).toEqual([]);
  expect(state.modelSteps).toBe(2);
  expect(await step($, undefined, 'inspection')).toEqual([]);
  expect(state.aborted).toEqual(['inspection']);
  expect(state.modelSteps).toBe(2);
  await $.turn.start({ turnId: 'normal', text: 'new work' });
  await step($);
  expect(state.aborted).toEqual(['inspection']);
  expect(state.modelSteps).toBe(3);
});

for (const phase of ['queued', 'active'] as const) {
  test(`observation failure keeps a ${phase} inspection bounded`, async ($, on) => {
    const { state, clock } = setup(on);
    await start($);
    await clock.advance(5000);
    if (phase === 'active') {
      await inspection($, state.prompts[0]);
      await step($, undefined, 'inspection');
      await step($, undefined, 'inspection');
    }
    state.failList = true;
    await clock.advance(1000);
    if (phase === 'queued') await inspection($, state.prompts[0]);
    const before = state.modelSteps;
    expect(await step($, undefined, 'inspection')).toEqual([]);
    expect(await step($, undefined, 'inspection')).toEqual([]);
    expect(state.modelSteps).toBe(before);
    expect(state.aborted).toEqual(['inspection']);
    await $.turn.complete({ answer: '', isAborted: true });
    await $.turn.start({ turnId: 'normal', text: 'new work' });
    await step($);
    expect(state.modelSteps).toBe(before + 1);
  });
}

test('observation failure keeps an in-flight inspection step bounded', async ($, on) => {
  const { state, clock } = setup(on);
  await start($);
  await clock.advance(5000);
  await inspection($, state.prompts[0]);
  let release: () => void = () => {};
  state.stepBarrier = new Promise<void>(resolve => { release = resolve; });
  state.failList = true;
  const pending = step($, undefined, 'inspection');
  await clock.advance(61_000);
  release();
  await pending;
  expect(state.aborted).toEqual(['inspection']);
  expect(state.modelSteps).toBe(1);
  await $.turn.complete({ answer: '', isAborted: true });
  await $.turn.start({ turnId: 'normal', text: 'new work' });
  await step($);
  expect(state.modelSteps).toBe(2);
});

test('the engine consumes step streams without passing sent values', async ($, on) => {
  const { state, clock } = setup(on);
  await start($);
  await clock.advance(1000);
  const stream = $.turn.step({ turnId: 'turn', index: 0, messageCount: 1, model: 'claude-sonnet-4-6' });
  const first = await stream.next();
  expect(first.done).toBe(false);
  await stream.next('sent-value');
  // The engine itself consumes step streams without passing values through, so
  // no sent value reaches the provider stream today; the wrapper forwards
  // whatever it is handed, which this pins once that ever changes.
  expect(state.sentValues).toEqual([undefined]);
  await stream.next();
});

test('a cancellation thrown into a supervised step propagates and ends the stream', async ($, on) => {
  const { state, clock } = setup(on);
  await start($);
  await clock.advance(1000);
  const stream = $.turn.step({ turnId: 'turn', index: 0, messageCount: 1, model: 'claude-sonnet-4-6' });
  const first = await stream.next();
  expect(first.done).toBe(false);
  let seen: unknown;
  try { await stream.throw(new Error('cancelled')); } catch (error) { seen = error; }
  expect(String(seen)).toBe('Error: cancelled');
  // The engine ends step streams without throwing into them, like its value-less
  // consumption; the wrapper forwards what it is handed once that changes.
  expect(state.streamError).toBeUndefined();
});

test('a waiting parent is not spuriously due when its descendant finishes', async ($, on) => {
  const { state, clock } = setup(on);
  state.agents = [
    { id: 'parent', description: 'parent', type: 'worker', status: 'waiting' },
    { id: 'worker', description: 'worker', type: 'worker', status: 'running', parentId: 'parent' },
  ];
  await start($);
  await clock.advance(2000);
  expect(state.prompts).toEqual([]);
  state.agents = [{ id: 'parent', description: 'parent', type: 'worker', status: 'waiting' }];
  await clock.advance(2000);
  expect(state.prompts).toEqual([]);
});

test('a parent step for another turn does not consume the inspection budget', async ($, on) => {
  const { state, clock } = setup(on);
  await start($);
  await clock.advance(5000);
  await inspection($, state.prompts[0]);
  await step($, undefined, 'inspection');
  await step($, undefined, 'inspection');
  const side = await step($, undefined, 'compaction');
  expect(side.length).toBe(1);
  expect(state.modelSteps).toBe(3);
  expect(state.aborted).toEqual([]);
});

test('an intervening attachment preserves the authenticated inspection limit', async ($, on) => {
  const { state, clock } = setup(on);
  await start($);
  await clock.advance(5000);
  const text = await appendInspection($, state.prompts[0], { kind: 'plugin', name: 'ug-smart-router' });
  await appendInspection($, 'Background progress reminder', { kind: 'engine' }, 'attachment');
  await $.turn.start({ turnId: 'inspection', text });
  await step($, undefined, 'inspection');
  await step($, undefined, 'inspection');
  expect(await step($, undefined, 'inspection')).toEqual([]);
  expect(state.modelSteps).toBe(2);
  expect(state.aborted).toEqual(['inspection']);
});

for (const [name, origin] of [
  ['queued input', { kind: 'person' }],
  ['another plugin', { kind: 'plugin', name: 'other-plugin' }],
] as const) {
  test(`unrelated ${name} before the inspection turn preserves the authenticated limit`, async ($, on) => {
    const { state, clock } = setup(on);
    await start($);
    await clock.advance(5000);
    const text = await appendInspection($, state.prompts[0], { kind: 'plugin', name: 'ug-smart-router' });
    const queued = await appendInspection($, 'unrelated queued message', origin, 'prompt', `unrelated-${name}`);
    await $.turn.start({ turnId: 'queued', text: queued });
    await $.turn.start({ turnId: 'inspection', text });
    await step($, undefined, 'inspection');
    await step($, undefined, 'inspection');
    expect(await step($, undefined, 'inspection')).toEqual([]);
    expect(state.modelSteps).toBe(2);
    expect(state.aborted).toEqual(['inspection']);
  });
}

for (const cutoff of ['step budget', 'wall clock'] as const) {
  test(`an abort failure at the ${cutoff} keeps the watchdog finite without failing the step`, async ($, on) => {
    const { env, state, clock } = setup(on);
    await start($);
    await clock.advance(5000);
    await inspection($, state.prompts[0]);
    await step($, undefined, 'inspection');
    await step($, undefined, 'inspection');
    state.failAbort = true;
    if (cutoff === 'step budget') expect(await step($, undefined, 'inspection')).toEqual([]);
    else await clock.advance(60_000);
    expect(state.aborted).toEqual(['inspection']);
    expect(state.modelSteps).toBe(2);
    expect(await step($, undefined, 'inspection')).toEqual([]);
    expect(state.modelSteps).toBe(2);
    expect(state.aborted).toEqual(['inspection']);
    const ceiling = env[CEILING];
    expect(Number(ceiling)).toBeGreaterThan(0);
    await $.turn.complete({ answer: '', isAborted: true });
    for (let i = 0; i < 12; i++) {
      await step($, 'slow');
      await clock.advance(60_000);
    }
    expect(env[CEILING]).toBe(ceiling);
    expect(state.prompts.length).toBe(1);
    await $.session.end({ reason: 'clear' });
    expect(env[CEILING]).toBeUndefined();
  });
}

test('a stalled inspection has a finite wall-clock bound', async ($, on) => {
  const { state, clock } = setup(on);
  await start($);
  await clock.advance(5000);
  await inspection($, state.prompts[0]);
  await clock.advance(60_000);
  expect(await step($, undefined, 'inspection')).toEqual([]);
  expect(state.aborted).toEqual(['inspection']);
  expect(state.modelSteps).toBe(0);
});

for (const firstCutoff of ['step budget', 'wall clock'] as const) {
  test(`colliding inspection cutoffs keep healthy children waiting beyond ten minutes (${firstCutoff} first)`, async ($, on) => {
    const { env, state, clock } = setup(on, { [IDLE]: '90000' });
    let noteAbort!: () => void;
    let releaseAbort!: () => void;
    const abortStarted = new Promise<void>(resolve => { noteAbort = resolve; });
    const abortReleased = new Promise<void>(resolve => { releaseAbort = resolve; });
    state.abort = async () => {
      if (state.aborted.length > 1) throw new Error('turn already aborted');
      noteAbort();
      await abortReleased;
    };
    await start($);
    await clock.advance(91_000);
    await inspection($, state.prompts[0]);
    await step($, undefined, 'inspection');
    await step($, undefined, 'inspection');
    const cutoff = firstCutoff === 'step budget' ? step($, undefined, 'inspection') : clock.advance(60_000);
    try {
      await abortStarted;
      if (firstCutoff === 'step budget') await clock.advance(60_000);
      else expect(await step($, undefined, 'inspection')).toEqual([]);
      expect(state.aborted).toEqual(['inspection']);
    } finally {
      releaseAbort();
      await cutoff;
    }
    // Even after abort returns, completion can be delayed: no step may escape.
    expect(await step($, undefined, 'inspection')).toEqual([]);
    await clock.advance(1000);
    expect(state.aborted).toEqual(['inspection']);
    expect(state.modelSteps).toBe(2);
    await $.turn.complete({ answer: '', isAborted: true });
    for (let i = 0; i < 12; i++) {
      await step($, 'slow');
      await clock.advance(60_000);
    }
    expect(Number(env[CEILING])).toBeGreaterThan(720_000);
    expect(state.prompts.length).toBe(1);
  });
}

test('a caller cancellation still stops supervision', async ($, on) => {
  const { env, state, clock } = setup(on);
  await start($);
  await clock.advance(5000);
  await inspection($, state.prompts[0]);
  const ceiling = env[CEILING];
  await $.turn.complete({ answer: '', isAborted: true });
  for (let i = 0; i < 12; i++) {
    await step($, 'slow');
    await clock.advance(60_000);
  }
  expect(state.aborted).toEqual([]);
  expect(env[CEILING]).toBe(ceiling);
  expect(state.prompts.length).toBe(1);
});

for (const [name, origin] of [
  ['copied by a person', { kind: 'person' }],
  ['sent by another plugin', { kind: 'plugin', name: 'other-plugin' }],
  ['without an origin', null],
] as const) {
  test(`inspection text ${name} never acquires the automatic turn limit`, async ($, on) => {
    const { state, clock } = setup(on);
    await start($);
    await clock.advance(5000);
    // An earlier plugin append must not lend provenance to this later prompt.
    await appendInspection($, state.prompts[0], { kind: 'plugin', name: 'ug-smart-router' });
    await inspection($, state.prompts[0], origin);
    await step($);
    await step($);
    await step($);
    await clock.advance(60_000);
    expect(state.aborted).toEqual([]);
    expect(state.modelSteps).toBe(3);
  });
}

test('host failures leave a finite watchdog and clear restores it', async ($, on) => {
  const { env, state, clock } = setup(on);
  await start($);
  await clock.advance(1000);
  const ceiling = env[CEILING];
  state.failList = true;
  await clock.advance(10_000);
  expect(env[CEILING]).toBe(ceiling);
  expect(Number(ceiling)).toBeGreaterThan(0);
  expect(state.prompts).toEqual([]);
  await $.session.end({ reason: 'clear' });
  expect(env[CEILING]).toBeUndefined();
});

test('clear during inspection marker write does not submit into the next session', async ($, on) => {
  const { env, state, clock } = setup(on);
  await start($);
  let release!: () => void;
  let started!: () => void;
  state.inspectionMarkerBarrier = new Promise<void>(resolve => { release = resolve; });
  const writing = new Promise<void>(resolve => { started = resolve; });
  state.inspectionMarkerStarted = started;
  const tick = clock.advance(5000);
  await writing;
  const ending = $.session.end({ reason: 'clear' });
  release();
  await tick;
  await ending;
  expect(state.prompts).toEqual([]);
  expect(env.UCODE_CLAUDE_INSPECTION_TEXT).toBeUndefined();
});

test('clear cancels queued timers and a new external limit is preserved', async ($, on) => {
  const { env, state, clock } = setup(on);
  await start($);
  await clock.advance(1000);
  env[CEILING] = '7000';
  await $.session.end({ reason: 'clear' });
  await clock.advance(10_000);
  expect(env[CEILING]).toBe('7000');
  expect(state.prompts).toEqual([]);
});
