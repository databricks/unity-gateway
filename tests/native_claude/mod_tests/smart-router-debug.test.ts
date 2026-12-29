import type { On } from 'claude-code';
import { expect, test } from 'claude-code/testing';
import { freezeFeedbackEnvironment, restoreFeedbackEnvironment } from '../hooks/isaac-feedback.ts';

const OPTIONS = { debugChatEnabled: '1', isaacExecutable: '/isaac', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1' };
const USAGE = { input_tokens: 20, output_tokens: 10, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 };
const PANE = {
  plugin: 'ug-smart-router', surface: 'terminal', component: 'Pane', requestId: 'smart-router-debug',
  props: { title: 'Smart Router debug', isFocused: true, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 20 }, view: {} },
} as const;

for (const installed of [false, true]) {
test(`debug command starts with installed skill ${installed}`, { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  let registered = false;
  let registrationRefused = false;
  on('session.start', ($, e) => ({ cwd: e.cwd }));
  on('command.list', () => ({ value: installed
    ? [{ name: 'smart-router', description: 'Smart Router', source: 'user' }] : [] }));
  on('command.register', ($, e) => {
    if (installed && e.name === 'smart-router') {
      registrationRefused = true;
      throw new Error('Command already belongs to the user');
    }
    if (e.name === 'smart-router') registered = true;
    return { value: { command: e.name } };
  });
  on('command.describe', ($, e) => e);
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/work' });
  expect(registrationRefused).toBe(false);
  expect(installed || registered).toBe(true);
  const described = await $.command.describe({ command: 'smart-router', description: 'Existing help',
    argumentHint: '', isHidden: false, immediate: !installed });
  expect(described.immediate).toBe(!installed);
  expect(described.argumentHint).toContain('debug');
  const usage = await $.command.run({ command: 'smart-router', args: 'unknown' });
  expect(usage.text).toContain('debug');
  await $.command.run({ command: 'smart-router', args: 'debug' });
  const pane = await $.ui.mount(PANE);
  expect(JSON.stringify(await pane.drawn())).toContain('Smart Router debug');
  expect(host.forbidden).not.toContain('smart-router');
  await pane.unmount();
});
}

function signal() {
  let resolve!: () => void;
  const ready = new Promise<void>(done => { resolve = done; });
  return { ready, resolve };
}

function engine(on: On, model = 'sonnet') {
  const saved: Record<string, any> = {};
  const captures: any[] = [];
  const targets: any[] = [];
  const acknowledged = new Set<number>();
  const results: any[] = [];
  const resultEnvironments: unknown[] = [];
  const deleted: string[] = [];
  const forbidden: string[] = [];
  const finished = [signal(), signal(), signal()];
  let captureGate: Promise<void> | undefined;
  let targetGate: Promise<void> | undefined;
  let targetReturned = false;
  let rejectTarget: boolean | 'unsupported' = false;
  let targetResponse: { value: unknown } | undefined;
  let targetId: string | null = "original-task";
  let checkpointGate: Promise<void> | undefined;
  let initialCheckpointGate: Promise<void> | undefined;
  let initialCheckpointReturned = false;
  let rejectResult = false;
  let rejectAcknowledgment = false;
  let rejectPending = false;
  let pendingCheckpointRejected = false;
  let rejectCapture: 'exit' | 'receipt' | 'unsupported' | undefined;
  let rejectDelete = false;
  let rejectRead = false;
  let rejectCheckpoint = false;
  let checkpointRejected = false;
  const failedCheckpoint = signal();
  let sessionId = 'session-1';
  let routing = '1';
  let context = 'task.jsonl:7: The user required tests; the child did not run them. Routing succeeded.';
  const captureStarted = signal();
  const targetStarted = signal();
  const selectionStopped = signal();
  const checkpointStarted = signal();
  const initialCheckpointStarted = signal();
  const cancelledBeforeCapture = signal();
  const failedSave = signal();
  const failedCapture = signal();
  const failedPendingSave = signal();
  on('session.id', () => ({ value: sessionId }));
  on('session.end', () => ({ sessionId }));
  on('session.model', () => ({ value: model }));
  on('env.get', ($, e) => ({ value: e.name === 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY' ? routing : undefined }));
  on('env.set', ($, e) => {
    // Session end expires orchestrator context without changing routing controls.
    if (e.name !== 'UCODE_CLAUDE_ORCHESTRATOR_EPOCH') forbidden.push(e.name);
    return { value: undefined };
  });
  on('prompt.submit', () => { forbidden.push('prompt.submit'); return { text: '' }; });
  on('command.run', ($, e) => { forbidden.push(e.command); return {}; });
  on('store.get', ($, e) => {
    if (rejectRead) throw new Error('read denied');
    return { value: saved[e.key] };
  });
  on('store.set', async ($, e) => {
    if (rejectCheckpoint) { checkpointRejected = true; throw new Error('write denied'); }
    if (initialCheckpointGate && !e.value?.executing && e.value?.context === undefined) {
      initialCheckpointStarted.resolve();
      await initialCheckpointGate;
      initialCheckpointReturned = true;
    }
    if (e.value?.executing) { checkpointStarted.resolve(); await checkpointGate; }
    if (rejectPending && e.value?.pending) {
      pendingCheckpointRejected = true;
      throw new Error('write denied');
    }
    if (rejectAcknowledgment && e.value?.revision && !e.value.pending) throw new Error('write denied');
    saved[e.key] = structuredClone(e.value);
    return { value: undefined };
  });
  on('store.delete', ($, e) => {
    deleted.push(e.key);
    if (rejectDelete) throw new Error('write denied');
    delete saved[e.key]; return { value: undefined };
  });
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('ui.close', () => ({ value: undefined }));
  on('ui.invalidate', ($, e, next) => {
    if (checkpointRejected) failedCheckpoint.resolve();
    if (initialCheckpointReturned && captures.length === 0) cancelledBeforeCapture.resolve();
    if (!rejectAcknowledgment) for (const revision of acknowledged) finished[revision - 1]?.resolve();
    if (results.length && (rejectResult || rejectAcknowledgment)) failedSave.resolve();
    if (rejectCapture && captures.length) failedCapture.resolve();
    if (pendingCheckpointRejected) failedPendingSave.resolve();
    if (targetReturned && captures.length === 0) selectionStopped.resolve();
    return next(e);
  });
  on('process.run', async ($, e) => {
    let value: unknown;
    if (e.argv.includes('--inspect-target')) {
      targets.push(e);
      targetStarted.resolve();
      await targetGate;
      targetReturned = true;
      if (rejectTarget) return { value: { exitCode: 1, stdout: '', stderr: rejectTarget === 'unsupported'
        ? 'Error: No such option: --inspect-target' : 'unavailable' } };
      value = targetResponse ? targetResponse.value : { message_id: targetId };
    }
    else if (e.argv.includes('--debug-start')) {
      captures.push(e);
      captureStarted.resolve();
      await captureGate;
      if (rejectCapture === 'exit') return { value: { exitCode: 1, stdout: '', stderr: 'offline' } };
      if (rejectCapture === 'unsupported') return { value: { exitCode: 2, stdout: '', stderr: 'Error: No such option: --debug-start' } };
      value = { schema_version: 1, feedback_id: e.argv[e.argv.indexOf('--feedback-id') + 1],
        status: rejectCapture === 'receipt' ? 'invalid' : 'queued', context };
    } else if (e.argv.includes('--debug-result')) {
      resultEnvironments.push(e.init?.env);
      const body = JSON.parse(e.init?.stdin ?? 'null');
      results.push({ id: e.argv[e.argv.indexOf('--debug-result') + 1], ...body });
      if (rejectResult) return { value: { exitCode: 1, stdout: '', stderr: 'offline' } };
      acknowledged.add(body.revision);
      value = { schema_version: 1, feedback_id: results.at(-1).id, revision: body.revision, status: 'queued' };
    } else throw new Error('Unexpected process');
    return { value: { exitCode: 0, stdout: JSON.stringify(value), stderr: '' } };
  });
  return { saved, captures, targets, results, resultEnvironments, deleted, forbidden, finished, captureStarted, targetStarted, selectionStopped, checkpointStarted, failedSave, failedCapture, failedPendingSave,
    rejectTarget: (value: boolean | 'unsupported') => { rejectTarget = value; },
    setTargetResponse: (value: unknown) => { targetResponse = { value }; },
    selectTarget: (value: string | null) => { targetId = value; },
    changeSession: (value: string) => { sessionId = value; },
    changeRouting: (value: string) => { routing = value; },
    blockCapture: (gate: Promise<void>) => { captureGate = gate; },
    blockTarget: (gate: Promise<void>) => { targetGate = gate; },
    blockCheckpoint: (gate: Promise<void>) => { checkpointGate = gate; },
    blockInitialCheckpoint: (gate: Promise<void>) => { initialCheckpointGate = gate; },
    initialCheckpointStarted, cancelledBeforeCapture, failedCheckpoint,
    rejectRead: (value: boolean) => { rejectRead = value; },
    rejectCheckpoint: (value: boolean) => { rejectCheckpoint = value; },
    rejectResult: (value: boolean) => { rejectResult = value; },
    rejectAcknowledgment: (value: boolean) => { rejectAcknowledgment = value; },
    rejectPending: (value: boolean) => { rejectPending = value; },
    rejectCapture: (value?: 'exit' | 'receipt' | 'unsupported') => { rejectCapture = value; },
    rejectDelete: (value: boolean) => { rejectDelete = value; },
    changeCaptureContext: (value: string) => { context = value; } };
}

test('debug in Auto returns while capture runs, reuses evidence and never changes the main session', { options: {
  ...OPTIONS, ENABLE_SMART_ROUTER_AUTO_MODE: '1',
  autoPicker: JSON.stringify({ model: 'auto', mainModel: 'sonnet', storeKey: 'main', description: 'Auto',
    models: [{ model: 'sonnet', autoModel: 'auto', label: 'Sonnet' }] }),
} }, async ($, on) => {
  const host = engine(on, 'auto');
  const release = signal();
  host.blockCapture(release.ready);
  const requests: any[] = [];
  on('model.complete', ($, e) => { requests.push(e); return { value: { isAnswered: true, text: 'The test requirement was omitted (task.jsonl:7).', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Why were tests skipped?' });
  await host.captureStarted.ready;
  expect(requests).toEqual([]);
  expect(host.captures[0].argv).toContain('original-task');
  host.changeRouting('0');
  release.resolve();
  await host.finished[0].ready;

  expect(host.results[0].status).toBe('completed');
  expect(host.results[0].schema_version).toBe(2);
  expect(host.results[0].question).toBe('Why were tests skipped?');
  expect(requests[0].model).toBe('sonnet');
  expect(requests[0].maxTokens).toBe(2048);
  expect(requests[0].timeoutMs).toBe(45000);
  expect(requests[0].prompt).toContain('task.jsonl:7');
  const form = await $.ui.mount(PANE);
  await form.input({ key: 'question', text: 'What should I check next?' });
  await host.finished[1].ready;
  expect(host.captures.length).toBe(1);
  expect(host.results.map(r => r.id)).toEqual([host.results[0].id, host.results[0].id]);
  expect(host.results.map(r => r.revision)).toEqual([1, 2]);
  expect(host.results[1].question).toBe('What should I check next?');
  expect(host.results[1].result).toContain('The test requirement was omitted (task.jsonl:7).');
  expect(requests[1].prompt).toContain('Why were tests skipped?');
  await $.session.end({ reason: 'resume' });
  host.changeCaptureContext('A later, unrelated task.');
  await $.command.run({ command: 'smart-router', args: 'debug Which original requirement was missed?' });
  await host.finished[2].ready;
  expect(host.captures.length).toBe(1);
  expect(requests[2].prompt).toContain('task.jsonl:7');
  expect(requests[2].prompt).not.toContain('A later, unrelated task.');
  expect(host.resultEnvironments).toEqual(Array(3).fill(host.captures[0].init.env));
  expect(host.resultEnvironments[0]).toEqual(expect.objectContaining({
    CLAUDE_CODE_SESSION_ID: 'session-1', CODEX_THREAD_ID: '', OPENCODE: '',
  }));
  expect(host.forbidden).toEqual([]);
  await form.unmount();
});

for (const failure of ['exit', 'receipt', 'unsupported'] as const) {
test(failure === 'unsupported'
  ? 'an unsupported Isaac build offers a new investigation without a capture retry'
  : `capture ${failure} failure runs no inference until a same-ID retry succeeds`, { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  host.rejectCapture(failure);
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'Check the missing test.', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Why were tests skipped?' });
  await host.failedCapture.ready;
  expect(calls).toBe(0);
  const form = await $.ui.mount(PANE);
  if (failure === 'unsupported') {
    const drawn = JSON.stringify(await form.drawn());
    expect(drawn).toContain('Isaac build does not support Smart Router debug');
    expect(drawn).not.toContain('Retry capture');
    expect(drawn).toContain('New investigation');
    await form.unmount();
    await $.session.end({ reason: 'resume' });
    await $.command.run({ command: 'smart-router', args: 'debug' });
    const resumed = await $.ui.mount(PANE);
    const restored = JSON.stringify(await resumed.drawn());
    expect(restored).toContain('/isaac-feedback');
    expect(restored).not.toContain('Retry capture');
    expect(restored).toContain('New investigation');
    await resumed.press({ key: 'new' });
    expect(host.captures.length).toBe(1);
    expect(calls).toBe(0);
    await resumed.unmount();
    return;
  }
  host.rejectCapture();
  await form.press({ key: 'retry-capture' });
  await host.finished[0].ready;
  expect(host.captures.length).toBe(2);
  expect(host.captures[0].argv).toEqual(host.captures[1].argv);
  expect(host.results[0].id).toBe(host.captures[0].argv[host.captures[0].argv.indexOf('--feedback-id') + 1]);
  expect(calls).toBe(1);
  await form.unmount();
});
}

test('closing retains the unsent question only within the same session', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  const release = signal();
  host.blockTarget(release.ready);
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'Unexpected', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Why was this slow?' });
  await host.targetStarted.ready;
  const form = await $.ui.mount(PANE);
  await form.press({ key: 'close' });
  release.resolve();
  await host.selectionStopped.ready;
  await form.unmount();
  await $.command.run({ command: 'smart-router', args: 'debug' });
  const reopened = await $.ui.mount(PANE);
  expect(JSON.stringify(await reopened.drawn())).toContain('Why was this slow?');
  expect(host.captures).toEqual([]);
  expect(calls).toBe(0);
  await reopened.unmount();
  await $.session.end({ reason: 'resume' });
  host.changeSession('session-2');
  await $.command.run({ command: 'smart-router', args: 'debug' });
  const otherSession = await $.ui.mount(PANE);
  expect(JSON.stringify(await otherSession.drawn())).not.toContain('Why was this slow?');
  expect(host.captures).toEqual([]);
  expect(calls).toBe(0);
  await otherSession.unmount();
});

for (const invalid of [{ revision: 0 }, { schema_version: 99 }, { status: 'unknown' }]) {
test(`invalid saved result ${JSON.stringify(invalid)} can be replaced by an explicit new investigation`, { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  const id = '10000000-0000-4000-8000-000000000001';
  host.saved['smart-router-debug:session-1'] = {
    id, sessionId: 'session-1', turnId: 'original-task', model: 'sonnet', question: 'Original question',
    history: 'Original answer', revision: 1, executing: false,
    environment: await freezeFeedbackEnvironment('session-1', {}, async () => ''),
    pending: { schema_version: 2, revision: 1, status: 'completed', question: 'Original question',
      result: 'Original answer', model: 'sonnet', elapsed_ms: 1, ...invalid },
  };
  on('model.complete', () => ({ value: { isAnswered: true, text: 'New answer', usage: USAGE } }));
  await $.command.run({ command: 'smart-router', args: 'debug' });
  const form = await $.ui.mount(PANE);
  expect(JSON.stringify(await form.drawn())).toContain('could not be restored');
  expect(host.results).toEqual([]);
  await form.input({ key: 'question', text: 'Investigate the current task' });
  await host.finished[0].ready;
  expect(host.results[0].id).not.toBe(id);
  expect(host.captures.length).toBe(1);
  await form.unmount();
});
}

for (const invalid of [
  { environment: { PATH: '/unexpected' } }, { environment: { SMART_ROUTER_NAME: 42 } },
  { environment: { CODEX_THREAD_ID: 'another-session' } }, { executing: 'yes' }, { executingQuestion: 42 },
]) {
test(`invalid saved state ${JSON.stringify(invalid)} cannot launch a child`, { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  host.saved['smart-router-debug:session-1'] = {
    id: '10000000-0000-4000-8000-000000000001', sessionId: 'session-1', turnId: 'original-task',
    model: 'sonnet', question: 'Original question', history: '', revision: 0, executing: false,
    ...invalid,
    environment: { ...await freezeFeedbackEnvironment('session-1', {}, async () => ''), ...invalid.environment },
  };
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'Unexpected', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug' });
  const form = await $.ui.mount(PANE);
  expect(JSON.stringify(await form.drawn())).toContain('could not be restored');
  expect(host.captures).toEqual([]);
  expect(host.results).toEqual([]);
  expect(calls).toBe(0);
  await form.unmount();
});
}

test('a failed new-investigation reset leaves the existing conversation usable', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  on('model.complete', () => ({ value: { isAnswered: true, text: 'Check the missing test.', usage: USAGE } }));
  await $.command.run({ command: 'smart-router', args: 'debug Why were tests skipped?' });
  await host.finished[0].ready;
  const form = await $.ui.mount(PANE);
  host.rejectDelete(true);
  await form.press({ key: 'new' });
  // The engine spy consumes invalidations to signal asynchronous completion.
  await form.redraw();
  expect(JSON.stringify(await form.drawn())).toContain('Could not start a new investigation');
  await form.input({ key: 'question', text: 'Can I continue this investigation?' });
  await host.finished[1].ready;
  expect(host.results[1].id).toBe(host.results[0].id);
  expect(host.captures.length).toBe(1);
  host.rejectDelete(false);
  const deletions = host.deleted.length;
  await form.redraw();
  await Promise.all([form.press({ key: 'new' }), form.press({ key: 'new' })]);
  expect(host.deleted.length).toBe(deletions + 1);
  await form.unmount();
});

test('missing Isaac reports the prerequisite without capture or inference', { options: { ...OPTIONS, isaacExecutable: '' } }, async ($, on) => {
  const host = engine(on);
  on('command.describe', ($, e) => e);
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'Unexpected', usage: USAGE } }; });
  const result = await $.command.run({ command: 'smart-router', args: 'debug Why was this slow?' });
  expect(result.text).toContain('Isaac feedback is required');
  const described = await $.command.describe({ command: 'smart-router', description: 'Controls',
    argumentHint: 'on|off|logs|usage', isHidden: false, immediate: true });
  expect(described.argumentHint).not.toContain('debug');
  const usage = await $.command.run({ command: 'smart-router', args: 'unknown' });
  expect(usage.text).not.toContain('debug');
  expect(host.captures).toEqual([]);
  expect(calls).toBe(0);
});

test('an interrupted follow-up keeps its question when the saved investigation resumes', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  host.saved['smart-router-debug:session-1'] = {
    id: '10000000-0000-4000-8000-000000000001', sessionId: 'session-1', turnId: 'original-task',
    model: 'sonnet', question: 'Why were tests skipped?', history: 'The first answer.',
    revision: 1, executing: true, executingQuestion: 'Which test should have run?',
    environment: await freezeFeedbackEnvironment('session-1', {}, async () => ''),
  };
  on('model.complete', () => ({ value: { isAnswered: true, text: 'Check the requested test.', usage: USAGE } }));
  await $.command.run({ command: 'smart-router', args: 'debug What now?' });
  await host.finished[2].ready;
  expect(host.results.map(r => [r.revision, r.status, r.question])).toEqual([
    [2, 'failed', 'Which test should have run?'], [3, 'completed', 'What now?'],
  ]);
  expect(host.captures.length).toBe(1);
});

for (const boundary of ['capture', 'checkpoint', 'session resume']) {
test(`closing during ${boundary} still queues feedback and a cancelled result without inference`, { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  const release = signal();
  if (boundary !== 'checkpoint') host.blockCapture(release.ready);
  else host.blockCheckpoint(release.ready);
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'Unexpected answer', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Why was this slow?' });
  await (boundary !== 'checkpoint' ? host.captureStarted.ready : host.checkpointStarted.ready);
  const form = await $.ui.mount(PANE);
  if (boundary === 'session resume') {
    await $.session.end({ reason: 'resume' });
    await $.command.run({ command: 'smart-router', args: 'debug Continue the investigation' });
  } else await form.press({ key: 'close' });
  release.resolve();
  await host.finished[0].ready;
  expect(host.captures.length).toBe(1);
  expect(calls).toBe(0);
  expect(host.results[0].status).toBe('cancelled');
  expect(host.forbidden).toEqual([]);
  if (boundary === 'session resume') {
    await form.redraw();
    expect(JSON.stringify(await form.drawn())).toContain('Continue the investigation');
    await $.command.run({ command: 'smart-router', args: 'debug Continue the investigation' });
    await host.finished[1].ready;
    expect(host.captures.length).toBe(1);
    expect(host.results.map(r => r.revision)).toEqual([1, 2]);
    expect(host.results.map(r => r.id)).toEqual([host.results[0].id, host.results[0].id]);
    expect(host.results[1].status).toBe('completed');
  }
  await form.unmount();
});
}

for (const outcome of ['API failure', 'blank answer']) {
test(`a diagnostic ${outcome} is submitted as failed without automatic model retries`, { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  let calls = 0;
  on('model.complete', () => {
    calls++;
    return { value: outcome === 'blank answer'
      ? { isAnswered: true, text: ' \n\u0007 ', usage: USAGE }
      : { isAnswered: false, reason: 'api-error', status: 429, error: 'rate_limit', usage: USAGE } };
  });
  await $.command.run({ command: 'smart-router', args: 'debug Did the route fail?' });
  await host.finished[0].ready;
  expect(calls).toBe(1);
  expect(host.results[0].status).toBe('failed');
  expect(host.forbidden).toEqual([]);
});
}

test('debug is inert without preview opt-in', async ($, on) => {
  const calls: string[] = [];
  on('process.run', () => { calls.push('process'); return { value: { exitCode: 0, stdout: '', stderr: '' } }; });
  on('model.complete', () => { calls.push('model'); return { value: { isAnswered: true, text: '', usage: USAGE } }; });
  const result = await $.command.run({ command: 'smart-router', args: 'debug question' });
  expect(result.text).toContain('Usage:');
  expect(calls).toEqual([]);
});

for (const failure of ['result enqueue', 'acknowledgment checkpoint']) {
test(`retrying after a failed ${failure} preserves its ID, revision and answer without new inference`, { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  if (failure === 'result enqueue') host.rejectResult(true);
  else host.rejectAcknowledgment(true);
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'Evidence is insufficient.', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Is this expected?' });
  await host.failedSave.ready;
  await $.command.run({ command: 'smart-router', args: 'debug Which test should I run next?' });
  expect(host.results.length).toBe(1);
  expect(calls).toBe(1);
  host.rejectResult(false);
  host.rejectAcknowledgment(false);
  const form = await $.ui.mount(PANE);
  await Promise.all([form.press({ key: 'retry-result' }), form.press({ key: 'retry-result' })]);
  await host.finished[0].ready;
  expect(host.results.length).toBe(2);
  expect(host.results[0]).toEqual(host.results[1]);
  expect(host.results[0].status).toBe('completed');
  expect(host.results[0].result).toContain('Evidence is insufficient.');
  expect(calls).toBe(1);
  expect(host.captures.length).toBe(1);
  await form.redraw();
  expect(JSON.stringify(await form.drawn())).toContain('Which test should I run next?');
  await form.unmount();
});
}

test('retry checkpoints an unsaved result before delivery and recovers the same revision after restart', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  host.rejectPending(true);
  host.rejectAcknowledgment(true);
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'Keep this exact answer.', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Is this expected?' });
  await host.failedPendingSave.ready;
  const form = await $.ui.mount(PANE);
  await form.press({ key: 'retry-result' });
  expect(host.results).toEqual([]);
  expect(calls).toBe(1);

  host.rejectPending(false);
  await form.press({ key: 'retry-result' });
  expect(host.results.length).toBe(1);
  expect(host.saved['smart-router-debug:session-1'].pending.result).toBe('Keep this exact answer.');
  await form.unmount();
  await $.session.end({ reason: 'resume' });
  host.rejectAcknowledgment(false);
  await $.command.run({ command: 'smart-router', args: 'debug' });
  const resumed = await $.ui.mount(PANE);
  await resumed.press({ key: 'retry-result' });
  await host.finished[0].ready;
  expect(host.results.length).toBe(2);
  expect(host.results[1]).toEqual(host.results[0]);
  expect(calls).toBe(1);
  expect(host.captures.length).toBe(1);
  await resumed.unmount();
});


test('debug selects the latest parent prompt and ignores child and meta messages', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  on('model.complete', () => ({ value: { isAnswered: true, text: 'Inspect the latest parent task.', usage: USAGE } }));
  for (const [uuid, extra, message] of [
    ['earlier-task', {}, {}], ['latest-task', {}, {}],
    ['child-task', { agentId: 'child-1' }, {}], ['meta-message', {}, { isMeta: true }],
  ] as const) {
    try {
      await $.session.append({ door: 'prompt', origin: { kind: 'person' }, uuid, ...extra,
        message: { type: 'user', content: [{ type: 'text', text: uuid }], ...message } });
    } catch (error) {
      // The native runner executes append hooks but has no transcript sink.
      if (!String(error).includes('no implementation for session.append')) throw error;
    }
  }
  await $.command.run({ command: 'smart-router', args: 'debug Which task is selected?' });
  await host.finished[0].ready;
  expect(host.targets).toEqual([]);
  expect(host.captures[0].argv[host.captures[0].argv.indexOf('--turn-id') + 1]).toBe('latest-task');
});

test('failed target inspection keeps the question and runs no capture or model until retry', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  host.rejectTarget(true);
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'The target is now available.', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Which task is selected?' });
  await host.selectionStopped.ready;
  const form = await $.ui.mount(PANE);
  expect(JSON.stringify(await form.drawn())).toContain('Which task is selected?');
  expect(host.captures).toEqual([]);
  expect(calls).toBe(0);
  host.rejectTarget(false);
  await form.input({ key: 'question', text: 'Which task is selected?' });
  await host.finished[0].ready;
  expect(host.results[0].status).toBe('completed');
  await form.unmount();
});

test('an empty session uses the Isaac metadata-only capture contract', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  host.selectTarget(null);
  on('model.complete', () => ({ value: { isAnswered: true, text: 'No earlier task is available.', usage: USAGE } }));
  await $.command.run({ command: 'smart-router', args: 'debug Check setup' });
  await host.finished[0].ready;
  expect(host.captures[0].argv).not.toContain('--turn-id');
  expect(host.captures[0].argv[host.captures[0].argv.indexOf('--session-id') + 1]).toBe('session-1');
  expect(host.results[0].status).toBe('completed');
});

test('bounded history drops whole exchanges while feedback keeps every complete answer', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  const first = 'First answer ' + 'a'.repeat(3100) + ' FIRST_EXCHANGE_END';
  const second = 'Second answer ' + 'b'.repeat(3100) + ' SECOND_EXCHANGE_END';
  const prompts: string[] = [];
  on('model.complete', ($, e) => {
    prompts.push(e.prompt);
    return { value: { isAnswered: true, text: [first, second, 'Follow-up answer'][prompts.length - 1], usage: USAGE } };
  });
  await $.command.run({ command: 'smart-router', args: 'debug First question' });
  await host.finished[0].ready;
  await $.command.run({ command: 'smart-router', args: 'debug Second question' });
  await host.finished[1].ready;
  await $.command.run({ command: 'smart-router', args: 'debug Third question' });
  await host.finished[2].ready;
  expect(prompts[2]).not.toContain('FIRST_EXCHANGE_END');
  expect(prompts[2]).toContain('User: Second question\nInvestigator: ' + second);
  expect(host.results.map(result => result.result)).toEqual([first, second, 'Follow-up answer']);
});

test('closing during inference records one cancelled revision and keeps a busy follow-up', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  const started = signal();
  const release = signal();
  let calls = 0;
  on('model.complete', async () => {
    calls++;
    started.resolve();
    await release.ready;
    return { value: { isAnswered: true, text: 'A late answer must not replace cancellation.', usage: USAGE } };
  });
  await $.command.run({ command: 'smart-router', args: 'debug Why was this slow?' });
  await started.ready;
  await $.command.run({ command: 'smart-router', args: 'debug Check the next step' });
  const form = await $.ui.mount(PANE);
  await form.press({ key: 'close' });
  release.resolve();
  await host.finished[0].ready;
  expect(calls).toBe(1);
  expect(host.results.map(result => [result.revision, result.status])).toEqual([[1, 'cancelled']]);
  expect(host.results[0].result).not.toContain('A late answer');
  await $.command.run({ command: 'smart-router', args: 'debug' });
  await form.redraw();
  expect(JSON.stringify(await form.drawn())).toContain('Check the next step');
  await form.unmount();
});


test('long UTF-8 answers remain deliverable after a failed save and session resume', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  host.rejectResult(true);
  const answer = 'Evidence: ' + '漢字😀'.repeat(4000);
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: answer, usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Explain the evidence' });
  await host.failedSave.ready;
  const recorded = host.results[0];
  expect(new TextEncoder().encode(recorded.result).length <= 32768).toBe(true);
  expect(recorded.result.startsWith('Evidence: 漢字😀')).toBe(true);
  expect(recorded.result).not.toContain('�');
  await $.session.end({ reason: 'resume' });
  host.rejectResult(false);
  await $.command.run({ command: 'smart-router', args: 'debug' });
  const form = await $.ui.mount(PANE);
  expect(JSON.stringify(await form.drawn())).not.toContain('could not be restored');
  await form.press({ key: 'retry-result' });
  await host.finished[0].ready;
  expect(host.results[1]).toEqual(recorded);
  expect(calls).toBe(1);
  expect(host.captures.length).toBe(1);
  await form.unmount();
});

test('an oversized latest exchange remains visible and supplies follow-up context after resume', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  const answer = 'The evidence shows a missing test. ' + 'supporting evidence '.repeat(500).trim();
  const prompts: string[] = [];
  on('model.complete', ($, e) => {
    prompts.push(e.prompt);
    return { value: { isAnswered: true, text: prompts.length === 1 ? answer : 'Run the omitted test.', usage: USAGE } };
  });
  await $.command.run({ command: 'smart-router', args: 'debug Explain the missing test' });
  await host.finished[0].ready;
  expect(host.results[0].result).toBe(answer);
  await $.session.end({ reason: 'resume' });
  await $.command.run({ command: 'smart-router', args: 'debug' });
  const form = await $.ui.mount(PANE);
  expect(JSON.stringify(await form.drawn())).toContain('The evidence shows a missing test.');
  await form.input({ key: 'question', text: 'Which test should I run?' });
  await host.finished[1].ready;
  expect(prompts[1]).toContain('User: Explain the missing test');
  expect(prompts[1]).toContain('Investigator: The evidence shows a missing test.');
  expect(host.captures.length).toBe(1);
  await form.unmount();
});

test('failed delivery of an interrupted request preserves the unsent follow-up', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  host.saved['smart-router-debug:session-1'] = {
    id: '10000000-0000-4000-8000-000000000001', sessionId: 'session-1', turnId: 'original-task',
    model: 'sonnet', question: 'Original question', history: [], revision: 0,
    executing: true, executingQuestion: 'Interrupted question', context: 'Frozen task evidence',
    environment: await freezeFeedbackEnvironment('session-1', {}, async () => ''),
  };
  host.rejectResult(true);
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'The follow-up answer.', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Keep this follow-up question' });
  await host.failedSave.ready;
  expect(calls).toBe(0);
  expect(host.results[0].question).toBe('Interrupted question');
  const form = await $.ui.mount(PANE);
  host.rejectResult(false);
  await form.press({ key: 'retry-result' });
  await host.finished[0].ready;
  await form.redraw();
  expect(JSON.stringify(await form.drawn())).toContain('"value":"Keep this follow-up question"');
  await form.input({ key: 'question', text: 'Keep this follow-up question' });
  await host.finished[1].ready;
  expect(host.results.at(-1).question).toBe('Keep this follow-up question');
  expect(host.results.at(-1).status).toBe('completed');
  expect(calls).toBe(1);
  expect(host.captures.length).toBe(0);
  await form.unmount();
});

for (const invalid of [null, [], {}, { message_id: 42 }]) {
test(`malformed target receipt ${JSON.stringify(invalid)} cannot start an investigation`, { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  host.setTargetResponse(invalid);
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'Unexpected answer', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Keep the target question' });
  await host.selectionStopped.ready;
  const form = await $.ui.mount(PANE);
  const drawn = JSON.stringify(await form.drawn());
  expect(drawn).toContain('Could not select a stable task');
  expect(drawn).toContain('Keep the target question');
  expect(host.captures.length).toBe(0);
  expect(calls).toBe(0);
  await form.unmount();
});
}

test('an Isaac client without target inspection explains the supported feedback fallback', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  host.rejectTarget('unsupported');
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'Unexpected answer', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Keep the target question' });
  await host.selectionStopped.ready;
  const form = await $.ui.mount(PANE);
  const drawn = JSON.stringify(await form.drawn());
  expect(drawn).toContain('/isaac-feedback');
  expect(drawn).toContain('does not support Smart Router debug');
  expect(drawn).toContain('Keep the target question');
  expect(host.captures.length).toBe(0);
  expect(calls).toBe(0);
  await form.unmount();
});


test('stopping before capture dispatch saves no feedback and starts no model request', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  const release = signal();
  host.blockInitialCheckpoint(release.ready);
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'Unexpected answer', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Check the missing test' });
  await host.initialCheckpointStarted.ready;
  const form = await $.ui.mount(PANE);
  await form.press({ key: 'stop' });
  release.resolve();
  await Promise.race([host.cancelledBeforeCapture.ready, host.finished[0].ready]);
  expect(host.captures).toEqual([]);
  expect(host.results).toEqual([]);
  expect(calls).toBe(0);
  await form.redraw();
  expect(JSON.stringify(await form.drawn())).toContain('Check the missing test');
  await form.unmount();
});


test('an overlong follow-up explains the limit without inference', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'Check the task instructions.', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Why were tests skipped?' });
  await host.finished[0].ready;
  const form = await $.ui.mount(PANE);
  await form.input({ key: 'question', text: 'x'.repeat(4001) });
  expect(JSON.stringify(await form.drawn())).toContain('4,000');
  expect(calls).toBe(1);
  expect(host.captures.length).toBe(1);
  expect(host.results.length).toBe(1);
  await form.unmount();
});

test('an initial checkpoint failure keeps the question without claiming capture was attempted', { options: OPTIONS }, async ($, on) => {
  const host = engine(on);
  host.rejectCheckpoint(true);
  let calls = 0;
  on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'Recovered answer.', usage: USAGE } }; });
  await $.command.run({ command: 'smart-router', args: 'debug Keep this question' });
  await host.failedCheckpoint.ready;
  const form = await $.ui.mount(PANE);
  const drawn = JSON.stringify(await form.drawn());
  expect(drawn).toContain('Could not save the investigation');
  expect(drawn).toContain('Keep this question');
  expect(drawn).not.toContain('Capture is unconfirmed');
  expect(host.captures).toEqual([]);
  expect(calls).toBe(0);
  host.rejectCheckpoint(false);
  await form.press({ key: 'retry-capture' });
  await host.finished[0].ready;
  expect(host.results[0].question).toBe('Keep this question');
  expect(host.captures.length).toBe(1);
  expect(calls).toBe(1);
  await form.unmount();
});

for (const entry of ['bare', 'inline']) {
  test(`a failed saved-investigation read preserves data and input for ${entry} debug`, { options: OPTIONS }, async ($, on) => {
    const host = engine(on);
    let calls = 0;
    on('model.complete', () => { calls++; return { value: { isAnswered: true, text: 'The saved answer.', usage: USAGE } }; });
    await $.command.run({ command: 'smart-router', args: 'debug Original question' });
    await host.finished[0].ready;
    const saved = JSON.stringify(host.saved);
    await $.session.end({ reason: 'resume' });
    host.rejectRead(true);
    const question = 'Keep this follow-up';
    await $.command.run({ command: 'smart-router', args: entry === 'inline' ? 'debug ' + question : 'debug' });
    const form = await $.ui.mount(PANE);
    expect(JSON.stringify(await form.drawn())).toContain('Saved investigation could not be read');
    if (entry === 'inline') expect(JSON.stringify(await form.drawn())).toContain(question);
    await form.input({ key: 'question', text: question });
    expect(JSON.stringify(host.saved)).toBe(saved);
    expect(host.captures.length).toBe(1);
    expect(calls).toBe(1);
    host.rejectRead(false);
    await form.press({ key: 'retry-load' });
    const restored = JSON.stringify(await form.drawn());
    expect(restored).toContain('The saved answer.');
    expect(restored).toContain(question);
    expect(JSON.stringify(host.saved)).toBe(saved);
    expect(calls).toBe(1);
    await form.input({ key: 'question', text: question });
    await host.finished[1].ready;
    expect(host.captures.length).toBe(1);
    expect(host.results[1].id).toBe(host.results[0].id);
    expect(host.results[1].question).toBe(question);
    expect(calls).toBe(2);
    await form.unmount();
  });
}

test('Auto keeps the debug hint hidden without an Isaac executable', { options: {
  ...OPTIONS, isaacExecutable: '', ENABLE_SMART_ROUTER_AUTO_MODE: '1',
  autoPicker: JSON.stringify({ model: 'auto', mainModel: 'sonnet', storeKey: 'main', description: 'Auto',
    models: [{ model: 'sonnet', autoModel: 'auto', label: 'Sonnet' }] }),
} }, async ($, on) => {
  engine(on, 'auto');
  on('command.describe', ($, e) => e);
  const described = await $.command.describe({ command: 'smart-router', description: 'Controls',
    argumentHint: 'on|off|logs|usage', isHidden: false, immediate: true });
  expect(described.isHidden).toBe(true);
  expect(described.argumentHint).not.toContain('debug');
});

test('a saved capture and session controls that carry the retired attachment key still restore', { options: OPTIONS }, async () => {
  const env = await freezeFeedbackEnvironment('session-1', {}, async () => '');
  expect(restoreFeedbackEnvironment({ ...env, ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT: '0' }, 'session-1')).toEqual(env);
  const frozen = await freezeFeedbackEnvironment(
    'session-1',
    { UCODE_SESSION_ENV_FILE: '/controls.json' },
    async () => JSON.stringify({ ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT: '0', ENABLE_SMART_ROUTING_V2: '0' }),
  );
  expect(frozen.ENABLE_SMART_ROUTING_V2).toBe('0');
});


test('retired savings controls are discarded from saved feedback and session controls', { options: OPTIONS }, async () => {
  const env = await freezeFeedbackEnvironment('session-1', {}, async () => '');
  const retired = 'ENABLE_SMART_ROUTING_SAVINGS';
  for (const value of ['0', '1']) {
    expect(restoreFeedbackEnvironment({ ...env, [retired]: value }, 'session-1')).toEqual(env);
    const frozen = await freezeFeedbackEnvironment(
      'session-1', { UCODE_SESSION_ENV_FILE: '/controls.json' },
      async () => JSON.stringify({ [retired]: value, ENABLE_SMART_ROUTING_V2: '0' }),
    );
    expect(frozen.ENABLE_SMART_ROUTING_V2).toBe('0');
    expect(frozen.UCODE_SESSION_ENV_FILE).toBe('');
    expect(frozen[retired]).toBe(undefined);
  }
  for (const invalid of ['unexpected', 42]) {
    expect(restoreFeedbackEnvironment({ ...env, [retired]: invalid }, 'session-1')).toBe(undefined);
  }
});
