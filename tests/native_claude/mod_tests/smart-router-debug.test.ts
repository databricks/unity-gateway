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
