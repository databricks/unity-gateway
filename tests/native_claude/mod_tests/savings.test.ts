import type { On } from 'claude-code';
import { expect, mock, test } from 'claude-code/testing';
import { VALIDATION_FAILED_WARNING } from '../hooks/constants.ts';

const options = {
  ENABLE_SMART_ROUTING_V2: '0',
  ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1',
  ENABLE_SMART_ROUTER_ORCHESTRATOR: '1',
  ENABLE_SMART_ROUTING_SAVINGS: '1',
  orchestratorInstructions: 'Delegate using Agent.',
  savings_pricer: ['/python', '-m', 'ucode.smart_routing.savings'],
  savings_usage_dir: '/session/usage',
  savings_publication_ttl_ms: 3000,
  routeCommand: ['/router'],
  recipe: 'task_v3',
  unset: [],
};

test('a denied savings read preserves orchestration, startup and model requests', { options }, async ($, on) => {
  const env: Record<string, string | undefined> = { ...options } as any;
  on('env.get', (_, e) => {
    if (e.name === 'ENABLE_SMART_ROUTING_SAVINGS') return { deny: 'savings read denied' };
    return { value: env[e.name] };
  });
  on('env.set', (_, e) => {
    env[e.name] = e.value;
    return { value: undefined };
  });
  on('session.start', () => ({ cwd: '/session' }));
  on('prompt.submit', (_, e) => ({ text: e.text }));
  on('tool.describe', (_, e) => ({ description: e.description }));
  on('turn.complete', () => ({ text: 'done' }));
  let requests = 0;
  on('turn.step', async function* (_, e) {
    requests += 1;
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [] };
  });

  let denied = false;
  try {
    await $.env.get('ENABLE_SMART_ROUTING_SAVINGS');
  } catch {
    denied = true;
  }
  expect(denied).toBe(true);
  expect(await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/session' }))
    .toEqual({ cwd: '/session' });
  expect((await $.tool.describe({ tool: 'Agent', description: 'Native Agent description.' })).description)
    .toContain(options.orchestratorInstructions);
  expect((await $.prompt.submit({ text: 'hello' })).text).toBe('hello');
  for (const agentId of [undefined, 'child']) {
    const result = await $.turn.step({
      turnId: 'turn', index: 0, messageCount: 1, model: 'claude-sonnet-4-6', agentId,
    }).next();
    expect(result.done).toBe(true);
    expect(result.value.answer).toBe('done');
  }
  expect(requests).toBe(2);
  expect((await $.turn.complete({ answer: 'done' })).text).toBe('done');
});

type SavedUsageFile = 'missing' | 'unreadable' | 'unreadable_metadata' | 'unknown_mtime' | 'malformed' | 'unsupported' | 'invalid_entry' | 'mismatched_session' | 'invalid_routed_agents';
type SavingsFixture = {
  interactive?: boolean;
  incompleteUsage?: boolean;
  pendingSteps?: number;
  legacyBaseline?: boolean;
  legacyChild?: boolean;
  legacySession?: boolean;
  usageFile?: SavedUsageFile;
  usageAgeMs?: number;
  invalidSavedUsage?: Record<string, unknown>;
  launchOptions?: Record<string, unknown>;
  selectedModel?: string;
  savedMainModel?: string;
  savedVersion?: 1 | 2;
  beforeUserSwitch?: boolean | 'missing';
};

async function savingsRow($: any, on: On, fixture: SavingsFixture = {}) {
  const { incompleteUsage = false, pendingSteps = 0, legacyBaseline = false, legacyChild = false, legacySession = false, usageFile, invalidSavedUsage } = fixture;
  const state = {
    prompts: [] as string[],
    controls: {} as Record<string, string>, failWrites: false, writes: 0, prices: 0,
    usage: null as any, sessionId: 'session', usageReads: 0, receiptReads: 0, amount: '$0.18',
    denySavingsWrites: false, failControls: false, denyEnvironmentRead: false,
    denySavingsRead: false, denySessionPathRead: false, denySubagentRead: false,
    denyRoutingWrites: false, denyStatuslineWrites: false,
    startupVerdict: null as { routing_disabled: boolean; validation_failed?: boolean } | null,
    selectedModel: fixture.selectedModel ?? 'claude-opus-4-8',
    responseUsage: { input_tokens: 1, output_tokens: 1 } as any,
    priceBarrier: null as Promise<void> | null,
    writeBarrier: null as Promise<void> | null,
    stepBarrier: null as Promise<void> | null,
    stepStarted: null as (() => void) | null,
    controlReads: 0, savingsFlagReads: 0, failModelRead: false, showEstimate: true, validForMs: 24 * 60 * 60 * 1000,
    routeModel: null as string | null, routeExitCode: 0,
    stepError: null as Error | null, emitPartial: false, responseAnswer: 'done',
    saved: true, requestModel: undefined as string | undefined,
  };
  const files = new Map<string, string>();
  const initialPath = `${options.savings_usage_dir}/session.json`;
  const clock = mock.clock(on);
  const env: Record<string, unknown> = { ...options, ...fixture.launchOptions, UCODE_SESSION_ENV_FILE: '/session/env.json', UCODE_SMART_ROUTER_PYTHON: '/python' };
  on('env.get', (_, e) => {
    if (state.denyEnvironmentRead && e.name === 'ENABLE_SMART_ROUTING_V2') return { deny: 'environment unavailable' };
    if (state.denySubagentRead && e.name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY') return { deny: 'subagent routing flag unavailable' };
    if (state.denySavingsRead && e.name === 'ENABLE_SMART_ROUTING_SAVINGS') return { deny: 'savings flag unavailable' };
    if (state.denySessionPathRead && e.name === 'UCODE_SESSION_ENV_FILE') return { deny: 'session path unavailable' };
    if (e.name === 'ENABLE_SMART_ROUTING_SAVINGS') state.savingsFlagReads += 1;
    return { value: env[e.name] };
  });
  on('env.set', (_, e) => {
    if (state.denyStatuslineWrites && e.name === 'UCODE_CLAUDE_SAVINGS') return { deny: 'status line unavailable' };
    if (state.denySavingsWrites && e.name === 'ENABLE_SMART_ROUTING_SAVINGS') return { deny: 'savings write denied' };
    if (state.denyRoutingWrites && e.name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY') return { deny: 'routing write denied' };
    env[e.name] = e.value;
    return { value: undefined };
  });
  on('fs.exists', (_, e) => ({ value: files.has(e.path) || (e.path === initialPath && usageFile !== 'missing') }));
  on('fs.stat', (_, e) => {
    if (e.path === initialPath && usageFile === 'unreadable_metadata') return { deny: 'usage metadata unavailable' };
    return { value: {
      kind: 'file', size: 1, isLink: false,
      mtimeMs: usageFile === 'unknown_mtime' ? NaN : clock.now() - (files.has(e.path) ? 0 : fixture.usageAgeMs ?? 0),
    } };
  });
  on('fs.read', (_, e) => {
    if (e.path === '/session/env.savings-rendered.json') {
      state.receiptReads += 1;
      return files.has(e.path) ? { value: files.get(e.path)! } : { deny: 'no status-line reader' };
    }
    if (e.path === '/session/env.validation.json') return { value: JSON.stringify(state.startupVerdict) };
    if (e.path === '/session/env.json') {
      state.controlReads += 1;
      return { value: JSON.stringify(state.controls) };
    }
    if (files.has(e.path)) {
      state.usageReads += 1;
      return { value: files.get(e.path)! };
    }
    if (e.path === initialPath) {
      if (usageFile === 'unreadable' || usageFile === 'missing') return { deny: 'usage file unavailable' };
      if (usageFile === 'malformed') return { value: '{"version":1,"entries":[' };
    }
    return { value: JSON.stringify({
    version: usageFile === 'unsupported' ? 99 : fixture.savedVersion ?? (legacyBaseline ? 1 : 2),
    session_id: legacySession ? undefined : usageFile === 'mismatched_session' ? 'wrong-session' : 'session',
    routed_agents: usageFile === 'invalid_routed_agents' ? [''] : undefined,
    start_model: 'claude-opus-4-8',
    first_main_model: 'claude-opus-4-8',
    main_model: 'claude-opus-4-8',
    first_prompt_seen: true,
    incomplete_usage: incompleteUsage,
    pending_steps: pendingSteps,
    entries: [{
      agent: 'child', baseline: legacyBaseline ? 'claude-sonnet-4-6' : 'claude-opus-4-8', served: 'claude-sonnet-4-6',
      before_user_switch: fixture.beforeUserSwitch === 'missing' ? undefined : fixture.beforeUserSwitch ?? true,
      routed: legacyChild ? undefined : true,
      usage: invalidSavedUsage ?? { input_tokens: usageFile === 'invalid_entry' ? 'unknown' : 100, output_tokens: 10 },
    }],
  }) };
  });
  on('session.end', () => ({ sessionId: state.sessionId }));
  on('session.model', () => state.failModelRead
    ? { deny: 'model lookup unavailable' } : { value: state.selectedModel });
  on('session.id', () => ({ value: state.sessionId }));
  if (fixture.launchOptions?.autoPicker) {
    const auto = JSON.parse(String(fixture.launchOptions.autoPicker));
    const store: Record<string, unknown> = { [auto.storeKey]: fixture.savedMainModel };
    on('store.get', (_, e) => ({ value: store[e.key] }));
    on('store.set', (_, e) => { store[e.key] = e.value; return { value: undefined }; });
    on('command.register', () => ({ value: undefined }));
    on('command.run', (_, e) => {
      if (e.command === 'model' && e.args) state.selectedModel = e.args;
      return { value: { ref: 1, text: '' } };
    });
    on('session.usage', () => ({ value: { context: { window: 200000, tokens: 0 } } }));
    on('settings.read', () => ({ value: { modelOverrides: Object.fromEntries(auto.models.map((row: any) => [row.autoModel, row.model])) } }));
    on('ui.open', () => ({ value: { isPlaced: true } }));
    on('ui.close', () => ({ value: undefined }));
    on('ui.render', { component: 'Pane' }, ($, e) => $.ui.resolve(e).Box({ children: [] }));
    on('ui.toast', () => ({ value: undefined }));
  }
  on('tool.call', () => ({ result: 'ok' }));
  on('agent.spawn', (_, e) => ({ agentId: e.tool_use_id, model: e.model ?? e.parentModel }));
  on('fs.write', () => ({ value: undefined }));
  on('ui.log', () => ({ value: undefined }));
  async function priceResult(usage: any) {
    state.prices += 1;
    if (state.priceBarrier) await state.priceBarrier;
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
      savings: state.showEstimate && usage.entries.length && !usage.pending_steps ? { saved: state.saved, amount: state.amount, percent: '60%' } : null,
      valid_for_ms: state.validForMs,
    }) } };
  }
  on('process.run', async (_, e) => {
    if (e.argv.includes('--record-route-validation')) return { value: { exitCode: 0, stdout: '', stderr: '' } };
    if (!e.init?.stdin && e.argv.includes('--usage')) {
      return priceResult(JSON.parse(files.get(e.argv[e.argv.indexOf('--usage') + 1])!));
    }
    // Session controls are an external CLI boundary; the mod must survive its failure.
    if (!e.init?.stdin) {
      if (!state.failControls) state.controls.ENABLE_SMART_ROUTING_SAVINGS = String(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY);
      return { value: { exitCode: state.failControls ? 1 : 0, stdout: '', stderr: '' } };
    }
    const input = JSON.parse(e.init.stdin);
    if ('tool_input' in input) {
      return { value: { exitCode: state.routeExitCode, stderr: '', stdout: state.routeModel
        ? JSON.stringify({ model: state.routeModel, rationale: 'Fixture route' }) : '' } };
    }
    state.writes += 1;
    if (state.failWrites) return { value: { exitCode: 1, stderr: '', stdout: '{"savings":null}' } };
    if (state.writeBarrier) await state.writeBarrier;
    state.usage = JSON.parse(e.init.stdin);
    files.set(e.argv[e.argv.indexOf('--usage') + 1], e.init.stdin);
    return e.argv.includes('--no-price')
      ? { value: { exitCode: 0, stderr: '', stdout: '{"savings":null}' } }
      : priceResult(state.usage);
  });
  on('session.start', () => ({ cwd: '/session' }));
  on('prompt.submit', (_, e) => { state.prompts.push(e.text); return { text: e.text }; });
  on('turn.complete', () => ({ text: 'done' }));
  on('turn.step', async function* (_, e) {
    state.requestModel = e.model;
    state.stepStarted?.();
    if (state.stepBarrier) await state.stepBarrier;
    if (state.emitPartial) yield { kind: 'text', index: 0, text: 'partial' };
    if (state.stepError) throw state.stepError;
    return { turnId: e.turnId, index: e.index, answer: state.responseAnswer, toolUses: [], usage: state.responseUsage };
  });
  on('ui.render', { component: 'AbovePrompt' }, ($, e) => $.ui.resolve(e).Text({ children: ['theirs'] }));
  await $.session.start({ surface: 'terminal', isInteractive: fixture.interactive ?? true, cwd: '/session' });
  const row = await $.ui.mount({ plugin: 'ug-smart-router', surface: 'terminal', component: 'AbovePrompt', props: {} });
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn()).includes('$0.18')).toBe(!incompleteUsage && !pendingSteps && !legacyBaseline && !legacyChild && !legacySession && usageFile === undefined && invalidSavedUsage === undefined && (fixture.usageAgeMs ?? 0) < 30 * 24 * 60 * 60 * 1000);
  return { state, clock, row, env, files };
}

const costLineOptions = {
  ...options, savings_statusline_receipt: '/session/env.savings-rendered.json',
  savings_publication_ttl_ms: 2500,
};

test('an inspection step stopped before inference preserves complete savings', { options }, async ($, on) => {
  on('session.version', () => ({ value: { version: '2.1.325' } }));
  on('agent.list', () => ({ value: [{ id: 'slow', description: 'slow', type: 'worker', status: 'running' }] }));
  on('turn.start', (_, e) => ({ turnId: e.turnId }));
  on('turn.abort', () => ({ value: undefined }));
  const { state, clock } = await savingsRow($, on, {
    interactive: false, launchOptions: { UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_MS: '1000' },
  });
  await $.turn.complete({ answer: '', isAborted: false });
  await clock.advance(3000);
  expect(state.prompts.length).toBe(1);
  const text = state.prompts[0];
  try {
    await $.session.append({
      door: 'prompt', origin: { kind: 'plugin', name: 'ug-smart-router' }, uuid: 'inspection-prompt',
      message: { type: 'user', content: [{ type: 'text', text }] },
    });
  } catch (error) {
    // The native component harness has no transcript sink after the append hook.
    if (!String(error).includes('no implementation for session.append')) throw error;
  }
  await $.turn.start({ turnId: 'inspection', text });
  let requests = 0;
  state.stepStarted = () => { requests++; };
  for (let index = 0; index < 3; index++) {
    await $.turn.step({ turnId: 'inspection', index, messageCount: index + 1, model: state.selectedModel }).next();
  }
  await $.turn.complete({ answer: '', isAborted: true });
  await clock.advance(1);
  expect(requests).toBe(2);
  expect(state.usage.incomplete_usage).toBe(false);
  expect(state.usage.pending_steps).toBe(0);
  const entry = state.usage.entries.find((entry: any) => entry.agent === 'main');
  expect(entry).toBeDefined();
  const usage = entry.usage;
  expect(usage.input_tokens).toBe(2);
  expect(usage.output_tokens).toBe(2);
});

test('ordinary tool-loop steps save and price only at the turn boundary', { options }, async ($, on) => {
  const { state, clock } = await savingsRow($, on);
  for (const turnId of ['first', 'second']) {
    const writes = state.writes;
    const prices = state.prices;
    await $.prompt.submit({ text: turnId });
    for (let index = 0; index < 3; index += 1) {
      await $.turn.step({ turnId, index, messageCount: index + 1, model: state.selectedModel }).next();
      await clock.advance(1);
      expect(state.writes).toBe(writes);
      expect(state.prices).toBe(prices);
    }
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.writes).toBe(writes + 1);
    expect(state.prices).toBe(prices + 1);
    const mainUsage = state.usage.entries.find((entry: any) => entry.agent === 'main').usage;
    expect(mainUsage.input_tokens).toBe(turnId === 'first' ? 3 : 6);
    expect(mainUsage.output_tokens).toBe(mainUsage.input_tokens);
  }
});

function costLineReceipt(env: Record<string, unknown>, now: number): string {
  const { session_id, activation } = JSON.parse(String(env.UCODE_CLAUDE_SAVINGS));
  return JSON.stringify({ session_id, activation, rendered_at: now });
}

test('the savings introduction collapses after the cost line accepts the same session', { options: costLineOptions }, async ($, on) => {
  const { clock, row, env, files, state } = await savingsRow($, on, { launchOptions: costLineOptions });
  const segment = JSON.parse(String(env.UCODE_CLAUDE_SAVINGS));
  expect(segment.session_id).toBe('session');
  expect(segment.amount).toBe('$0.18');
  expect(segment.saved).toBe(true);
  expect(segment.compact).toBe(false);
  expect(segment.expires_at).toBeGreaterThan(clock.now());
  expect(segment.expires_at).toBeLessThanOrEqual(clock.now() + costLineOptions.savings_publication_ttl_ms);
  files.set(costLineOptions.savings_statusline_receipt, JSON.stringify({ session_id: 'another-session' }));
  await $.prompt.submit({ text: 'next' });
  await clock.advance(1000);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
  expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).compact).toBe(true);
  files.set(costLineOptions.savings_statusline_receipt, costLineReceipt(env, clock.now()));
  await clock.advance(1000);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).amount).toBe('$0.18');
  const reads = state.receiptReads;
  const redrawn = await $.ui.mount({ plugin: 'ug-smart-router', surface: 'terminal', component: 'AbovePrompt', props: {} });
  await clock.advance(1);
  expect(JSON.stringify(await redrawn.drawn())).not.toContain('$0.18');
  expect(state.receiptReads).toBe(reads);
  state.controls = { ENABLE_SMART_ROUTING_SAVINGS: '0' };
  await clock.advance(1000);
  expect(env.UCODE_CLAUDE_SAVINGS).toBeUndefined();
});

test('missing readers and denied publication keep the full savings fallback', { options: costLineOptions }, async ($, on) => {
  const { state, clock, row, env, files } = await savingsRow($, on, { launchOptions: costLineOptions });
  await $.prompt.submit({ text: 'next' });
  await clock.advance(1000);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
  files.set(costLineOptions.savings_statusline_receipt, costLineReceipt(env, clock.now()));
  state.denyStatuslineWrites = true;
  const oldLease = JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).expires_at;
  await clock.advance(4000);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
  expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).expires_at).toBe(oldLease);
  expect(oldLease).toBeLessThan(clock.now());
});

for (const failure of ['removed', 'stale', 'future']) {
  test('a ' + failure + ' reader receipt restores the full savings fallback', { options: costLineOptions }, async ($, on) => {
    const { clock, row, env, files } = await savingsRow($, on, { launchOptions: costLineOptions });
    await $.prompt.submit({ text: 'next' });
    await clock.advance(1000);
    files.set(costLineOptions.savings_statusline_receipt, costLineReceipt(env, clock.now()));
    await clock.advance(1000);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    if (failure === 'removed') files.delete(costLineOptions.savings_statusline_receipt);
    if (failure === 'stale') files.set(costLineOptions.savings_statusline_receipt, costLineReceipt(env, clock.now() - 60000));
    if (failure === 'future') files.set(costLineOptions.savings_statusline_receipt, costLineReceipt(env, clock.now() + 60000));
    await clock.advance(6000);
    expect(JSON.stringify(await row.drawn())).toContain('$0.18');
    files.set(costLineOptions.savings_statusline_receipt, costLineReceipt(env, clock.now()));
    await clock.advance(1000);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  });
}

for (const visitOtherSession of [false, true]) {
  test('resume requires a new reader receipt' + (visitOtherSession ? ' after another session' : ''), { options: costLineOptions }, async ($, on) => {
    const { state, clock, row, env, files } = await savingsRow($, on, { launchOptions: costLineOptions });
    await $.prompt.submit({ text: 'next' });
    await clock.advance(1000);
    const previous = JSON.parse(costLineReceipt(env, clock.now()));
    files.set(costLineOptions.savings_statusline_receipt, JSON.stringify(previous));
    await clock.advance(1000);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    await $.session.end({ reason: 'resume', sessionId: 'session' });
    if (visitOtherSession) {
      state.sessionId = 'other-session';
      await $.prompt.submit({ text: 'other task' });
      await $.session.end({ reason: 'resume', sessionId: state.sessionId });
      state.sessionId = 'session';
    }
    await $.prompt.submit({ text: 'resume task' });
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(JSON.stringify(await row.drawn())).toContain('$0.18');
    await $.prompt.submit({ text: 'next resumed task' });
    // Even a recent receipt for this ID must belong to its current activation.
    files.set(costLineOptions.savings_statusline_receipt, JSON.stringify({ ...previous, rendered_at: clock.now() }));
    await clock.advance(1000);
    expect(JSON.stringify(await row.drawn())).toContain('$0.18');
    files.set(costLineOptions.savings_statusline_receipt, costLineReceipt(env, clock.now()));
    await clock.advance(1000);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  });
}

for (const timing of ['foreground', 'before completion', 'after completion']) {
  const background = timing !== 'foreground';
  test(background ? `background steps starting ${timing} refresh the compact cost line` : 'a running cost line stays compact across a long request', { options: costLineOptions }, async ($, on) => {
    const { state, clock, row, env, files } = await savingsRow($, on, { launchOptions: costLineOptions });
    await $.prompt.submit({ text: 'next' });
    const read = () => {
      if (env.UCODE_CLAUDE_SAVINGS && JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).compact) {
        files.set(costLineOptions.savings_statusline_receipt, costLineReceipt(env, clock.now()));
      }
    };
    await clock.advance(1000);
    read();
    await clock.advance(1000);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    state.routeModel = 'claude-sonnet-4-6';
    const child = background ? await spawnChild($, 'background-child', state.selectedModel) : undefined;
    if (timing === 'after completion') {
      await $.turn.complete({ answer: 'parent finished before the child request', isAborted: false });
    }
    let release!: () => void;
    state.stepBarrier = new Promise<void>(resolve => { release = resolve; });
    const started = new Promise<void>(resolve => { state.stepStarted = resolve; });
    const request = $.turn.step({ turnId: 'long-request', index: 0, messageCount: 1,
      model: child ? state.routeModel : state.selectedModel,
      ...(child ? { agentId: child.agentId } : {}),
    }).next();
    await started;
    try {
      for (let elapsed = 0; elapsed < 8000; elapsed += 2000) {
        await clock.advance(2000);
        read();
        expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
        if (elapsed === 2000 && timing !== 'after completion') {
          // Another turn may finish and save while a background request is pending.
          await $.turn.complete({ answer: 'other turn finished', isAborted: false });
          await clock.advance(1);
        }
      }
    } finally {
      release();
      await request;
    }
    // A background child can finish after the parent's last turn.complete.
    if (!background) await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.usage.pending_steps).toBe(0);
    expect(state.usage.entries.find((entry: any) => entry.agent === (child ? child.agentId : 'main')).usage.output_tokens).toBe(1);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).amount).toBe('$0.18');
    expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).pending).toBe(false);
    if (child) {
      state.stepBarrier = null;
      // Native can make a main-thread side request after the user's turn is complete.
      await $.turn.step({ turnId: 'post-turn-side-request', index: 0, messageCount: 2,
        model: state.selectedModel,
      }).next();
      await clock.advance(1);
      state.amount = '$0.27';
      await $.turn.step({ turnId: 'long-request', index: 1, messageCount: 2,
        model: state.routeModel, agentId: child.agentId,
      }).next();
      await clock.advance(1);
      expect(state.usage.entries.find((entry: any) => entry.agent === child.agentId).usage.output_tokens).toBe(2);
      expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).pending).toBe(false);
      expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).amount).toBe('$0.27');
    }
    await clock.advance(6000);
    expect(JSON.stringify(await row.drawn())).toContain(child ? '$0.27' : '$0.18');
  });
}

test('a quick off/on needs a new introduction and reader receipt', { options: costLineOptions }, async ($, on) => {
  const { clock, row, env, files } = await savingsRow($, on, { launchOptions: costLineOptions });
  await $.prompt.submit({ text: 'next' });
  await clock.advance(1000);
  const previous = costLineReceipt(env, clock.now());
  files.set(costLineOptions.savings_statusline_receipt, previous);
  await clock.advance(1000);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  await $.command.run({ command: 'smart-router', args: 'off' });
  await $.command.run({ command: 'smart-router', args: 'on' });
  await clock.advance(1);
  expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).compact).toBe(false);
  await $.prompt.submit({ text: 'continue after enabling' });
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1000);
  // Even the still-fresh receipt from before OFF cannot hide this introduction.
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
  await $.prompt.submit({ text: 'next after the introduction' });
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1000);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
  files.set(costLineOptions.savings_statusline_receipt, costLineReceipt(env, clock.now()));
  await clock.advance(1000);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  // An already-enabled ON is not another activation.
  const activation = JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).activation;
  await $.command.run({ command: 'smart-router', args: 'on' });
  await clock.advance(1);
  expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).activation).toBe(activation);
  expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).compact).toBe(true);
});

test('off then on restores the banner when the compact reader has stopped', { options: costLineOptions }, async ($, on) => {
  const { state, clock, row, env, files } = await savingsRow($, on, { launchOptions: costLineOptions });
  await $.prompt.submit({ text: 'next' });
  await clock.advance(1000);
  files.set(costLineOptions.savings_statusline_receipt, costLineReceipt(env, clock.now()));
  await clock.advance(1000);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  await $.command.run({ command: 'smart-router', args: 'off' });
  await $.turn.step({ turnId: 'off', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(env.UCODE_CLAUDE_SAVINGS).toBeUndefined();
  files.delete(costLineOptions.savings_statusline_receipt);
  await clock.advance(6000);
  await $.command.run({ command: 'smart-router', args: 'on' });
  await $.prompt.submit({ text: 'continue' });
  await $.turn.step({ turnId: 'on', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
  expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).pending).toBe(false);
});

for (const interruption of ['off', 'missing estimate']) {
  test('a ' + interruption + ' interval requires a fresh reader before hiding savings', { options: costLineOptions }, async ($, on) => {
    const { state, clock, row, env, files } = await savingsRow($, on, { launchOptions: costLineOptions });
    await $.prompt.submit({ text: 'next' });
    await clock.advance(1000);
    files.set(costLineOptions.savings_statusline_receipt, costLineReceipt(env, clock.now()));
    await clock.advance(1000);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    if (interruption === 'off') {
      state.controls = { ENABLE_SMART_ROUTING_SAVINGS: '0' };
    } else {
      state.showEstimate = false;
      await $.turn.step({ turnId: 'no-estimate', index: 0, messageCount: 1, model: state.selectedModel }).next();
      await $.turn.complete({ answer: 'done', isAborted: false });
    }
    await clock.advance(6000);
    expect(env.UCODE_CLAUDE_SAVINGS).toBeUndefined();
    state.controls = {};
    state.showEstimate = true;
    await $.turn.step({ turnId: 'recovered', index: 0, messageCount: 2, model: state.selectedModel }).next();
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(JSON.stringify(await row.drawn())).toContain('$0.18');
    if (interruption === 'off') await $.prompt.submit({ text: 'next after enabling' });
    files.set(costLineOptions.savings_statusline_receipt, costLineReceipt(env, clock.now()));
    await clock.advance(1000);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  });
}

test('the full banner retains the last completed estimate during a request', { options }, async ($, on) => {
  const { state, clock } = await savingsRow($, on);
  let release!: () => void;
  state.stepBarrier = new Promise<void>(resolve => { release = resolve; });
  const started = new Promise<void>(resolve => { state.stepStarted = resolve; });
  const request = $.turn.step({ turnId: 'pending', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await started;
  try {
    const row = await $.ui.mount({ plugin: 'ug-smart-router', surface: 'terminal', component: 'AbovePrompt', props: {} });
    await clock.advance(6000);
    expect(JSON.stringify(await row.drawn())).toContain('$0.18');
  } finally {
    release();
    await request;
  }
});

test('reader loss restores the last completed estimate during a request', { options: costLineOptions }, async ($, on) => {
  const { state, clock, row, env, files } = await savingsRow($, on, { launchOptions: costLineOptions });
  await $.prompt.submit({ text: 'next' });
  await clock.advance(1000);
  files.set(costLineOptions.savings_statusline_receipt, costLineReceipt(env, clock.now()));
  await clock.advance(1000);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  let release!: () => void;
  state.stepBarrier = new Promise<void>(resolve => { release = resolve; });
  const started = new Promise<void>(resolve => { state.stepStarted = resolve; });
  const request = $.turn.step({ turnId: 'pending', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await started;
  try {
    files.delete(costLineOptions.savings_statusline_receipt);
    await clock.advance(6000);
    expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).pending).toBe(true);
    expect(JSON.stringify(await row.drawn())).toContain('$0.18');
  } finally {
    release();
    await request;
  }
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
});

test('clear removes a valid cost-line estimate', { options: costLineOptions }, async ($, on) => {
  const { state, clock, env } = await savingsRow($, on, { launchOptions: costLineOptions });
  await $.prompt.submit({ text: 'next' });
  await clock.advance(1000);
  expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).amount).toBe('$0.18');
  expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).compact).toBe(true);
  await $.session.end({ reason: 'clear', sessionId: 'session' });
  state.sessionId = 'new-session';
  await clock.advance(1);
  expect(env.UCODE_CLAUDE_SAVINGS).toBeUndefined();
});

async function spawnChild($: any, id: string, parent: string, model?: string) {
  await $.tool.call({
    tool: 'Agent', tool_use_id: id, prompt: 'Inspect the parser.',
    description: 'Inspect parser', subagent_type: 'general-purpose',
    ...(model ? { model } : {}),
  });
  return $.agent.spawn({
    tool_use_id: id, prompt: 'Inspect the parser.', description: 'Inspect parser',
    subagentType: 'general-purpose', parentModel: parent, model,
    provider: { plugin: 'engine', tier: 'core' }, background: true, fork: false,
    name: id, permissionMode: 'default', parentAgentId: 'main', cwd: '/session',
  });
}

test('saved off/on controls restore a mounted savings row only while its rates are valid', { options }, async ($, on) => {
  const { state, clock, row } = await savingsRow($, on);
  state.controls = { ENABLE_SMART_ROUTING_SAVINGS: '0' };
  await clock.advance(1000);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  state.controls = {};
  await clock.advance(1000);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');

  state.validForMs = 1000;
  await $.turn.step({ turnId: 'expiring', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
  const usage = JSON.stringify(state.usage);
  const prices = state.prices;
  await clock.advance(2000);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  expect(JSON.stringify(state.usage)).toBe(usage);
  expect(state.prices).toBe(prices);
  const reads = state.controlReads;
  await clock.advance(3000);
  expect(state.controlReads).toBe(reads);

  state.validForMs = 10000;
  await $.turn.step({ turnId: 'fresh', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
  expect(state.usage.entries.find((entry: any) => entry.agent === 'main').usage.input_tokens).toBe(2);
});

test('a delayed price result cannot display an estimate past its validity', { options }, async ($, on) => {
  const { state, clock, row } = await savingsRow($, on);
  state.validForMs = 1000;
  let release!: () => void;
  state.priceBarrier = new Promise<void>(resolve => { release = resolve; });
  await $.turn.step({ turnId: 'delayed', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.writes).toBe(2);
  const usage = JSON.stringify(state.usage);
  await clock.advance(2000);
  release();
  state.priceBarrier = null;
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  expect(JSON.stringify(state.usage)).toBe(usage);
});

test('a request model override keeps the selected main model and child baseline', { options }, async ($, on) => {
  const { state, clock } = await savingsRow($, on);
  await $.turn.step({ turnId: 'turn', index: 0, messageCount: 1, model: 'claude-haiku-4-5' }).next();
  state.routeModel = 'claude-sonnet-4-6';
  await spawnChild($, 'child-2', state.selectedModel);
  await $.turn.step({
    turnId: 'child-turn', index: 0, messageCount: 1, model: 'claude-sonnet-4-6', agentId: 'child-2',
  }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.main_model).toBe('claude-opus-4-8');
  expect(state.usage.user_switched).toBe(false);
  expect(state.usage.entries.find((entry: any) => entry.agent === 'child-2')).toEqual({
    agent: 'child-2', baseline: 'claude-opus-4-8', served: 'claude-sonnet-4-6',
    before_user_switch: true, routed: true,
    usage: { input_tokens: 1, output_tokens: 1, cache_creation_input_tokens: 0, cache_read_input_tokens: 0 },
  });
});

test('a failed usage write removes the stale estimate until a later write succeeds', { options: costLineOptions }, async ($, on) => {
  const { state, clock, row, env, files } = await savingsRow($, on, { launchOptions: costLineOptions });
  const priced = state.prices;
  const writes = state.writes;
  const usagePath = `${options.savings_usage_dir}/session.json`;
  const savedUsage = files.get(usagePath);
  state.failWrites = true;
  await $.turn.step({ turnId: 'turn', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.writes).toBeGreaterThan(writes);
  expect(files.get(usagePath)).toBe(savedUsage);
  expect(state.prices).toBe(priced);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  expect(env.UCODE_CLAUDE_SAVINGS).toBeUndefined();

  state.failWrites = false;
  await $.turn.complete({ answer: 'retry', isAborted: false });
  await clock.advance(1);
  expect(state.prices).toBe(priced + 1);
  expect(JSON.parse(files.get(usagePath)!).entries.find((entry: any) => entry.agent === 'main').usage.output_tokens).toBe(1);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
  expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).amount).toBe('$0.18');
});


test('a pending price cannot restore an estimate after a newer save fails', { options }, async ($, on) => {
  const { state, clock, row } = await savingsRow($, on);
  let release!: () => void;
  state.priceBarrier = new Promise<void>(resolve => { release = resolve; });
  try {
    await $.turn.step({ turnId: 'pending', index: 0, messageCount: 1, model: state.selectedModel }).next();
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    state.failWrites = true;
    await $.turn.step({ turnId: 'failed', index: 0, messageCount: 1, model: state.selectedModel }).next();
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  } finally {
    state.priceBarrier = null;
    release();
  }
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  state.failWrites = false;
  await $.turn.complete({ answer: 'retry', isAborted: false });
  await clock.advance(1);
  expect(state.usage.entries.find((entry: any) => entry.agent === 'main').usage.input_tokens).toBe(2);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
});

test('a background child observes a model switch before another parent request' , { options }, async ($, on) => {
  const { state, clock } = await savingsRow($, on);
  state.routeModel = 'claude-haiku-4-5';
  await spawnChild($, 'background-child', state.selectedModel);
  state.selectedModel = 'claude-sonnet-4-6';
  await $.turn.step({
    turnId: 'child-turn', index: 1, messageCount: 2, model: 'claude-haiku-4-5', agentId: 'background-child',
  }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.main_model).toBe('claude-sonnet-4-6');
  expect(state.usage.user_switched).toBe(true);
  expect(state.usage.entries.find((entry: any) => entry.agent === 'child').before_user_switch).toBe(true);
  expect(state.usage.entries.find((entry: any) => entry.agent === 'background-child')).toEqual({
    agent: 'background-child', baseline: 'claude-sonnet-4-6', served: 'claude-haiku-4-5',
    before_user_switch: false, routed: true,
    usage: { input_tokens: 1, output_tokens: 1, cache_creation_input_tokens: 0, cache_read_input_tokens: 0 },
  });
});

for (const agentId of [undefined, 'background-child']) {
  test(`a failed model lookup after a switch hides ${agentId ? 'child' : 'main'} savings`, { options }, async ($, on) => {
    const { state, clock, row } = await savingsRow($, on);
    state.routeModel = 'claude-haiku-4-5';
    if (agentId) await spawnChild($, agentId, state.selectedModel);
    state.selectedModel = 'claude-sonnet-4-6';
    state.failModelRead = true;
    const result = await $.turn.step({
      turnId: 'unknown-selection', index: 0, messageCount: 1, model: 'claude-haiku-4-5', agentId,
    }).next();
    expect(result.value.answer).toBe('done');
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.usage.incomplete_usage).toBe(true);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');

    state.failModelRead = false;
    await $.turn.step({
      turnId: 'known-selection', index: 0, messageCount: 1, model: 'claude-haiku-4-5', agentId,
    }).next();
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.usage.incomplete_usage).toBe(true);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    expect(state.usage.entries.find((entry: any) => entry.agent === 'child').usage.input_tokens).toBe(100);
  });
}

test('child steps retain a model switch while accounting is off', { options }, async ($, on) => {
  const { state, clock } = await savingsRow($, on);
  state.controls = { ENABLE_SMART_ROUTING_SAVINGS: '0' };
  state.selectedModel = 'claude-sonnet-4-6';
  await $.turn.step({
    turnId: 'off-turn', index: 0, messageCount: 1, model: 'claude-haiku-4-5', agentId: 'off-child',
  }).next();
  state.controls = {};
  state.selectedModel = 'claude-opus-4-8';
  await $.turn.step({
    turnId: 'on-turn', index: 0, messageCount: 1, model: 'claude-sonnet-4-6', agentId: 'on-child',
  }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.user_switched).toBe(true);
  expect(state.usage.entries.some((entry: any) => entry.agent === 'off-child')).toBe(false);
  expect(state.usage.entries.find((entry: any) => entry.agent === 'on-child').before_user_switch).toBe(false);
});

for (const [label, usage] of [['missing', undefined], ['empty', {}]] as const) {
for (const agentId of [undefined, 'child-without-usage']) {
  test(`${label} ${agentId ? 'child' : 'main'} usage keeps the estimate hidden after later flushes`, { options }, async ($, on) => {
    const { state, clock, row } = await savingsRow($, on);
    state.responseUsage = usage;
    await $.turn.step({ turnId: 'missing', index: 0, messageCount: 1, model: 'claude-sonnet-4-6', agentId }).next();
    await clock.advance(1);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.usage.incomplete_usage).toBe(true);
    state.responseUsage = { input_tokens: 1, output_tokens: 1 };
    await $.turn.step({ turnId: 'later', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.usage.incomplete_usage).toBe(true);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    state.controls = { ENABLE_SMART_ROUTING_SAVINGS: '0' };
    await clock.advance(1000);
    state.controls = {};
    await clock.advance(1000);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  });
}
}

test('an incomplete saved snapshot remains hidden after module initialization', { options }, async ($, on) => {
  const { state, clock, row } = await savingsRow($, on, { incompleteUsage: true });
  await $.turn.step({ turnId: 'later', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.incomplete_usage).toBe(true);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
});

test('untracked missing usage does not invalidate an enabled estimate', { options }, async ($, on) => {
  const { state, clock, row } = await savingsRow($, on);
  state.controls = { ENABLE_SMART_ROUTING_SAVINGS: '0' };
  state.responseUsage = undefined;
  await $.turn.step({ turnId: 'off', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
  state.controls = {};
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.incomplete_usage === true).toBe(false);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
});

test('an in-flight price result cannot restore an estimate after missing usage', { options }, async ($, on) => {
  const { state, clock, row } = await savingsRow($, on);
  let release!: () => void;
  state.priceBarrier = new Promise<void>(resolve => { release = resolve; });
  await $.turn.step({ turnId: 'priced', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.writes).toBe(2);
  state.responseUsage = undefined;
  await $.turn.step({ turnId: 'missing', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
  release();
  state.priceBarrier = null;
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.incomplete_usage).toBe(true);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
});


test('savings refresh stops without an estimate and restarts after pricing recovers', { options }, async ($, on) => {
  const { state, clock, row } = await savingsRow($, on);
  state.showEstimate = false;
  await $.turn.step({ turnId: 'no-price', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  const reads = state.controlReads;
  await clock.advance(3000);
  expect(state.controlReads).toBe(reads);

  state.showEstimate = true;
  await $.turn.step({ turnId: 'priced', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
  state.controls = { ENABLE_SMART_ROUTING_SAVINGS: '0' };
  await clock.advance(1000);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
});

test('session end cancels savings refresh', { options }, async ($, on) => {
  const { state, clock } = await savingsRow($, on);
  await $.session.end({ reason: 'prompt_input_exit' });
  await clock.advance(1);
  const reads = state.controlReads;
  await clock.advance(3000);
  expect(state.controlReads).toBe(reads);
});

test('a saved off toggle during a request prevents later accounting', { options }, async ($, on) => {
  const { state, clock } = await savingsRow($, on);
  let release!: () => void;
  const started = new Promise<void>(resolve => { state.stepStarted = resolve; });
  state.stepBarrier = new Promise<void>(resolve => { release = resolve; });
  const request = $.turn.step({
    turnId: 'in-flight', index: 0, messageCount: 1, model: 'claude-sonnet-4-6', agentId: 'off-child',
  }).next();
  await started;
  state.controls = { ENABLE_SMART_ROUTING_SAVINGS: '0' };
  release();
  await request;
  state.stepBarrier = null;
  state.controls = {};
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.entries.some((entry: any) => entry.agent === 'off-child')).toBe(false);
  expect(state.usage.pending_steps).toBe(0);
  expect(state.usage.incomplete_usage).toBe(false);
});

for (const failed of [false, true]) {
  test('a ' + (failed ? 'failed' : 'empty') + ' route keeps pinned child usage without routing credit', { options }, async ($, on) => {
    const { state, clock } = await savingsRow($, on);
    state.routeExitCode = failed ? 1 : 0;
    const child = await spawnChild($, 'pinned-child', state.selectedModel, 'claude-haiku-4-5');
    expect(child.model).toBe('claude-haiku-4-5');
    await $.turn.step({
      turnId: 'pinned', index: 0, messageCount: 1, model: child.model, agentId: child.agentId,
    }).next();
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.usage.entries.find((entry: any) => entry.agent === child.agentId)).toEqual({
      agent: 'pinned-child', baseline: 'claude-haiku-4-5', served: 'claude-haiku-4-5',
      before_user_switch: true, routed: false,
      usage: { input_tokens: 1, output_tokens: 1, cache_creation_input_tokens: 0, cache_read_input_tokens: 0 },
    });
  });
}

test('legacy child usage without routing attribution is retained and hides the estimate', { options }, async ($, on) => {
  const { state, clock, row } = await savingsRow($, on, { legacyChild: true });
  await $.turn.step({ turnId: 'later', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.incomplete_usage).toBe(true);
  expect(state.usage.entries.find((entry: any) => entry.agent === 'child').usage.input_tokens).toBe(100);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
});

for (const agentId of [undefined, 'interrupted-child']) {
  for (const name of ['Error', 'AbortError']) {
    test(name + ' on a ' + (agentId ? 'child' : 'main') + ' step preserves the error and hides unknown usage', { options }, async ($, on) => {
      const { state, clock, row } = await savingsRow($, on);
      state.stepError = new Error('Request interrupted');
      state.stepError.name = name;
      // Native converts a failed hook into a HooksError. Savings must preserve that failure.
      state.controls = { ENABLE_SMART_ROUTING_SAVINGS: '0' };
      let controlError: any;
      try {
        await $.turn.step({ turnId: 'control', index: 0, messageCount: 1, model: 'claude-sonnet-4-6', agentId }).next();
      } catch (caught) {
        controlError = caught;
      }
      expect(String(controlError)).toContain('no implementation for turn.step');
      expect(state.usage.incomplete_usage).toBe(false);
      state.controls = {};
      let error: any;
      try {
        await $.turn.step({ turnId: 'failed', index: 0, messageCount: 1, model: 'claude-sonnet-4-6', agentId }).next();
      } catch (caught) {
        error = caught;
      }
      expect(String(error)).toBe(String(controlError));
      await $.turn.complete({ answer: '', isAborted: true });
      await clock.advance(1);
      expect(state.usage.incomplete_usage).toBe(true);
      expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
      state.stepError = null;
      await $.turn.step({ turnId: 'later', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
      await $.turn.complete({ answer: 'done', isAborted: false });
      await clock.advance(1);
      expect(state.usage.incomplete_usage).toBe(true);
      expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    });
  }
}

test('cancelling a streamed step without final usage hides the estimate', { options }, async ($, on) => {
  const { state, clock, row } = await savingsRow($, on);
  state.emitPartial = true;
  const step = $.turn.step({ turnId: 'cancelled', index: 0, messageCount: 1, model: 'claude-opus-4-8' });
  expect((await step.next()).value).toEqual({ kind: 'text', index: 0, text: 'partial' });
  await step.return(undefined);
  await $.turn.complete({ answer: '', isAborted: true });
  await clock.advance(1);
  expect(state.usage.incomplete_usage).toBe(true);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
});

for (const measured of [false, true]) {
  test('an empty aborted response with ' + (measured ? 'explicit zero' : 'absent') + ' usage preserves accounting uncertainty', { options }, async ($, on) => {
    const { state, clock, row } = await savingsRow($, on);
    state.responseAnswer = '';
    state.responseUsage = measured ? { input_tokens: 0, output_tokens: 0 } : undefined;
    await $.turn.step({ turnId: 'aborted', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
    await $.turn.complete({ answer: '', isAborted: true });
    await clock.advance(1);
    expect(state.usage.incomplete_usage).toBe(!measured);
    expect(JSON.stringify(await row.drawn()).includes('$0.18')).toBe(measured);
  });
}


test('denied savings writes preserve native toggles and rollback', { options }, async ($, on) => {
  const { state, env, clock, row } = await savingsRow($, on);
  state.denySavingsWrites = true;
  const entries = JSON.stringify(state.usage.entries);
  for (const action of ['off', 'on']) {
    expect((await $.command.run({ command: 'smart-router', args: action })).text).toBe(`Smart Router is ${action}`);
    expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe(action === 'on' ? '1' : '0');
    expect(env.ENABLE_SMART_ROUTER_ORCHESTRATOR).toBe(action === 'on' ? '1' : '0');
    if (action === 'off') {
      // An absent control override falls back to the optional flag whose write was denied.
      state.controls = {};
      expect(env.ENABLE_SMART_ROUTING_SAVINGS).toBe('1');
      await clock.advance(1000);
      const rendered = JSON.stringify(await row.drawn());
      expect(rendered).toContain(' OFF ');
      expect(rendered).not.toContain('$0.18');
      await $.turn.step({ turnId: 'off', index: 0, messageCount: 1, model: state.selectedModel }).next();
      await $.turn.complete({ answer: 'done', isAborted: false });
      await clock.advance(1);
      expect(JSON.stringify(state.usage.entries)).toBe(entries);
      expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    }
  }
  const body = env.CLAUDE_CODE_EXTRA_BODY;
  state.failControls = true;
  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toContain('Could not update Smart Router');
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
  expect(env.ENABLE_SMART_ROUTER_ORCHESTRATOR).toBe('1');
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(body);
});

test('an unreadable environment preserves orchestration and recorded usage', { options }, async ($, on) => {
  let invalidations = 0;
  on('ui.invalidate', { event: 'tool.describe' }, () => {
    invalidations += 1;
    return { value: undefined };
  });
  const { state, env, clock, row } = await savingsRow($, on);
  invalidations = 0;
  for (const denied of [true, false]) {
    state.denyEnvironmentRead = denied;
    for (const agentId of [undefined, 'child']) {
      const result = await $.turn.step({
        turnId: 'environment', index: 0, messageCount: 1,
        model: agentId ? 'claude-sonnet-4-6' : 'claude-opus-4-8', agentId,
      }).next();
      expect(result.value.answer).toBe('done');
    }
    expect(invalidations).toBe(0);
  }
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.entries.find((entry: any) => entry.agent === 'main').usage.input_tokens).toBe(2);
  expect(state.usage.entries.find((entry: any) => entry.agent === 'child').usage.input_tokens).toBe(102);
  expect(JSON.stringify(await row.drawn())).toContain('$0.18');
  env.ENABLE_SMART_ROUTER_ORCHESTRATOR = '0';
  await $.turn.step({ turnId: 'disabled', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
  expect(invalidations).toBe(1);
});

test('known full routing preserves accounting when the subagent flag is unreadable', { options }, async ($, on) => {
  const { state, env, clock } = await savingsRow($, on);
  env.ENABLE_SMART_ROUTING_V2 = '1';
  env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY = '0';
  state.denySubagentRead = true;
  const result = await $.turn.step({ turnId: 'full-routing', index: 0, messageCount: 1, model: state.selectedModel }).next();
  expect(result.value.answer).toBe('done');
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.entries.find((entry: any) => entry.agent === 'main').usage.input_tokens).toBe(1);
  expect(state.usage.incomplete_usage).toBe(false);
});

for (const reason of ['clear', 'resume'] as const) {
  test(reason + ' starts distinct session totals without old baselines or unknown usage', { options }, async ($, on) => {
    const { state, clock, row } = await savingsRow($, on, { incompleteUsage: true });
    state.selectedModel = 'claude-sonnet-4-6';
    await $.turn.step({ turnId: 'old', index: 0, messageCount: 1, model: state.selectedModel }).next();
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.usage.user_switched).toBe(true);
    const writes = state.writes;
    await $.session.end({ reason, sessionId: state.sessionId });
    await $.turn.complete({ answer: 'late completion', isAborted: false });
    await clock.advance(1);
    expect(state.writes).toBe(writes);
    state.sessionId = 'new-session';
    state.selectedModel = 'claude-haiku-4-5';
    await $.prompt.submit({ text: 'Next session task.' });
    await clock.advance(1);
    expect(state.usage).toEqual({
      version: 2, session_id: 'new-session', start_model: state.selectedModel,
      main_model: null, first_main_model: null, first_prompt_seen: true,
      user_switched: false, incomplete_usage: false, pending_steps: 0, routed_agents: [], entries: [],
    });
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    await $.turn.step({ turnId: 'new', index: 0, messageCount: 1, model: state.selectedModel }).next();
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.usage.entries.length).toBe(1);
    expect(state.usage.entries[0].baseline).toBe(state.selectedModel);
    expect(state.usage.entries[0].usage.input_tokens).toBe(1);
    expect(state.usage.incomplete_usage).toBe(false);
  });
}

test('process exit saves accepted usage after OFF without waiting for an optional price', { options }, async ($, on) => {
  const { state, clock, files } = await savingsRow($, on);
  let release!: () => void;
  state.priceBarrier = new Promise<void>(resolve => { release = resolve; });
  await $.turn.step({ turnId: 'first', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.entries.find((entry: any) => entry.agent === 'main').usage.input_tokens).toBe(1);
  await $.turn.step({ turnId: 'last', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  state.controls.ENABLE_SMART_ROUTING_SAVINGS = '0';
  let ended = false;
  const ending = $.session.end({ reason: 'prompt_input_exit', sessionId: state.sessionId })
    .then(() => { ended = true; });
  try {
    await clock.advance(1);
    expect(ended).toBe(true);
  } finally {
    state.priceBarrier = null;
    release();
    await ending;
  }
  const saved = JSON.parse(files.get(`${options.savings_usage_dir}/session.json`)!);
  expect(saved.entries.find((entry: any) => entry.agent === 'main').usage.input_tokens).toBe(2);
  expect(saved.entries.find((entry: any) => entry.agent === 'child').usage.input_tokens).toBe(100);
  expect(saved.start_model).toBe('claude-opus-4-8');
  expect(saved.first_main_model).toBe('claude-opus-4-8');
});

test('process exit records an admitted request that has not completed', { options }, async ($, on) => {
  const { state, clock, files } = await savingsRow($, on);
  let release!: () => void;
  const started = new Promise<void>(resolve => { state.stepStarted = resolve; });
  state.stepBarrier = new Promise<void>(resolve => { release = resolve; });
  const request = $.turn.step({ turnId: 'pending-exit', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await started;
  try {
    await $.session.end({ reason: 'prompt_input_exit', sessionId: state.sessionId });
    const saved = JSON.parse(files.get(`${options.savings_usage_dir}/session.json`)!);
    expect(saved.pending_steps).toBe(1);
    expect(saved.entries[0].usage.input_tokens).toBe(100);
  } finally {
    release();
    await request;
  }
  await clock.advance(1);
  const completed = JSON.parse(files.get(`${options.savings_usage_dir}/session.json`)!);
  expect(completed.pending_steps).toBe(0);
  expect(completed.entries.find((entry: any) => entry.agent === 'main').usage.input_tokens).toBe(1);
});

test('reloading the same identified session preserves totals and accounting uncertainty' , { options }, async ($, on) => {
  const { state, clock, row } = await savingsRow($, on, { incompleteUsage: true });
  const saved = JSON.stringify(state.usage);
  await $.session.end({ reason: 'other' });
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/session' });
  await clock.advance(1);
  expect(JSON.stringify(state.usage)).toBe(saved);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
});

test('unidentified legacy session totals remain retained but cannot claim an estimate', { options }, async ($, on) => {
  const { state, row } = await savingsRow($, on, { legacySession: true });
  expect(state.usage.incomplete_usage).toBe(true);
  expect(state.usage.entries[0].usage.input_tokens).toBe(100);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
});

for (const metered of [true, false]) {
  test('an old ' + (metered ? 'metered' : 'unmetered') + ' request cannot alter a new session', { options }, async ($, on) => {
    const { state, clock, files } = await savingsRow($, on);
    let release!: () => void;
    const started = new Promise<void>(resolve => { state.stepStarted = resolve; });
    state.stepBarrier = new Promise<void>(resolve => { release = resolve; });
    const old = $.turn.step({ turnId: 'old', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
    await started;
    await $.session.end({ reason: 'clear' });
    state.sessionId = 'new-session';
    await $.prompt.submit({ text: 'Next session task.' });
    await clock.advance(1);
    state.responseUsage = metered ? { input_tokens: 99, output_tokens: 99 } : undefined;
    release();
    await old;
    state.stepBarrier = null;
    state.responseUsage = { input_tokens: 1, output_tokens: 1 };
    await $.turn.step({ turnId: 'new', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.usage.session_id).toBe('new-session');
    expect(state.usage.incomplete_usage).toBe(false);
    expect(state.usage.entries.length).toBe(1);
    expect(state.usage.entries[0].usage.input_tokens).toBe(1);
    const ended = JSON.parse(files.get(`${options.savings_usage_dir}/session.json`)!);
    expect(ended.pending_steps).toBe(0);
    expect(ended.incomplete_usage).toBe(!metered);
    expect(ended.entries.find((entry: any) => entry.agent === 'main')?.usage.input_tokens).toBe(metered ? 99 : undefined);
  });
}

for (const transition of ['clear', 'same-session resume', 'cross-session resume']) {
  for (const pending of ['price', 'save'] as const) {
    test(transition + ' retains both old updates while a ' + pending + ' is pending', { options }, async ($, on) => {
      const { state, clock, row, files } = await savingsRow($, on);
      let release!: () => void;
      const barrier = new Promise<void>(resolve => { release = resolve; });
      if (pending === 'price') state.priceBarrier = barrier;
      else state.writeBarrier = barrier;
      await $.turn.step({ turnId: 'old-first', index: 0, messageCount: 1, model: state.selectedModel }).next();
      await $.turn.complete({ answer: 'done', isAborted: false });
      await clock.advance(1);
      await $.turn.step({ turnId: 'old-second', index: 0, messageCount: 1, model: state.selectedModel }).next();
      await $.turn.complete({ answer: 'done', isAborted: false });
      await $.session.end({ reason: transition === 'clear' ? 'clear' : 'resume', sessionId: state.sessionId });
      const same = transition === 'same-session resume';
      if (!same) state.sessionId = 'new-session';
      let submitted = false;
      const start = $.prompt.submit({ text: 'Next session task.' }).then(() => { submitted = true; });
      try {
        await clock.advance(1);
        expect(submitted).toBe(true);
        const request = await $.turn.step({ turnId: 'new', index: 0, messageCount: 1, model: state.selectedModel }).next();
        expect(request.done).toBe(true);
        expect(request.value.answer).toBe('done');
        await $.turn.complete({ answer: 'done', isAborted: false });
        expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
      } finally {
        state.priceBarrier = null;
        state.writeBarrier = null;
        release();
        await start;
      }
      await clock.advance(1);
      const old = JSON.parse(files.get(`${options.savings_usage_dir}/session.json`)!);
      expect(old.entries.find((entry: any) => entry.agent === 'main').usage.input_tokens).toBe(same ? 3 : 2);
      expect(old.entries.find((entry: any) => entry.agent === 'child').usage.input_tokens).toBe(100);
      expect(old.start_model).toBe('claude-opus-4-8');
      if (!same) {
        const current = JSON.parse(files.get(`${options.savings_usage_dir}/new-session.json`)!);
        expect(current.entries.length).toBe(1);
        expect(current.entries[0].usage.input_tokens).toBe(1);
        expect(current.incomplete_usage).toBe(false);
      }
    });
  }
}

test('an ordinary prompt resumes the same session and retains its late request', { options }, async ($, on) => {
  const { state, clock } = await savingsRow($, on);
  let release!: () => void;
  const started = new Promise<void>(resolve => { state.stepStarted = resolve; });
  state.stepBarrier = new Promise<void>(resolve => { release = resolve; });
  const old = $.turn.step({ turnId: 'old', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await started;
  const saved = JSON.stringify(state.usage);
  await $.session.end({ reason: 'resume', sessionId: state.sessionId });
  await $.turn.complete({ answer: 'late completion', isAborted: false });
  await clock.advance(1);
  expect(state.usage).toEqual({ ...JSON.parse(saved), pending_steps: 1 });
  await $.prompt.submit({ text: 'Continue this session.' });
  state.responseUsage = { input_tokens: 99, output_tokens: 99 };
  release();
  await old;
  state.stepBarrier = null;
  state.responseUsage = { input_tokens: 1, output_tokens: 1 };
  await $.turn.step({ turnId: 'new', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.session_id).toBe('session');
  expect(state.usage.incomplete_usage).toBe(false);
  expect(state.usage.entries.find((entry: any) => entry.agent === 'child').usage.input_tokens).toBe(100);
  expect(state.usage.entries.find((entry: any) => entry.agent === 'main')?.usage.input_tokens).toBe(100);
});

test('renders without an estimate do not read savings controls', { options }, async ($, on) => {
  const { state, clock, row } = await savingsRow($, on, { incompleteUsage: true });
  const reads = state.savingsFlagReads;
  const another = await $.ui.mount({ plugin: 'ug-smart-router', surface: 'terminal', component: 'AbovePrompt', props: {} });
  await clock.advance(1);
  expect(JSON.stringify(await another.drawn())).not.toContain('$0.18');
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  expect(state.savingsFlagReads).toBe(reads);
});


for (const usageFile of ['unreadable', 'unreadable_metadata', 'unknown_mtime', 'malformed', 'unsupported', 'invalid_entry', 'mismatched_session', 'invalid_routed_agents'] as const) {
  test('an ' + usageFile + ' usage snapshot is retained while ordinary requests complete', { options }, async ($, on) => {
    const { state, clock, row } = await savingsRow($, on, { usageFile });
    await $.prompt.submit({ text: 'Continue this session.' });
    const result = await $.turn.step({ turnId: 'ordinary', index: 0, messageCount: 1, model: state.selectedModel }).next();
    expect(result.value.answer).toBe('done');
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.writes).toBe(0);
    expect(state.usage).toBe(null);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  });
}

for (const restored of [{ pendingSteps: 1 }, { legacyBaseline: true }]) {
  test('restored ' + Object.keys(restored)[0] + ' retains counts but hides unknown accounting', { options }, async ($, on) => {
    const { state, clock, row } = await savingsRow($, on, restored);
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.usage.version).toBe(2);
    expect(state.usage.pending_steps).toBe(0);
    expect(state.usage.incomplete_usage).toBe(true);
    expect(state.usage.entries[0].usage.input_tokens).toBe(100);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  });
}

for (const snapshot of [
  { version: 1, before: 'missing', expected: true },
  { version: 1, before: false, expected: false },
  { version: 2, before: 'missing', expected: false },
] as const) {
  test(`v${snapshot.version} before-switch ${snapshot.before} survives a resume`, { options }, async ($, on) => {
    const { state, clock } = await savingsRow($, on, {
      savedVersion: snapshot.version, beforeUserSwitch: snapshot.before,
    });
    expect(state.usage.version).toBe(2);
    expect(state.usage.entries[0].before_user_switch).toBe(snapshot.expected);
    expect(state.usage.entries[0].usage.input_tokens).toBe(100);
    const entries = JSON.stringify(state.usage.entries);
    await $.session.end({ reason: 'resume', sessionId: state.sessionId });
    await $.prompt.submit({ text: 'Continue the saved session.' });
    await clock.advance(1);
    expect(JSON.stringify(state.usage.entries)).toBe(entries);
    expect(state.usage.incomplete_usage).toBe(false);
  });
}

for (const idleDays of [29, 40]) {
  test(`a snapshot idle for ${idleDays} days restores only unexpired accounting`, { options }, async ($, on) => {
    const expired = idleDays > 30;
    const { state, clock } = await savingsRow($, on, {
      usageAgeMs: idleDays * 24 * 60 * 60 * 1000, selectedModel: 'claude-sonnet-4-6',
    });
    await $.prompt.submit({ text: 'Continue after an idle period.' });
    await $.turn.step({ turnId: 'after-idle', index: 0, messageCount: 1, model: state.selectedModel }).next();
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.usage.start_model).toBe(expired ? state.selectedModel : 'claude-opus-4-8');
    expect(state.usage.first_main_model).toBe(expired ? state.selectedModel : 'claude-opus-4-8');
    expect(state.usage.user_switched).toBe(!expired);
    expect(state.usage.entries.length).toBe(expired ? 1 : 2);
    expect(state.usage.entries.reduce((sum: number, entry: any) => sum + entry.usage.input_tokens, 0)).toBe(expired ? 1 : 101);
    expect(state.usage.incomplete_usage).toBe(false);
  });
}

test('a missing usage file starts fresh accounting' , { options }, async ($, on) => {
  const { state, clock } = await savingsRow($, on, { usageFile: 'missing' });
  await $.turn.step({ turnId: 'first', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.session_id).toBe('session');
  expect(state.usage.incomplete_usage).toBe(false);
  expect(state.usage.entries.length).toBe(1);
  expect(state.usage.entries[0].usage.input_tokens).toBe(1);
});

test('a routed child retains attribution after its first response is excluded and it resumes', {
  options: { ...options, ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '0' },
}, async ($, on) => {
  const { state, clock } = await savingsRow($, on, { usageFile: 'missing' });
  state.routeModel = 'claude-sonnet-4-6';
  const child = await spawnChild($, 'off-first-child', state.selectedModel);
  expect(child.model).toBe(state.routeModel);
  let release!: () => void;
  state.stepBarrier = new Promise<void>(resolve => { release = resolve; });
  const started = new Promise<void>(resolve => { state.stepStarted = resolve; });
  const request = $.turn.step({
    turnId: 'first', index: 0, messageCount: 1, model: child.model, agentId: child.agentId,
  }).next();
  await started;
  await $.command.run({ command: 'smart-router', args: 'off' });
  release();
  await request;
  state.stepBarrier = null;
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.entries).toEqual([]);
  expect(state.usage.pending_steps).toBe(0);

  // Drain the old session so startup must restore the persisted snapshot.
  await $.session.end({ reason: 'prompt_input_exit', sessionId: state.sessionId });
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/session' });
  await $.command.run({ command: 'smart-router', args: 'on' });
  await $.prompt.submit({ text: 'Resume the routed child.' });
  const nativeModel = 'claude-haiku-4-5';
  const resumed = await $.agent.spawn({
    tool_use_id: child.agentId, resume: child.agentId, prompt: 'Continue the parser task.',
    description: 'Inspect parser', subagentType: 'general-purpose',
    parentModel: state.selectedModel, model: nativeModel,
    provider: { plugin: 'engine', tier: 'core' }, background: true, fork: false,
    name: child.agentId, permissionMode: 'default', parentAgentId: 'main', cwd: '/session',
  });
  expect(resumed.model).toBe(nativeModel);
  await $.turn.step({
    turnId: 'resumed', index: 0, messageCount: 1, model: resumed.model, agentId: resumed.agentId,
  }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.requestModel).toBe(nativeModel);
  expect(state.usage.entries.length).toBe(1);
  expect(state.usage.entries[0]).toEqual({
    agent: child.agentId, baseline: state.selectedModel, served: nativeModel,
    before_user_switch: true, routed: true,
    usage: { input_tokens: 1, output_tokens: 1, cache_creation_input_tokens: 0, cache_read_input_tokens: 0 },
  });

  await $.session.end({ reason: 'clear', sessionId: state.sessionId });
  state.sessionId = 'another-session';
  await $.prompt.submit({ text: 'Start an unrelated task.' });
  await $.turn.step({
    turnId: 'unrelated', index: 0, messageCount: 1, model: nativeModel, agentId: child.agentId,
  }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.entries.length).toBe(1);
  expect(state.usage.entries[0].routed).toBe(false);
  expect(state.usage.entries[0].baseline).toBe(nativeModel);
});

for (const model of ['claude-sonnet-4-6', 'claude-haiku-4-5']) {
  test('a restored routed child retains its accounting when resumed on ' + model, { options }, async ($, on) => {
    const { state, clock } = await savingsRow($, on);
    await $.session.end({ reason: 'resume', sessionId: state.sessionId });
    await $.prompt.submit({ text: 'Continue this session.' });
    await $.turn.step({ turnId: 'resumed-child', index: 0, messageCount: 1, model, agentId: 'child' }).next();
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.requestModel).toBe(model);
    const entries = state.usage.entries.filter((entry: any) => entry.agent === 'child');
    expect(entries.every((entry: any) => entry.routed && entry.baseline === state.selectedModel)).toBe(true);
    expect(entries.reduce((sum: number, entry: any) => sum + entry.usage.input_tokens, 0)).toBe(101);
    expect(entries.find((entry: any) => entry.served === model).usage.input_tokens).toBe(model === 'claude-sonnet-4-6' ? 101 : 1);
  });
}

test('cached estimates avoid control reads and yield to toggle confirmations', { options: { ...options, orchestrator_version: '1.2.0' } }, async ($, on) => {
  const { state, clock, row } = await savingsRow($, on);
  state.saved = false;
  await $.turn.step({ turnId: 'costlier', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  const reads = state.controlReads;
  const flags = state.savingsFlagReads;
  const another = await $.ui.mount({ plugin: 'ug-smart-router', surface: 'terminal', component: 'AbovePrompt', props: {} });
  await clock.advance(1);
  const rendered = JSON.stringify(await another.drawn());
  expect(rendered).toContain('Smart routing cost');
  expect(rendered).toContain('more (60%)');
  expect(rendered).toContain('— Unity Gateway Smart Router v1.2.0');
  expect(rendered).not.toContain('unity gateway smart router');
  expect(rendered).not.toContain('— routing subagents');
  expect(state.controlReads).toBe(reads);
  expect(state.savingsFlagReads).toBe(flags);
  await $.command.run({ command: 'smart-router', args: 'on' });
  await clock.advance(1);
  const confirmed = JSON.stringify(await row.drawn());
  expect(confirmed).toContain(' ON ');
  expect(confirmed).toContain('— routing subagents');
  expect(confirmed).not.toContain('Smart routing cost');
  await $.prompt.submit({ text: 'Continue with routing enabled.' });
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn())).toContain('Smart routing cost');
  state.showEstimate = false;
  await $.turn.step({ turnId: 'unpriced', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  const unpriced = JSON.stringify(await row.drawn());
  expect(unpriced).not.toContain('$0.18');
  expect(unpriced).not.toContain('unity gateway smart router');
  await $.command.run({ command: 'smart-router', args: 'off' });
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
});


test('a validation warning stays visible over a cached estimate when routing writes fail', {
  options: { ...options, startupValidation: '1' },
}, async ($, on) => {
  const { state, env, clock, row } = await savingsRow($, on);
  state.denyRoutingWrites = true;
  state.startupVerdict = { routing_disabled: true, validation_failed: true };
  await clock.advance(100);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
  const rendered = JSON.stringify(await row.drawn());
  expect(rendered).toContain(VALIDATION_FAILED_WARNING);
  expect(rendered).not.toContain('$0.18');
});

for (const denied of ['savings flag', 'session path', 'routing state']) {
  for (const failed of [false, true]) {
    test('an admitted request retains uncertainty after a denied ' + denied + (failed ? ' and error' : ' on completion'), { options }, async ($, on) => {
      const { state, env, clock, row } = await savingsRow($, on);
      const entries = JSON.stringify(state.usage.entries);
      let release!: () => void;
      const started = new Promise<void>(resolve => { state.stepStarted = resolve; });
      state.stepBarrier = new Promise<void>(resolve => { release = resolve; });
      const pending = $.turn.step({ turnId: 'denied-control', index: 0, messageCount: 1, model: state.selectedModel }).next();
      await started;
      state.denySavingsRead = denied === 'savings flag';
      state.denySessionPathRead = denied === 'session path';
      if (denied === 'routing state') {
        state.denyEnvironmentRead = true;
        env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY = '0';
      }
      if (failed) state.stepError = new Error('request failed');
      release();
      let caught: unknown;
      try {
        const result = await pending;
        expect(result.value.answer).toBe('done');
      } catch (error) {
        caught = error;
      }
      // Native wraps a failed test hook; accounting must preserve that failure.
      if (failed) expect(String(caught)).toBe('HooksError: no implementation for turn.step');
      else expect(caught).toBe(undefined);
      state.denySavingsRead = false;
      state.denySessionPathRead = false;
      state.denyEnvironmentRead = false;
      env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY = '1';
      await $.turn.complete({ answer: 'done', isAborted: failed });
      await clock.advance(1);
      expect(state.usage.incomplete_usage).toBe(true);
      expect(JSON.stringify(state.usage.entries)).toBe(entries);
      expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    });
  }
}

test('a first prompt after clearing while OFF preserves the baseline for later ON work', {
  options: { ...options, savings_pricer: [...options.savings_pricer, '--baseline-session-start'] },
}, async ($, on) => {
  const { state, clock } = await savingsRow($, on);
  await $.command.run({ command: 'smart-router', args: 'off' });
  await $.session.end({ reason: 'clear', sessionId: state.sessionId });
  state.sessionId = 'off-session';
  state.selectedModel = 'claude-sonnet-4-6';
  const prices = state.prices;
  await $.prompt.submit({ text: 'Start a new session while routing is off.' });
  await $.turn.step({ turnId: 'off', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.entries.length).toBe(0);
  expect(state.usage.start_model).toBe(state.selectedModel);
  expect(state.prices).toBe(prices);
  await $.command.run({ command: 'smart-router', args: 'on' });
  await $.prompt.submit({ text: 'Continue with routing on.' });
  await $.turn.step({ turnId: 'on', index: 0, messageCount: 2, model: 'claude-haiku-4-5' }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.incomplete_usage).toBe(false);
  expect(state.usage.entries.length).toBe(1);
  expect(state.usage.entries[0].baseline).toBe(state.selectedModel);
  expect(state.usage.entries[0].served).toBe('claude-haiku-4-5');
});

test('cache-write totals survive a split-only response and reload', { options }, async ($, on) => {
  const { state, clock, files } = await savingsRow($, on, { usageFile: 'missing' });
  state.responseUsage = { cache_creation: { ephemeral_1h_input_tokens: 3, ephemeral_5m_input_tokens: 2 } };
  await $.turn.step({ turnId: 'split-only', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  const path = `${options.savings_usage_dir}/session.json`;
  const recorded = JSON.parse(files.get(path)!);
  expect(recorded.incomplete_usage).toBe(false);
  expect(recorded.entries[0].usage.cache_creation_input_tokens).toBe(5);
  expect(recorded.entries[0].usage.cache_creation).toEqual(state.responseUsage.cache_creation);

  const loads = state.usageReads;
  await $.session.end({ reason: 'resume', sessionId: state.sessionId });
  await clock.advance(1);
  await $.prompt.submit({ text: 'Continue this session.' });
  await clock.advance(1);
  expect(state.usageReads - loads).toBe(1);
  expect(state.usage.entries).toEqual(recorded.entries);
  state.responseUsage = {
    cache_creation_input_tokens: 9,
    cache_creation: { ephemeral_1h_input_tokens: 4, ephemeral_5m_input_tokens: 1 },
  };
  await $.turn.step({ turnId: 'partial-split', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.incomplete_usage).toBe(false);
  expect(state.usage.entries[0].usage.cache_creation_input_tokens).toBe(14);
  expect(state.usage.entries[0].usage.cache_creation).toEqual({ ephemeral_1h_input_tokens: 7, ephemeral_5m_input_tokens: 3 });
});

// Both paths share the token validator; these cases protect saved-file handling.
for (const [label, usage] of [
  ['fraction', { input_tokens: 0.5, output_tokens: 10 }],
  ['split exceeds total', { cache_creation_input_tokens: 1, cache_creation: { ephemeral_1h_input_tokens: 1000 } }],
] as const) {
  test('a saved ' + label + ' token count hides the estimate without replacing the snapshot', { options }, async ($, on) => {
    const { state, clock, row, files } = await savingsRow($, on, { invalidSavedUsage: usage });
    const result = await $.turn.step({ turnId: 'ordinary', index: 0, messageCount: 1, model: state.selectedModel }).next();
    expect(result.value.answer).toBe('done');
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.writes).toBe(0);
    expect(files.size).toBe(0);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  });
}

for (const [label, usage] of [
  ['empty', {}],
  ['empty cache', { cache_creation: {} }],
  ['fraction', { input_tokens: 0.5, output_tokens: 10 }],
  ['negative', { input_tokens: 7, output_tokens: -1 }],
  ['infinite', { input_tokens: 7, cache_creation_input_tokens: Infinity }],
  ['NaN', { input_tokens: 7, cache_read_input_tokens: NaN }],
  ['boolean', { input_tokens: true, output_tokens: 10 }],
  ['split fraction', { input_tokens: 7, cache_creation: { ephemeral_5m_input_tokens: 0.5 } }],
  ['split boolean', { input_tokens: 7, cache_creation: { ephemeral_1h_input_tokens: false } }],
  ['split exceeds total', { cache_creation_input_tokens: 1, cache_creation: { ephemeral_1h_input_tokens: 1000 } }],
  ['split sum exceeds total', { cache_creation_input_tokens: 2, cache_creation: { ephemeral_1h_input_tokens: 2, ephemeral_5m_input_tokens: 1 } }],
  ['split conflicts with zero', { cache_creation_input_tokens: 0, cache_creation: { ephemeral_5m_input_tokens: 1 } }],
] as const) {
  test('a returned ' + label + ' token count preserves earlier usage and marks it incomplete', { options }, async ($, on) => {
    const { state, clock, row } = await savingsRow($, on);
    const entries = JSON.stringify(state.usage.entries);
    state.responseUsage = usage;
    await $.turn.step({ turnId: 'malformed', index: 0, messageCount: 1, model: state.selectedModel }).next();
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.usage.incomplete_usage).toBe(true);
    expect(JSON.stringify(state.usage.entries)).toBe(entries);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  });
}


const autoModels = [
  { model: 'claude-opus-4-8', label: 'Opus', autoModel: 'ug-auto-opus' },
  { model: 'claude-sonnet-4-6', label: 'Sonnet', autoModel: 'ug-auto-sonnet' },
];
const autoPicker = {
  model: autoModels[0].autoModel, mainModel: autoModels[0].model,
  storeKey: 'auto-savings-main', description: 'Auto', models: autoModels,
};

for (const staticCatalog of [false, true]) {
  const launchOptions = {
    ...options, ENABLE_SMART_ROUTER_AUTO_MODE: '1',
    autoPicker: JSON.stringify({ ...autoPicker, ...(staticCatalog ? { staticModel: autoPicker.model, preferSaved: true } : {}) }),
  };
  test('Auto savings prices the real ' + (staticCatalog ? 'saved static variant' : 'per-model alias'), { options: launchOptions }, async ($, on) => {
    const expected = autoModels[1].model;
    const selected = staticCatalog ? autoModels[0].autoModel : autoModels[1].autoModel;
    const { state, clock } = await savingsRow($, on, {
      usageFile: 'missing', launchOptions, selectedModel: selected, savedMainModel: expected,
    });
    await $.prompt.submit({ text: 'Inspect the parser.' });
    await $.turn.step({ turnId: 'main', index: 0, messageCount: 1, model: selected }).next();
    expect(state.requestModel).toBe(expected);
    state.routeModel = 'claude-haiku-4-5';
    const child = await spawnChild($, 'auto-child', selected);
    await $.turn.step({ turnId: 'child', index: 0, messageCount: 1, model: child.model, agentId: child.agentId }).next();
    await $.turn.complete({ answer: 'done', isAborted: false });
    await clock.advance(1);
    expect(state.usage.start_model).toBe(expected);
    expect(state.usage.first_main_model).toBe(expected);
    const recorded = state.usage.entries.find((entry: any) => entry.agent === child.agentId);
    expect(recorded.baseline).toBe(expected);
    expect(recorded.served).toBe('claude-haiku-4-5');
    expect(recorded.routed).toBe(true);
    expect(JSON.stringify(state.usage)).not.toContain('ug-auto-');
  });
}

const staticSavingsOptions = {
  ...options, ENABLE_SMART_ROUTER_AUTO_MODE: '1',
  autoPicker: JSON.stringify({ ...autoPicker, staticModel: autoPicker.model }),
};
test('saving a static Auto model away and back retains the intervening switch', { options: staticSavingsOptions }, async ($, on) => {
  const { state, clock } = await savingsRow($, on, {
    usageFile: 'missing', launchOptions: staticSavingsOptions, selectedModel: autoPicker.model,
  });
  await $.turn.step({ turnId: 'main', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.user_switched).toBe(false);
  for (const model of [autoModels[1].model, autoModels[0].model]) {
    await $.command.run({ command: 'auto', args: '' });
    const chooser = await $.ui.mount({
      plugin: 'ug-smart-router', component: 'Pane', requestId: 'auto-models', surface: 'terminal',
      props: { title: 'Auto mode: Choose your main model', isFocused: true, bodyColumns: 80, placement: 'inline', scroll: { offset: 0, bodyRows: 8 }, view: {} },
    });
    const select = await chooser.find({ type: 'Select' });
    await chooser.select({ key: select.props.key, value: model });
    await chooser.unmount();
    await clock.advance(1);
    expect(state.selectedModel).toBe(autoPicker.model);
    expect(state.usage.main_model).toBe(model);
  }
  expect(state.usage.user_switched).toBe(true);
  state.routeModel = 'claude-haiku-4-5';
  const child = await spawnChild($, 'after-auto-switch', state.selectedModel);
  await $.turn.step({ turnId: 'child', index: 0, messageCount: 1, model: child.model, agentId: child.agentId }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  const recorded = state.usage.entries.find((entry: any) => entry.agent === child.agentId);
  expect(recorded.baseline).toBe(autoModels[0].model);
  expect(recorded.before_user_switch).toBe(false);
});
