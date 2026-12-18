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
  expectEstimate?: boolean;
  saved?: boolean;
  validForMs?: number;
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
  usageSummary?: unknown;
  nativeContext?: unknown;
  nativeStartedAt?: unknown;
  clockNow?: number;
  clockDelay?: () => Promise<void>;
  denyNativeUsage?: boolean;
  storedUsage?: Record<string, unknown>;
  requestRows?: unknown[];
};

async function savingsFixture($: any, on: On, fixture: SavingsFixture = {}) {
  const { incompleteUsage = false, pendingSteps = 0, legacyBaseline = false, legacyChild = false, legacySession = false, usageFile, invalidSavedUsage } = fixture;
  const state = {
    beforeSessionRead: null as (() => Promise<void>) | null,
    prompts: [] as string[],
    controls: {} as Record<string, string>, failWrites: false, writes: 0, prices: 0,
    usage: null as any, sessionId: 'session', usageReads: 0, amount: '$0.18',
    denySavingsWrites: false, failControls: false, denyEnvironmentRead: false,
    denySavingsRead: false, denySessionPathRead: false, denySubagentRead: false,
    denyRoutingWrites: false, denyStatuslineWrites: false,
    startupVerdict: null as { routing_disabled: boolean; validation_failed?: boolean } | null,
    selectedModel: fixture.selectedModel ?? 'claude-opus-4-8',
    responseUsage: { input_tokens: 1, output_tokens: 1 } as any,
    beforeControlRead: null as (() => Promise<void>) | null,
    priceBarrier: null as Promise<void> | null,
    writeBarrier: null as Promise<void> | null,
    afterWrite: null as (() => void) | null,
    stepBarrier: null as Promise<void> | null,
    stepStarted: null as (() => void) | null,
    controlReads: 0, savingsFlagReads: 0, failModelRead: false, showEstimate: true, validForMs: fixture.validForMs ?? 24 * 60 * 60 * 1000,
    routeModel: null as string | null, routeExitCode: 0,
    stepError: null as Error | null, emitPartial: false, responseAnswer: 'done',
    saved: fixture.saved ?? true, requestModel: undefined as string | undefined,
    logs: [] as string[], denyLogs: false,
    openedPanes: 0, paneRows: 0, closedPanes: 0, denyPane: false, placePane: true,
    denyPaneClose: false, denyNativeUsage: fixture.denyNativeUsage ?? false,
    paneCloseBarrier: null as Promise<void> | null,
    paneCloseStarted: null as (() => void) | null,
    nativeStartedAt: fixture.nativeStartedAt,
  };
  const files = new Map<string, string>();
  const initialPath = `${options.savings_usage_dir}/session.json`;
  const clockOn = ((...args: any[]) => {
    if (args[0] === 'clock.now' && fixture.clockDelay) {
      const handler = args[1]; args[1] = async (...event: any[]) => { await fixture.clockDelay!(); return handler(...event); };
    }
    return (on as any)(...args);
  }) as On;
  const clock = mock.clock(clockOn, { now: fixture.clockNow ?? 0 });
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
  on('fs.read', async (_, e) => {
    if (e.path === '/session/env.validation.json') return { value: JSON.stringify(state.startupVerdict) };
    if (e.path === '/session/env.json') {
      state.controlReads += 1;
      if (state.beforeControlRead) await state.beforeControlRead();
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
    ...fixture.storedUsage,
  }) };
  });
  on('session.end', () => ({ sessionId: state.sessionId }));
  on('session.model', () => state.failModelRead
    ? { deny: 'model lookup unavailable' } : { value: state.selectedModel });
  on('session.id', async () => {
    if (state.beforeSessionRead) await state.beforeSessionRead();
    return { value: state.sessionId };
  });
  on('session.usage', (_, e) => {
    expect(e.breakdown).not.toBe('full');
    return state.denyNativeUsage ? { deny: 'native usage unavailable' }
      : { value: { startedAt: state.nativeStartedAt, context: fixture.nativeContext ?? { window: 200000, tokens: 0 } } as any };
  });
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
    on('settings.read', () => ({ value: { modelOverrides: Object.fromEntries(auto.models.map((row: any) => [row.autoModel, row.model])) } }));
    on('ui.toast', () => ({ value: undefined }));
  }
  on('ui.open', (_, e) => {
    if (state.denyPane) return { deny: 'pane unavailable' };
    if (e.id === 'smart-routing-usage') {
      state.openedPanes++;
      state.paneRows = e.rows ?? 0;
    }
    return { value: { isPlaced: state.placePane } };
  });
  on('ui.close', async (_, e) => {
    if (e.id === 'smart-routing-usage') state.closedPanes++;
    state.paneCloseStarted?.();
    if (state.paneCloseBarrier) await state.paneCloseBarrier;
    if (state.denyPaneClose) return { deny: 'pane close unavailable' };
    return { value: undefined };
  });
  on('ui.render', { component: 'Pane' }, ($, e) => $.ui.resolve(e).Box({ children: [] }));
  on('tool.call', () => ({ result: 'ok' }));
  on('agent.spawn', (_, e) => ({ agentId: e.tool_use_id, model: e.model ?? e.parentModel }));
  on('fs.write', () => ({ value: undefined }));
  on('ui.log', (_, e) => {
    if (state.denyLogs) return { deny: 'logging unavailable' };
    state.logs.push(e.text);
    return { value: undefined };
  });
  async function priceResult(usage: any) {
    state.prices += 1;
    if (state.priceBarrier) await state.priceBarrier;
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
      savings: state.showEstimate && usage.entries.length && !usage.pending_steps ? { saved: state.saved, amount: state.amount, percent: '60%' } : null,
      valid_for_ms: state.validForMs,
      usage: fixture.usageSummary !== undefined ? fixture.usageSummary : {
        actual: state.saved ? '0.12' : '0.48', baseline: '0.30',
        models: [{ model: 'claude-sonnet-4-6', cost: state.saved ? '0.12' : '0.48',
          tokens: { input: 100, output: 10, cache_read: 2000, cache_write_5m: 0, cache_write_1h: 5000 } }],
        requests: fixture.requestRows ?? [], request_history_complete: usage.request_history_complete,
      },
    }) } };
  }
  on('process.run', async (_, e) => {
    if (e.argv.includes('--record-root-model') || e.argv.includes('--record-route-validation')) {
      return { value: { exitCode: 0, stdout: '', stderr: '' } };
    }
    if (!e.init?.stdin && e.argv.includes('--usage')) {
      return priceResult(JSON.parse(files.get(e.argv[e.argv.indexOf('--usage') + 1])!));
    }
    // Session controls are an external CLI boundary; the mod must survive its failure.
    if (!e.init?.stdin) {
      if (!state.failControls) state.controls.ENABLE_SMART_ROUTING_SAVINGS = String(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY);
      const stdout = e.argv.includes('ucode.smart_routing.session_env')
        ? JSON.stringify({ changed: !state.failControls }) : '';
      return { value: { exitCode: state.failControls ? 1 : 0, stdout, stderr: '' } };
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
    state.afterWrite?.();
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
  const banner = await $.ui.mount({ plugin: 'ug-smart-router', surface: 'terminal', component: 'AbovePrompt', props: {} });
  const row = await $.ui.mount({ plugin: 'ug-smart-router', surface: 'terminal', component: 'Pane', requestId: 'smart-routing-usage', props: {} });
  await clock.advance(1);
  expect(JSON.stringify(await banner.drawn())).not.toContain('$0.18');
  expect(JSON.stringify(await row.drawn()).includes('$0.18')).toBe(fixture.expectEstimate ?? true);
  return { state, clock, row, banner, env, files };
}

const publicationOptions = {
  ...options, savings_statusline_receipt: '/session/env.savings-rendered.json',
  savings_publication_ttl_ms: 2500,
};

for (const scenario of ['full history', 'retired session', 'clock never settles'] as const) {
  test(`a pending completion clock preserves ${scenario}`, { options }, async ($, on) => {
    let afterResponse = false;
    let release!: () => void;
    const blocked = new Promise<void>(resolve => { release = resolve; });
    const entry = { agent: 'child', baseline: 'claude-opus-4-8', served: 'claude-sonnet-4-6',
      before_user_switch: true, routed: true, usage: { input_tokens: 1, output_tokens: 1 } };
    const requests = scenario === 'full history' ? Array.from({ length: 200 }, (_, i) => ({ entry, at: i + 1 })) : [];
    const { state, clock } = await savingsFixture($, on, {
      clockNow: 201_000, storedUsage: { requests, request_history_complete: true },
      clockDelay: async () => { if (afterResponse) await blocked; },
    });
    state.stepStarted = () => { afterResponse = true; };
    let timer!: ReturnType<typeof setTimeout>;
    const bounded = (p: Promise<string>) => Promise.race([p, new Promise<string>(resolve => { timer = setTimeout(() => resolve('blocked'), 5000); })]);
    try {
      const result = await bounded($.turn.step({ turnId: 'clock-blocked', index: 0, messageCount: 1, model: state.selectedModel }).next().then(() => 'completed'));
      clearTimeout(timer);
      expect(result).toBe('completed');
      await $.session.end({ reason: 'other', sessionId: state.sessionId });
      expect(state.usage.entries.find((item: any) => item.agent === 'main').usage.output_tokens).toBe(1);
      expect(state.usage.requests.find((item: any) => item.entry.agent === 'main')).toBeDefined();
      if (scenario === 'clock never settles') {
        afterResponse = false;
        await clock.advance(5000);
        await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/session' });
        expect(state.usageReads).toBe(1); return;
      }
      const saved = new Promise<void>(resolve => { state.afterWrite = resolve; });
      afterResponse = false;
      release();
      const written = await bounded(saved.then(() => 'saved'));
      expect(written).toBe('saved');
      expect(state.usage.requests.find((item: any) => item.entry.agent === 'main').at).toBeDefined();
    } finally {
      clearTimeout(timer);
      afterResponse = false;
      release();
    }
  });
}

const liveDemo = { ...options, interactiveDemo: '1' };

test('the live task opens usage once after the main turn and its helpers finish', { options: liveDemo }, async ($, on) => {
  let running = true;
  on('command.run', { command: 'usage' }, () => ({ text: 'native usage' }));
  on('agent.list', () => ({ value: running ? [{ id: 'worker', description: 'export', type: 'worker', status: 'running' }] : [] }));
  const { state, clock, row } = await savingsFixture($, on, { usageFile: 'missing', expectEstimate: false });
  await $.prompt.submit({ text: 'Preview exports' });
  await $.turn.step({ turnId: 'demo', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'results', isAborted: false });
  await clock.advance(2000);
  expect(state.openedPanes).toBe(0);
  running = false;
  await $.turn.step({ turnId: 'after-worker', index: 0, messageCount: 2, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'fixed', isAborted: false });
  await clock.advance(2000);
  expect(state.openedPanes).toBe(1);
  expect(JSON.stringify(await row.drawn())).toContain('Actual estimated cost:');
  await row.press({ key: 'native-usage' });
  expect(state.closedPanes).toBe(1);
  await $.prompt.submit({ text: 'Follow-up question' });
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(3000);
  expect(state.openedPanes).toBe(1);
});

for (const saved of [true, false]) {
  test(`a narrow terminal shows the live usage inline, saved=${saved}`, { options: liveDemo }, async ($, on) => {
    on('agent.list', () => ({ value: [] }));
    const { state, clock } = await savingsFixture($, on, { usageFile: 'missing', expectEstimate: false, saved });
    state.placePane = false;
    await $.prompt.submit({ text: 'Fix pagination' });
    await $.turn.step({ turnId: 'demo', index: 0, messageCount: 1, model: state.selectedModel }).next();
    await $.turn.complete({ answer: 'fixed', isAborted: false });
    await $.turn.complete({ answer: 'notification', isAborted: false });
    await clock.advance(2000);
    expect(state.logs.filter(line => line.includes('/smart-router usage')).length).toBe(1);
    const report = state.logs.join(' ');
    expect(report).toContain(saved ? 'savings' : 'extra cost');
    expect(report).toContain(saved ? '$0.1200' : '$0.4800');
    expect(report).toContain('$0.3000');
    expect(report).toContain('claude-sonnet-4-6');
    expect(report).toContain('/smart-router usage');
  });
}

async function appendFollowUp($: any) {
  try {
    await $.session.append({
      door: 'prompt', origin: { kind: 'person' }, uuid: 'follow-up',
      message: { type: 'user', content: [{ type: 'text', text: 'Continue' }] },
    });
  } catch (error) {
    // Native component tests have no transcript sink after the append hook.
    if (!String(error).includes('no implementation for session.append')) throw error;
  }
}

test('a follow-up during the automatic usage control read keeps focus', { options: liveDemo }, async ($, on) => {
  let appended = false;
  on('agent.list', () => {
    state.beforeControlRead = async () => {
      state.beforeControlRead = null;
      await appendFollowUp($);
      appended = true;
    };
    return { value: [] };
  });
  const { state, clock } = await savingsFixture($, on, { usageFile: 'missing', expectEstimate: false });
  await $.prompt.submit({ text: 'Fix pagination' });
  await $.turn.step({ turnId: 'demo', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(2000);
  expect(appended).toBe(true);
  await $.prompt.submit({ text: 'Continue' });
  await $.turn.complete({ answer: 'follow-up', isAborted: false });
  await clock.advance(2000);
  expect(state.openedPanes).toBe(0);
});

test('an unavailable session cannot log stale usage over a follow-up', { options: liveDemo }, async ($, on) => {
  on('agent.list', () => {
    state.beforeSessionRead = async () => {
      state.beforeSessionRead = null;
      await appendFollowUp($);
      state.sessionId = '';
    };
    return { value: [] };
  });
  const { state, clock } = await savingsFixture($, on, { usageFile: 'missing', expectEstimate: false });
  await $.prompt.submit({ text: 'Fix pagination' });
  await $.turn.step({ turnId: 'demo', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(2000);
  expect(state.openedPanes).toBe(0);
  expect(state.sessionId).toBe('');
  expect(state.logs.join(' ')).not.toContain('/smart-router usage');
});

test('a failed helper lookup ends the automatic usage attempt', { options: liveDemo }, async ($, on) => {
  let unavailable = true;
  on('agent.list', () => unavailable ? { deny: 'unavailable' } : { value: [] });
  const { state, clock } = await savingsFixture($, on, { usageFile: 'missing', expectEstimate: false });
  await $.prompt.submit({ text: 'Fix pagination' });
  await $.turn.step({ turnId: 'demo', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(2000);
  expect(state.logs.join(' ')).toContain('/smart-router usage');
  unavailable = false;
  await $.turn.complete({ answer: 'notification', isAborted: false });
  await clock.advance(2000);
  expect(state.openedPanes).toBe(0);
});

for (const mode of ['normal', 'abort', 'new prompt', 'manual usage']) {
  test(`usage never takes focus automatically after ${mode}`, { options: mode === 'normal' ? options : liveDemo }, async ($, on) => {
    on('agent.list', () => ({ value: [] }));
    const { state, clock } = await savingsFixture($, on, { usageFile: 'missing', expectEstimate: false });
    await $.prompt.submit({ text: 'Preview exports' });
    await $.turn.step({ turnId: 'demo', index: 0, messageCount: 1, model: state.selectedModel }).next();
    await $.turn.complete({ answer: 'done', isAborted: mode === 'abort' });
    if (mode === 'new prompt') {
      await $.prompt.submit({ text: 'Continue' });
      await appendFollowUp($);
      await $.turn.complete({ answer: 'follow-up', isAborted: false });
    }
    if (mode === 'manual usage') await $.command.run({ command: 'smart-router', args: 'usage' });
    await clock.advance(3000);
    expect(state.openedPanes).toBe(mode === 'manual usage' ? 1 : 0);
  });
}

test('/smart-router usage opens before the first task and updates after it completes', { options }, async ($, on) => {
  const { state, clock, row, env } = await savingsFixture($, on, {
    usageFile: 'missing', expectEstimate: false,
    clockNow: 1000, nativeStartedAt: 0,
  });
  const writes = state.writes;
  const prices = state.prices;
  const controls = JSON.stringify(env);
  expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
  expect(state.openedPanes).toBe(1);
  const empty = JSON.stringify(await row.drawn());
  expect(empty).toContain('No completed requests yet');
  expect(empty).toContain('Open Claude');
  expect(empty).toContain('Session elapsed:');
  expect(empty).not.toContain('$');
  expect(state.writes).toBe(writes);
  expect(state.prices).toBe(prices);
  expect(JSON.stringify(env)).toBe(controls);

  await $.prompt.submit({ text: 'first task' });
  await $.turn.step({ turnId: 'first', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  const completed = JSON.stringify(await row.drawn());
  expect(completed).toContain('Actual estimated cost:');
  expect(completed).toContain('$0.18');
  expect(completed).not.toContain('No completed requests yet');
});

test('/usage keeps the native view and arguments even when savings are available', { options }, async ($, on) => {
  const native = { ref: 1, text: 'native usage', context: ['native context'] };
  const calls: string[] = [];
  on('command.run', { command: 'usage' }, (_, e) => { calls.push(e.args); return native; });
  const { state, env } = await savingsFixture($, on);
  const controls = JSON.stringify(env);
  const writes = state.writes;
  const prices = state.prices;
  for (const args of ['', 'details']) {
    expect(await $.command.run({ command: 'usage', args })).toEqual(native);
  }
  expect(calls).toEqual(['', 'details']);
  expect(state.openedPanes).toBe(0);
  expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
  expect(state.openedPanes).toBe(1);
  expect(state.writes).toBe(writes);
  expect(state.prices).toBe(prices);
  expect(JSON.stringify(env)).toBe(controls);
});

test('/smart-router usage shows request prices, baselines, completion ages and signed sub-cent savings', { options }, async ($, on) => {
  const { row, state } = await savingsFixture($, on, {
    clockNow: 3_600_000,
    requestRows: [
      { at: 3000, model: 'glm-5-3-flash', baseline_model: 'claude-opus-4-8',
        actual: '0.000118', baseline: '0.006', saved: '0.005882' },
      { at: null, model: 'claude-opus-4-8', baseline_model: 'claude-sonnet-5',
        actual: '0.305', baseline: '0.122', saved: '-0.183' },
    ],
  });
  const prices = state.prices;
  expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
  const tree = JSON.stringify(await row.drawn());
  for (const text of ['Requests', 'Would cost', 'Actual', 'Saved', 'glm-5-3-flash',
    'claude-sonnet-5', '10m ago', 'Unknown', '$0.000118', '$0.005882', '-$0.1830', 'yellow',
    'their retained totals are included above']) expect(tree).toContain(text);
  expect(state.prices).toBe(prices);
});

test('/smart-router usage keeps a full request log inside a bounded scrollable pane', { options }, async ($, on) => {
  const requestRows = Array.from({ length: 200 }, (_, i) => ({
    at: i, model: `served-model-${i}`, baseline_model: 'claude-opus-4-8',
    actual: '0.001', baseline: '0.002', saved: '0.001',
  }));
  const { state, row } = await savingsFixture($, on, { requestRows });
  expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
  expect(state.paneRows).toBeGreaterThan(0);
  expect(state.paneRows).toBeLessThan(requestRows.length);
  const tree = JSON.stringify(await row.drawn());
  for (const request of requestRows) expect(tree).toContain(JSON.stringify(request.model));
});

test('request history stays bounded across resume without reducing totals, and clear isolates it', { options }, async ($, on) => {
  const entry = { agent: 'child', baseline: 'claude-opus-4-8', served: 'claude-sonnet-4-6',
    before_user_switch: true, routed: true, usage: { input_tokens: 1, output_tokens: 1 } };
  const history = Array.from({ length: 200 }, (_, i) => ({ entry, at: i + 1 }));
  // Async completion handlers can persist an older response after a newer one.
  [history[0], history[1]] = [history[1], history[0]];
  const { state, clock, files } = await savingsFixture($, on, {
    clockNow: 201_000,
    storedUsage: { requests: history, request_history_complete: true,
      entries: [{ ...entry, usage: { input_tokens: 200, output_tokens: 200 } }] },
  });
  await $.turn.step({ turnId: 'new', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.requests.length).toBe(200);
  expect(state.usage.requests[0].at).toBe(2);
  expect(state.usage.requests[199].entry.agent).toBe('main');
  expect(state.usage.request_history_complete).toBe(false);
  expect(state.usage.entries.find((item: any) => item.agent === 'child').usage.output_tokens).toBe(200);
  const saved = files.get(`${options.savings_usage_dir}/session.json`);
  await $.session.end({ reason: 'resume', sessionId: state.sessionId });
  await $.prompt.submit({ text: 'resume' });
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.requests).toEqual(JSON.parse(saved!).requests);
  await $.session.end({ reason: 'clear', sessionId: state.sessionId });
  state.sessionId = 'new-session';
  await $.prompt.submit({ text: 'new task' });
  await $.turn.step({ turnId: 'cleared', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.requests.length).toBe(1);
  expect(state.usage.requests[0].entry.agent).toBe('main');
  expect(state.usage.request_history_complete).toBe(true);
});

test('untimed requests cannot prevent new responses from entering the history', { options }, async ($, on) => {
  const entry = { agent: 'child', baseline: 'claude-opus-4-8', served: 'claude-sonnet-4-6',
    before_user_switch: true, routed: true, usage: { input_tokens: 1, output_tokens: 1 } };
  const { state, clock } = await savingsFixture($, on, {
    storedUsage: { requests: Array.from({ length: 200 }, () => ({ entry })), request_history_complete: true,
      entries: [{ ...entry, usage: { input_tokens: 200, output_tokens: 200 } }] },
  });
  await $.turn.step({ turnId: 'new', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.requests.some((request: any) => request.entry.agent === 'main')).toBe(true);
  expect(state.usage.requests.length).toBe(200);
  expect(state.usage.request_history_complete).toBe(false);
  expect(state.usage.entries.find((item: any) => item.agent === 'child').usage.output_tokens).toBe(200);
});

for (const saved of [true, false]) {
  test(`/smart-router usage shows priced tokens and ${saved ? 'savings' : 'extra cost'} with access to native usage`, { options: publicationOptions }, async ($, on) => {
    let nativeCalls = 0;
    on('command.run', { command: 'usage' }, (_, e) => {
      nativeCalls++;
      expect(e.args).toBe('');
      return { text: 'native usage' };
    });
    const { state, row } = await savingsFixture($, on, {
      saved, launchOptions: publicationOptions,
      nativeContext: { tokens: 12345, window: 200000, percent: 6 },
    });
    const prices = state.prices;
    const writes = state.writes;
    expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
    expect(state.openedPanes).toBe(1);
    expect(nativeCalls).toBe(0);
    expect(state.logs).toEqual([]);
    const tree = JSON.stringify(await row.drawn());
    expect(tree).toContain(saved ? 'Est. saved' : 'Est. extra cost');
    expect(tree).toContain(saved ? 'green' : 'yellow');
    expect(tree).toContain('$0.18 (60%)');
    expect(tree).toContain(saved ? '$0.1200' : '$0.4800');
    expect(tree).toContain(`Actual estimated cost:   ${saved ? '$0.1200' : '$0.4800'}`);
    expect(tree).toContain('Baseline estimated cost: $0.3000');
    expect(tree).toContain('12,345 / 200,000 tokens (6% used)');
    expect(tree).toContain('claude-sonnet-4-6');
    expect(tree).toContain('100 input, 10 output, 2,000 cache read, 5,000 cache write');
    expect(state.prices).toBe(prices);
    expect(state.writes).toBe(writes);
    await row.press({ key: 'native-usage' });
    expect(state.closedPanes).toBe(1);
    expect(nativeCalls).toBe(1);
    expect(state.openedPanes).toBe(1);
  });
}

test('/smart-router usage reads elapsed time from native across resume and clear', { options }, async ($, on) => {
  const { state, clock, row } = await savingsFixture($, on, {
    clockNow: 10_000_000, nativeStartedAt: 6_277_000,
  });
  expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
  expect(JSON.stringify(await row.drawn())).toContain('Session elapsed: 1h 2m 3s (includes time away)');
  await clock.advance(2000);
  expect(JSON.stringify(await row.drawn())).toContain('Session elapsed: 1h 2m 5s (includes time away)');
  await $.session.end({ reason: 'clear' });
  state.sessionId = 'cleared-session';
  state.nativeStartedAt = clock.now();
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/session' });
  await clock.advance(1);
  const cleared = JSON.stringify(await row.drawn());
  expect(cleared).toContain('Session elapsed: 0s (includes time away)');
  expect(cleared).not.toContain('Actual estimated cost:');
  expect(cleared).not.toContain('Baseline estimated cost:');
});

for (const [label, nativeStartedAt] of [
  ['missing', undefined], ['invalid', NaN], ['negative', -1], ['future', 20_000],
] as const) {
  test(`/smart-router usage omits ${label} native start time without losing cost or context`, { options }, async ($, on) => {
    const { row } = await savingsFixture($, on, { clockNow: 10_000, nativeStartedAt });
    const tree = JSON.stringify(await row.drawn());
    expect(tree).not.toContain('Session elapsed:');
    expect(tree).toContain('Actual estimated cost:   $0.1200');
    expect(tree).toContain('Context:');
  });
}

for (const nativeContext of [{ window: 200000 }, { tokens: -1, window: 200000 }, { tokens: 12345, window: 0 }]) {
  test(`/smart-router usage omits unavailable native context: ${JSON.stringify(nativeContext)}`, { options }, async ($, on) => {
    const { row } = await savingsFixture($, on, { nativeContext });
    const tree = JSON.stringify(await row.drawn());
    expect(tree).not.toContain('Context:');
    expect(tree).toContain('$0.18 (60%)');
  });
}

test('/smart-router usage keeps savings available when native usage is denied', { options }, async ($, on) => {
  const { row } = await savingsFixture($, on, { denyNativeUsage: true });
  expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
  const tree = JSON.stringify(await row.drawn());
  expect(tree).not.toContain('Context:');
  expect(tree).toContain('$0.18 (60%)');
});

// Each action reaches a distinct close path. A hidden prompt and an expired estimate
// ensure a redraw or a fresh estimate cannot mask lost pane tracking.
for (const action of ['native button', 'unavailable pane', 'unplaced pane', 'clear', 'routing toggle'] as const) {
  test(`/smart-router usage observes routing off after a denied close and expired estimate: ${action}`, { options }, async ($, on) => {
    let nativeCalls = 0;
    on('command.run', { command: 'usage' }, () => { nativeCalls++; return { text: 'native usage' }; });
    const { state, row, clock, banner } = await savingsFixture($, on, { validForMs: 5 });
    if (action === 'unplaced pane') {
      state.placePane = false;
      state.denyPaneClose = true;
      expect((await $.command.run({ command: 'smart-router', args: 'usage' })).text).toContain('Use /usage');
    } else expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
    await banner.unmount();
    state.denyPaneClose = true;
    if (action === 'native button') await row.press({ key: 'native-usage' });
    else if (action === 'unavailable pane') {
      state.denyPane = true;
      expect((await $.command.run({ command: 'smart-router', args: 'usage' })).text).toContain('Use /usage');
    } else if (action === 'clear') {
      await $.session.end({ reason: action, sessionId: state.sessionId });
    } else if (action === 'routing toggle') {
      state.controls = { ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' };
      await clock.advance(1000);
      state.controls = {};
      await clock.advance(1000);
    }
    expect(nativeCalls).toBe(action === 'native button' ? 1 : 0);
    expect(state.closedPanes).toBeGreaterThan(0);
    state.denyPaneClose = false;
    const closedPanes = state.closedPanes;
    const prices = state.prices;
    const writes = state.writes;
    await clock.advance(1000);
    expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    state.controls = { ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' };
    await clock.advance(1000);
    expect(state.closedPanes).toBeGreaterThan(closedPanes);
    expect(JSON.stringify(await row.drawn())).not.toContain('Smart Routing');
    expect(state.prices).toBe(prices);
    expect(state.writes).toBe(writes);
  });
}

for (const usageSummary of [null, { actual: '0.12', baseline: '0.30', models: [] }, {
  actual: '0.12', baseline: '0.30', models: [{ model: 'claude-sonnet-4-6', cost: '0.12',
    tokens: { input: -1, output: 10, cache_read: 0, cache_write_5m: 0, cache_write_1h: 0 } }],
}]) {
  test(`/smart-router usage reports unavailable details: ${JSON.stringify(usageSummary)}`, { options }, async ($, on) => {
    const native = { text: 'native usage' };
    on('command.run', { command: 'usage' }, () => native);
    const { state, row } = await savingsFixture($, on, { usageSummary, expectEstimate: false });
    expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
    expect(JSON.stringify(await row.drawn())).not.toContain('$');
    expect(await $.command.run({ command: 'usage', args: '' })).toEqual(native);
    expect(state.openedPanes).toBe(1);
  });
}

for (const fixture of [{ incompleteUsage: true, expectEstimate: false }, { usageFile: 'missing', expectEstimate: false }, { validForMs: 5 }] as const) {
  test(`/smart-router usage rejects an unreliable estimate: ${JSON.stringify(fixture)}`, { options }, async ($, on) => {
    const native = { ref: 1, text: 'native usage', context: ['native context'] };
    on('command.run', { command: 'usage' }, () => native);
    const { state, clock, row } = await savingsFixture($, on, fixture);
    if ('validForMs' in fixture) await clock.advance(10);
    expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
    expect(JSON.stringify(await row.drawn())).not.toContain('$');
    expect(await $.command.run({ command: 'usage', args: '' })).toEqual(native);
    expect(state.openedPanes).toBe(1);
    expect(state.logs).toEqual([]);
  });
}

for (const condition of ['disabled savings', 'unreadable savings flag', 'denied pane', 'unplaced pane'] as const) {
  test(`/smart-router usage leaves routing unchanged with ${condition}`, { options }, async ($, on) => {
    let nativeCalls = 0;
    const native = { ref: 1, text: 'native usage', context: ['native context'] };
    on('command.run', { command: 'usage' }, () => { nativeCalls++; return native; });
    const { state } = await savingsFixture($, on);
    expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
    expect(state.openedPanes).toBe(1);
    if (condition === 'disabled savings') state.controls.ENABLE_SMART_ROUTING_SAVINGS = '0';
    if (condition === 'unreadable savings flag') state.denySavingsRead = true;
    if (condition === 'denied pane') state.denyPane = true;
    if (condition === 'unplaced pane') state.placePane = false;
    const controls = JSON.stringify(state.controls);
    const response = await $.command.run({ command: 'smart-router', args: 'usage' });
    expect(response.text).toContain('Use /usage');
    if (condition === 'denied pane' || condition === 'unplaced pane') {
      expect(response.text).toContain('could not be opened');
    }
    expect(nativeCalls).toBe(0);
    expect(JSON.stringify(state.controls)).toBe(controls);
    expect(await $.command.run({ command: 'usage', args: '' })).toEqual(native);
    expect(nativeCalls).toBe(1);
    expect(state.logs).toEqual([]);
  });
}

test('/smart-router usage never waits for pending pricing or reports the previous session', { options }, async ($, on) => {
  const native = { ref: 1, text: 'native usage', context: ['native context'] };
  on('command.run', { command: 'usage' }, () => native);
  const { state, clock, row } = await savingsFixture($, on);
  let finishPricing!: () => void;
  state.priceBarrier = new Promise<void>(resolve => { finishPricing = resolve; });
  state.amount = '$0.25';
  await $.prompt.submit({ text: 'next' });
  await $.turn.step({ turnId: 'next', index: 0, messageCount: 1, model: state.selectedModel }).next();
  expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
  expect(JSON.stringify(await row.drawn())).not.toContain('$');
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
  expect(JSON.stringify(await row.drawn())).not.toContain('$');
  expect(await $.command.run({ command: 'usage', args: '' })).toEqual(native);
  expect(state.openedPanes).toBe(2);
  finishPricing();
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn())).toContain('$0.25');
  expect(state.openedPanes).toBe(2);
  await $.session.end({ reason: 'clear' });
  expect(state.closedPanes).toBe(1);
  state.sessionId = 'new-session';
  expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
  expect(state.openedPanes).toBe(3);
  const cleared = JSON.stringify(await row.drawn());
  expect(cleared).toContain('No completed requests yet');
  expect(cleared).not.toContain('$');
});

const disabledSavingsOptions = { ...options, ENABLE_SMART_ROUTING_SAVINGS: '0' };
test('/smart-router usage stays opt-in when savings were not enabled at launch', { options: disabledSavingsOptions }, async ($, on) => {
  const native = { text: 'native usage' };
  on('command.run', { command: 'usage' }, () => native);
  const { state } = await savingsFixture($, on, { launchOptions: disabledSavingsOptions, expectEstimate: false });
  expect((await $.command.run({ command: 'smart-router', args: 'usage' })).text).toContain('Use /usage');
  expect(await $.command.run({ command: 'usage', args: '' })).toEqual(native);
  expect(state.openedPanes).toBe(0);
  expect(state.logs).toEqual([]);
});

const disabledRoutingOptions = { ...options, ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' };
test('/smart-router usage leaves routing off even with savings enabled', { options: disabledRoutingOptions }, async ($, on) => {
  const native = { text: 'native usage' };
  on('command.run', { command: 'usage' }, (_, e) => {
    expect(e.args).toBe('');
    return native;
  });
  const { state, row } = await savingsFixture($, on, { launchOptions: disabledRoutingOptions, expectEstimate: false });
  expect((await $.command.run({ command: 'smart-router', args: 'usage' })).text).toContain('Use /usage');
  expect(await $.command.run({ command: 'usage', args: '' })).toEqual(native);
  expect(state.openedPanes).toBe(0);
  expect(JSON.stringify(await row.drawn())).not.toContain('Smart Routing');
  expect(state.prices).toBe(0);
  expect(state.logs).toEqual([]);
});

for (const change of ['command', 'session controls', 'denied close', 'expired estimate'] as const) {
  test(`/smart-router usage removes routing content after routing is disabled: ${change}`, { options }, async ($, on) => {
    const native = { text: 'native usage' };
    on('command.run', { command: 'usage' }, (_, e) => {
      expect(e.args).toBe('');
      return native;
    });
    const { state, row, clock, banner } = await savingsFixture($, on, {
      validForMs: change === 'expired estimate' ? 5 : undefined,
    });
    expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
    expect(JSON.stringify(await row.drawn())).toContain('Smart Routing');
    if (change === 'expired estimate') {
      // A full-window Usage pane must not depend on the hidden prompt redrawing.
      await banner.unmount();
      await clock.advance(1000);
      expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    }
    state.denyPaneClose = change === 'denied close';
    const prices = state.prices;
    const writes = state.writes;
    if (change === 'command') {
      await $.command.run({ command: 'smart-router', args: 'off' });
    } else {
      // Routing OFF wins even if the optional savings flag remains ON.
      state.controls = { ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' };
    }
    await clock.advance(1000);
    expect(state.closedPanes).toBeGreaterThan(0);
    expect(JSON.stringify(await row.drawn())).not.toContain('Smart Routing');
    expect((await $.command.run({ command: 'smart-router', args: 'usage' })).text).toContain('Use /usage');
    expect(state.prices).toBe(prices);
    expect(state.writes).toBe(writes);
    expect(state.logs).toEqual([]);
    if (change !== 'expired estimate') {
      state.denyPaneClose = false;
      if (change === 'command') await $.command.run({ command: 'smart-router', args: 'on' });
      else state.controls = {};
      await clock.advance(1000);
      expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
      expect(JSON.stringify(await row.drawn())).toContain('$0.18');
    }
  });
}

test('an inspection step stopped before inference preserves complete savings', { options }, async ($, on) => {
  on('session.version', () => ({ value: { version: '2.1.325' } }));
  on('agent.list', () => ({ value: [{ id: 'slow', description: 'slow', type: 'worker', status: 'running' }] }));
  on('turn.start', (_, e) => ({ turnId: e.turnId }));
  on('turn.abort', () => ({ value: undefined }));
  const { state, clock } = await savingsFixture($, on, {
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
  const { state, clock } = await savingsFixture($, on);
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

test('the web publication stays fresh without enabling a terminal amount', { options: publicationOptions }, async ($, on) => {
  const { clock, banner, env, files, state } = await savingsFixture($, on, { launchOptions: publicationOptions });
  const publication = () => JSON.parse(String(env.UCODE_CLAUDE_SAVINGS));
  const first = publication();
  expect(first.session_id).toBe('session');
  expect(first.amount).toBe('$0.18');
  expect(first.saved).toBe(true);
  expect(first.compact).toBe(false);
  expect(first.expires_at).toBeGreaterThan(clock.now());
  expect(first.expires_at).toBeLessThanOrEqual(clock.now() + publicationOptions.savings_publication_ttl_ms);
  await $.prompt.submit({ text: 'next' });
  files.set(publicationOptions.savings_statusline_receipt, JSON.stringify({
    session_id: first.session_id, activation: first.activation, rendered_at: clock.now(),
  }));
  await clock.advance(1000);
  expect(publication().compact).toBe(false);
  expect(publication().expires_at).toBeGreaterThan(first.expires_at);
  expect(JSON.stringify(await banner.drawn())).not.toContain('$0.18');
  state.denyStatuslineWrites = true;
  const oldLease = publication().expires_at;
  await clock.advance(4000);
  expect(publication().expires_at).toBe(oldLease);
  expect(oldLease).toBeLessThan(clock.now());
  expect(JSON.stringify(await banner.drawn())).not.toContain('$0.18');
});

for (const visitOtherSession of [false, true]) {
  test('resume gives the web publication a new activation' + (visitOtherSession ? ' after another session' : ''), { options: publicationOptions }, async ($, on) => {
    const { state, clock, row, env, banner } = await savingsFixture($, on, { launchOptions: publicationOptions });
    const previous = JSON.parse(String(env.UCODE_CLAUDE_SAVINGS));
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
    const current = JSON.parse(String(env.UCODE_CLAUDE_SAVINGS));
    expect(current.session_id).toBe(previous.session_id);
    expect(current.activation).not.toBe(previous.activation);
    expect(current.compact).toBe(false);
    expect(JSON.stringify(await banner.drawn())).not.toContain('$0.18');
  });
}

for (const timing of ['foreground', 'before completion', 'after completion']) {
  const background = timing !== 'foreground';
  test(background ? `background steps starting ${timing} refresh the savings report` : 'the savings report hides amounts across a long request', { options: publicationOptions }, async ($, on) => {
    const { state, clock, row, env } = await savingsFixture($, on, { launchOptions: publicationOptions });
    await $.command.run({ command: 'smart-router', args: 'usage' });
    await $.prompt.submit({ text: 'next' });
    await clock.advance(1000);
    expect(JSON.stringify(await row.drawn())).toContain('$0.18');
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
    expect(JSON.stringify(await row.drawn())).toContain('$0.18');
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

test('off/on starts a new publication without reintroducing terminal savings', { options: publicationOptions }, async ($, on) => {
  const { clock, banner, env } = await savingsFixture($, on, { launchOptions: publicationOptions });
  const previous = JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).activation;
  await $.command.run({ command: 'smart-router', args: 'off' });
  await clock.advance(1);
  expect(env.UCODE_CLAUDE_SAVINGS).toBeUndefined();
  await $.command.run({ command: 'smart-router', args: 'on' });
  await clock.advance(1);
  const current = JSON.parse(String(env.UCODE_CLAUDE_SAVINGS));
  expect(current.activation).not.toBe(previous);
  expect(current.compact).toBe(false);
  expect(JSON.stringify(await banner.drawn())).not.toContain('$0.18');
  await $.command.run({ command: 'smart-router', args: 'on' });
  await clock.advance(1);
  expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).activation).toBe(current.activation);
});

test('clear removes a valid web publication', { options: publicationOptions }, async ($, on) => {
  const { state, clock, env } = await savingsFixture($, on, { launchOptions: publicationOptions });
  await $.prompt.submit({ text: 'next' });
  await clock.advance(1000);
  expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).amount).toBe('$0.18');
  expect(JSON.parse(String(env.UCODE_CLAUDE_SAVINGS)).compact).toBe(false);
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
  const { state, clock, row } = await savingsFixture($, on);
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
  const { state, clock, row } = await savingsFixture($, on);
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
  const { state, clock } = await savingsFixture($, on);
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

test('a failed usage write removes the stale estimate until a later write succeeds', { options: publicationOptions }, async ($, on) => {
  const { state, clock, row, env, files } = await savingsFixture($, on, { launchOptions: publicationOptions });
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
  const { state, clock, row } = await savingsFixture($, on);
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
  const { state, clock } = await savingsFixture($, on);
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
    const { state, clock, row } = await savingsFixture($, on);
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
  const { state, clock } = await savingsFixture($, on);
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
    const { state, clock, row } = await savingsFixture($, on);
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
  const { state, clock, row } = await savingsFixture($, on, { incompleteUsage: true, expectEstimate: false });
  await $.turn.step({ turnId: 'later', index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(state.usage.incomplete_usage).toBe(true);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
});

test('untracked missing usage does not invalidate an enabled estimate', { options }, async ($, on) => {
  const { state, clock, row } = await savingsFixture($, on);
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
  const { state, clock, row } = await savingsFixture($, on);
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
  const { state, clock, row } = await savingsFixture($, on);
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
  const { state, clock } = await savingsFixture($, on);
  await $.session.end({ reason: 'prompt_input_exit' });
  await clock.advance(1);
  const reads = state.controlReads;
  await clock.advance(3000);
  expect(state.controlReads).toBe(reads);
});

test('a saved off toggle during a request prevents later accounting', { options }, async ($, on) => {
  const { state, clock } = await savingsFixture($, on);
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
  expect(state.usage.requests.some((request: any) => request.entry.agent === 'off-child')).toBe(false);
  expect(state.usage.pending_steps).toBe(0);
  expect(state.usage.incomplete_usage).toBe(false);
});

for (const failed of [false, true]) {
  test('a ' + (failed ? 'failed' : 'empty') + ' route keeps pinned child usage without routing credit', { options }, async ($, on) => {
    const { state, clock } = await savingsFixture($, on);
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
  const { state, clock, row } = await savingsFixture($, on, { legacyChild: true, expectEstimate: false });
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
      const { state, clock, row } = await savingsFixture($, on);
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
  const { state, clock, row } = await savingsFixture($, on);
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
    const { state, clock, row } = await savingsFixture($, on);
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
  const { state, env, clock, row, banner } = await savingsFixture($, on);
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
      const rendered = JSON.stringify(await banner.drawn());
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
  const { state, env, clock, row } = await savingsFixture($, on);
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
  const { state, env, clock } = await savingsFixture($, on);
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
  test(reason + ' does not wait for a slow usage-pane close', { options }, async ($, on) => {
    const { state, clock, row } = await savingsFixture($, on);
    await $.command.run({ command: 'smart-router', args: 'usage' });
    let release!: () => void;
    state.paneCloseBarrier = new Promise<void>(resolve => { release = resolve; });
    const closing = new Promise<void>(resolve => { state.paneCloseStarted = resolve; });
    let ended = false;
    const transition = $.session.end({ reason, sessionId: state.sessionId }).then(() => { ended = true; });
    try {
      await closing;
      await clock.advance(1);
      expect(ended).toBe(true);
      expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
    } finally {
      release();
      await transition;
    }
  });

  test(reason + ' starts distinct session totals without old baselines or unknown usage', { options }, async ($, on) => {
    const { state, clock, row } = await savingsFixture($, on, { incompleteUsage: true, expectEstimate: false });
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
    const expected = {
      version: 2, session_id: 'new-session', start_model: state.selectedModel,
      main_model: null, first_main_model: null, first_prompt_seen: true,
      user_switched: false, incomplete_usage: false, pending_steps: 0, routed_agents: [], entries: [],
      requests: [], request_history_complete: true,
    };
    for (const [field, value] of Object.entries(expected)) expect(state.usage[field]).toEqual(value);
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
  const { state, clock, files } = await savingsFixture($, on);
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
  const { state, clock, files } = await savingsFixture($, on);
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
  const { state, clock, row } = await savingsFixture($, on, { incompleteUsage: true, expectEstimate: false });
  const saved = JSON.stringify(state.usage);
  await $.session.end({ reason: 'other' });
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/session' });
  await clock.advance(1);
  expect(JSON.stringify(state.usage)).toBe(saved);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
});

test('unidentified legacy session totals remain retained but cannot claim an estimate', { options }, async ($, on) => {
  const { state, row } = await savingsFixture($, on, { legacySession: true, expectEstimate: false });
  expect(state.usage.incomplete_usage).toBe(true);
  expect(state.usage.entries[0].usage.input_tokens).toBe(100);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
});

for (const metered of [true, false]) {
  test('an old ' + (metered ? 'metered' : 'unmetered') + ' request cannot alter a new session', { options }, async ($, on) => {
    const { state, clock, files } = await savingsFixture($, on);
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
      const { state, clock, row, files } = await savingsFixture($, on);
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
  const { state, clock } = await savingsFixture($, on);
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
  const { state, clock, row } = await savingsFixture($, on, { incompleteUsage: true, expectEstimate: false });
  const reads = state.savingsFlagReads;
  const another = await $.ui.mount({ plugin: 'ug-smart-router', surface: 'terminal', component: 'AbovePrompt', props: {} });
  await clock.advance(1);
  expect(JSON.stringify(await another.drawn())).not.toContain('$0.18');
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
  expect(state.savingsFlagReads).toBe(reads);
});


for (const usageFile of ['unreadable', 'unreadable_metadata', 'unknown_mtime', 'malformed', 'unsupported', 'invalid_entry', 'mismatched_session', 'invalid_routed_agents'] as const) {
  test('an ' + usageFile + ' usage snapshot is retained while ordinary requests complete', { options }, async ($, on) => {
    const { state, clock, row } = await savingsFixture($, on, { usageFile, expectEstimate: false });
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
    const { state, clock, row } = await savingsFixture($, on, { ...restored, expectEstimate: false });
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
    const { state, clock } = await savingsFixture($, on, {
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

for (const { idleDays, expectEstimate } of [
  { idleDays: 29, expectEstimate: true },
  { idleDays: 40, expectEstimate: false },
]) {
  test(`a snapshot idle for ${idleDays} days restores only unexpired accounting`, { options }, async ($, on) => {
    const expired = !expectEstimate;
    const { state, clock } = await savingsFixture($, on, {
      usageAgeMs: idleDays * 24 * 60 * 60 * 1000, selectedModel: 'claude-sonnet-4-6', expectEstimate,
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
  const { state, clock } = await savingsFixture($, on, { usageFile: 'missing', expectEstimate: false });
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
  const { state, clock } = await savingsFixture($, on, { usageFile: 'missing', expectEstimate: false });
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
    const { state, clock } = await savingsFixture($, on);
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

test('the usage report leaves routing confirmations and warnings in the native band', { options }, async ($, on) => {
  const { state, clock, row, banner } = await savingsFixture($, on);
  state.saved = false;
  await $.turn.step({ turnId: 'costlier', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  const reads = state.controlReads;
  const flags = state.savingsFlagReads;
  const report = JSON.stringify(await row.drawn());
  expect(report).toContain('Est. extra cost $0.18 (60%)');
  expect(JSON.stringify(await banner.drawn())).not.toContain('$0.18');
  expect(state.controlReads).toBe(reads);
  expect(state.savingsFlagReads).toBe(flags);
  await $.command.run({ command: 'smart-router', args: 'on' });
  await clock.advance(1);
  const confirmed = JSON.stringify(await banner.drawn());
  expect(confirmed).toContain(' ON ');
  expect(confirmed).toContain('— routing subagents');
  expect(confirmed).not.toContain('$0.18');
  await $.prompt.submit({ text: 'Continue with routing enabled.' });
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(JSON.stringify(await banner.drawn())).not.toContain('$0.18');
  expect(JSON.stringify(await row.drawn())).toContain('Est. extra cost');
  state.showEstimate = false;
  await $.turn.step({ turnId: 'unpriced', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  expect(JSON.stringify(await row.drawn())).not.toContain('$0.18');
});

test('a validation warning stays visible when routing writes fail', {
  options: { ...options, startupValidation: '1' },
}, async ($, on) => {
  const { state, env, clock, banner } = await savingsFixture($, on);
  state.denyRoutingWrites = true;
  state.startupVerdict = { routing_disabled: true, validation_failed: true };
  await clock.advance(100);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
  const rendered = JSON.stringify(await banner.drawn());
  expect(rendered).toContain(VALIDATION_FAILED_WARNING);
  expect(rendered).not.toContain('$0.18');
});

for (const denied of ['savings flag', 'session path', 'routing state']) {
  for (const failed of [false, true]) {
    test('an admitted request retains uncertainty after a denied ' + denied + (failed ? ' and error' : ' on completion'), { options }, async ($, on) => {
      const { state, env, clock, row } = await savingsFixture($, on);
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
  const { state, clock } = await savingsFixture($, on);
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
  const { state, clock, files } = await savingsFixture($, on, { usageFile: 'missing', expectEstimate: false });
  state.responseUsage = { cache_creation: { ephemeral_1h_input_tokens: 3, ephemeral_5m_input_tokens: 2 } };
  await $.turn.step({ turnId: 'split-only', index: 0, messageCount: 1, model: state.selectedModel }).next();
  await $.turn.complete({ answer: 'done', isAborted: false });
  await clock.advance(1);
  const path = `${options.savings_usage_dir}/session.json`;
  const recorded = JSON.parse(files.get(path)!);
  expect(recorded.incomplete_usage).toBe(false);
  expect(recorded.entries[0].usage.cache_creation_input_tokens).toBe(5);
  expect(recorded.entries[0].usage.cache_creation).toEqual(state.responseUsage.cache_creation);
  expect(recorded.requests[0].entry.usage).toEqual(recorded.entries[0].usage);

  const loads = state.usageReads;
  await $.session.end({ reason: 'resume', sessionId: state.sessionId });
  await clock.advance(1);
  await $.prompt.submit({ text: 'Continue this session.' });
  await clock.advance(1);
  expect(state.usageReads - loads).toBe(1);
  expect(state.usage.entries).toEqual(recorded.entries);
  expect(state.usage.requests).toEqual(recorded.requests);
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
  expect(state.usage.requests.length).toBe(2);
  expect(state.usage.requests.map((request: any) => request.entry.usage.cache_creation_input_tokens)).toEqual([5, 9]);
});

// Both paths share the token validator; these cases protect saved-file handling.
for (const [label, usage] of [
  ['fraction', { input_tokens: 0.5, output_tokens: 10 }],
  ['split exceeds total', { cache_creation_input_tokens: 1, cache_creation: { ephemeral_1h_input_tokens: 1000 } }],
] as const) {
  test('a saved ' + label + ' token count hides the estimate without replacing the snapshot', { options }, async ($, on) => {
    const { state, clock, row, files } = await savingsFixture($, on, { invalidSavedUsage: usage, expectEstimate: false });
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
    const { state, clock, row } = await savingsFixture($, on);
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
    const { state, clock } = await savingsFixture($, on, {
      usageFile: 'missing', expectEstimate: false, launchOptions, selectedModel: selected, savedMainModel: expected,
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
    expect(await $.command.run({ command: 'smart-router', args: 'usage' })).toEqual({});
    expect(state.openedPanes).toBe(1);
    expect(state.selectedModel).toBe(selected);
  });
}

const staticSavingsOptions = {
  ...options, ENABLE_SMART_ROUTER_AUTO_MODE: '1',
  autoPicker: JSON.stringify({ ...autoPicker, staticModel: autoPicker.model }),
};
test('saving a static Auto model away and back retains the intervening switch', { options: staticSavingsOptions }, async ($, on) => {
  const { state, clock } = await savingsFixture($, on, {
    usageFile: 'missing', expectEstimate: false, launchOptions: staticSavingsOptions, selectedModel: autoPicker.model,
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
