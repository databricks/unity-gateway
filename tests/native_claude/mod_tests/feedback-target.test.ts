import type { On } from 'claude-code';
import { expect, test } from 'claude-code/testing';
import { createIsaacFeedbackState, registerIsaacFeedback, SESSION_CHANGED_MESSAGE } from '../hooks/isaac-feedback.ts';
import { deferred, formComponents, formElement, registeredHandlers, waitForStart } from './support/registered-handlers.ts';

const ORIGINAL = '11111111-1111-4111-8111-111111111111';
const LATER = '22222222-2222-4222-8222-222222222222';
const NEXT = '33333333-3333-4333-8333-333333333333';
const options = {
  ENABLE_SMART_ROUTING_V2: '0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1',
  ENABLE_SMART_ROUTER_ORCHESTRATOR: '0', unset: [],
  isaacExecutable: '/isaac/bin/isaac', isaacFeedbackDirectory: '/isaac/feedback',
};
const PANE = {
  plugin: 'ug-smart-router', surface: 'terminal', component: 'Pane', requestId: 'smart-router-feedback',
  props: { title: 'Isaac feedback', isFocused: true, bodyColumns: 56, placement: 'dock', scroll: { offset: 0, bodyRows: 6 }, view: {} },
} as const;

function feedbackSession(on: On, settings: {
  failure?: 'unplaced' | 'thrown';
  historyTarget?: string | null | (() => Promise<string | null>);
  sessionId?: () => Promise<string>;
  logs?: unknown[];
  otherUploads?: { category: string; text?: string }[];
  open?: (id: string) => Promise<void>;
  close?: (id: string) => void;
  inspect?: () => { exitCode: number; stdout: string; stderr: string };
} = {}) {
  const { failure, historyTarget = null, sessionId = async () => 'feedback-session', logs = [] } = settings;
  // The native engine runs the real mod; UI placement and Isaac's process are external boundaries.
  const uploads: (readonly string[])[] = [];
  const env: Record<string, string | undefined> = {
    ISAAC_SMART_ROUTER_FEEDBACK: '1', ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1',
  };
  let opens = 0;
  on('session.id', async () => ({ value: await sessionId() }));
  on('env.get', ($, e) => ({ value: env[e.name] }));
  on('env.set', ($, e) => { env[e.name] = e.value; return { value: undefined }; });
  on('fs.exists', () => ({ value: false }));
  on('ui.open', async ($, e) => {
    await settings.open?.(e.id);
    if (++opens === 1 && failure) {
      if (failure === 'thrown') throw new Error('Pane unavailable');
      return { value: { isPlaced: false, reason: 'No room for the pane' } };
    }
    return { value: { isPlaced: true } };
  });
  on('ui.close', ($, e) => { settings.close?.(e.id); return { value: undefined }; });
  on('ui.log', ($, e) => { logs.push(e); return { value: undefined }; });
  on('ui.toast', () => ({ value: undefined }));
  on('process.run', async ($, e) => {
    if (e.argv.includes('--with-evidence')) uploads.push(e.argv);
    const categoryIndex = e.argv.indexOf('--category');
    if (categoryIndex >= 0 && e.argv[categoryIndex + 1] === 'other') {
      settings.otherUploads?.push({ category: 'other', text: e.init?.stdin });
    }
    if (e.argv.includes('--inspect-target') && settings.inspect) return { value: settings.inspect() };
    return { value: { exitCode: 0, stdout: e.argv.includes('--inspect-target')
      ? JSON.stringify({ message_id: typeof historyTarget === 'function' ? await historyTarget() : historyTarget }) : '', stderr: '' } };
  });
  return () => uploads.map(argv => argv[argv.indexOf('--turn-id') + 1]);
}

function deferredFeedbackSession(on: On) {
  const started = deferred();
  const placement = deferred();
  const panes = new Set<string>();
  let defer = true;
  const targets = feedbackSession(on, {
    open: async id => {
      if (defer) { started.resolve(); await placement.promise; }
      panes.add(id);
    },
    close: id => { panes.delete(id); },
  });
  return {
    started: started.promise, panes, targets,
    allowFollowingForms: () => { defer = false; },
    release: () => { defer = false; placement.resolve(); },
  };
}


async function prompt($: any, uuid: string, text = 'A task'): Promise<void> {
  try {
    await $.session.append({ door: 'prompt', origin: { kind: 'person' }, uuid,
      message: { type: 'user', content: [{ type: 'text', text }] } });
  } catch (error) {
    // The component runner delivers this hook before rejecting its missing append primitive.
    if (!String(error).includes('no implementation for session.append')) throw error;
  }
}

async function submit($: any): Promise<void> {
  await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  const form = await $.ui.mount(PANE);
  await form.input({ key: 'reason', text: 'The original task was too slow' });
  await form.unmount();
}

for (const failure of ['unplaced', 'thrown'] as const) {
  test(`feedback retry retains its task after the ${failure} form`, { options }, async ($, on) => {
    const targets = feedbackSession(on, { failure });
    await prompt($, ORIGINAL);
    const failed = await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
    expect(failed.text).toContain('Could not open');
    await prompt($, LATER);
    await submit($);
    expect(targets()).toEqual([ORIGINAL]);

    if (failure === 'unplaced') {
      await prompt($, NEXT);
      await submit($);
      expect(targets()).toEqual([ORIGINAL, NEXT]);
    }
  });
}

test('cancelling feedback lets the next report select a new task', { options }, async ($, on) => {
  const targets = feedbackSession(on);
  await prompt($, ORIGINAL);
  await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  const form = await $.ui.mount(PANE);
  await form.press({ key: 'cancel' });
  await form.unmount();
  expect(targets()).toEqual([]);

  await prompt($, LATER);
  await submit($);
  expect(targets()).toEqual([LATER]);
});

for (const boundary of [
  { name: 'externally closing feedback lets the next report select a new task',
    event: 'ui.close', input: { id: PANE.requestId, origin: { kind: 'person' } }, close: 'resolve' },
  { name: 'session cleanup continues if closing the feedback form fails',
    event: 'session.end', input: { reason: 'clear' }, close: 'reject' },
  { name: 'session cleanup continues while closing the feedback form stalls',
    event: 'session.end', input: { reason: 'clear' }, close: 'stall' },
] as const) {
  test(boundary.name, async () => {
    // Drive host closure and rejected engine promises through the registered handlers.
    const handlers = registeredHandlers();
    registerIsaacFeedback(handlers.on, createIsaacFeedbackState(), options.isaacExecutable, options.isaacFeedbackDirectory);
    const targets: string[] = [];
    let closes = 0;
    const emit = (event: string, input: any) => handlers.emit(engine, event, input);
    const engine: any = {
      env: { get: async (key: string) => key === 'ISAAC_SMART_ROUTER_FEEDBACK' ? '1' : undefined },
      session: { id: async () => 'feedback-session' },
      process: { run: async (argv: string[]) => {
        if (argv.includes('--with-evidence')) targets.push(argv[argv.indexOf('--turn-id') + 1]);
        return { exitCode: 0, stdout: '', stderr: '' };
      } },
      ui: {
        open: async () => ({ isPlaced: true }),
        close: async (input: any) => {
          if (++closes === 1 && boundary.close === 'stall') return new Promise(() => {});
          if (boundary.close === 'reject') throw new Error('Pane already closed');
          return emit('ui.close', { ...input, origin: { kind: 'plugin' } });
        },
        invalidate: () => {}, log: () => {}, toast: () => {},
        resolve: formComponents,
      },
    };
    await emit('session.append', { door: 'prompt', uuid: ORIGINAL, message: {} });
    await emit('command.run', { command: 'isaac-feedback', args: '--category smart-routing' });
    let forwarded = false;
    await handlers.emit(engine, boundary.event, boundary.input, async () => {
      forwarded = true;
      return {};
    });
    expect(forwarded).toBe(true);
    expect(targets).toEqual([]);
    await emit('session.append', { door: 'prompt', uuid: LATER, message: {} });
    await emit('command.run', { command: 'isaac-feedback', args: '--category smart-routing' });
    const form = await emit('ui.render', PANE);
    await formElement(form, 'reason').onSubmit('A later task failed');
    expect(targets).toEqual([LATER]);
  });
}

test('retrying feedback from an empty session cannot select a later task', { options }, async ($, on) => {
  const logs: unknown[] = [];
  const targets = feedbackSession(on, { failure: 'unplaced', logs });
  await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  await prompt($, LATER);
  await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  const form = await $.ui.mount(PANE);
  const rendered = JSON.stringify(await form.drawn());
  expect(rendered).toContain('no prior task');
  await form.input({ key: 'reason', text: 'The original task was too slow' });
  await form.unmount();
  expect(targets()).toEqual(['no-prior-task']);
  expect(JSON.stringify(logs)).toContain('No earlier task was found');
  logs.length = 0;

  await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  const nextForm = await $.ui.mount(PANE);
  expect(JSON.stringify(await nextForm.drawn())).not.toContain('no prior task');
  await nextForm.input({ key: 'reason', text: 'The later task was too slow' });
  await nextForm.unmount();
  expect(targets()).toEqual(['no-prior-task', LATER]);
  expect(JSON.stringify(logs)).not.toContain('No earlier task was found');
});

test('clearing the session discards an unsubmitted feedback target', { options }, async ($, on) => {
  const targets = feedbackSession(on, { failure: 'unplaced' });
  on('session.end', () => ({ sessionId: 'feedback-session' }));
  await prompt($, ORIGINAL);
  await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  await $.session.end({ reason: 'clear' });
  await prompt($, LATER);
  await submit($);
  expect(targets()).toEqual([LATER]);
});

test('clearing the session closes an open feedback form', { options }, async ($, on) => {
  const panes = new Set<string>();
  const targets = feedbackSession(on, {
    open: async id => { panes.add(id); },
    close: id => { panes.delete(id); },
  });
  on('session.end', () => ({ sessionId: 'feedback-session' }));
  await prompt($, ORIGINAL);
  await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  expect(Array.from(panes)).toEqual(['smart-router-feedback']);
  await $.session.end({ reason: 'clear' });
  expect(Array.from(panes)).toEqual([]);
  expect(targets()).toEqual([]);
  await prompt($, LATER);
  await submit($);
  expect(targets()).toEqual([LATER]);
});

for (const [failure, category] of [['unplaced', 'explicit'], ['thrown', 'picker']] as const) {
  test(`new feedback text selects the current task after the ${failure} form (${category})`, { options }, async ($, on) => {
    const targets = feedbackSession(on, { failure });
    await prompt($, ORIGINAL);
    await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
    await prompt($, LATER);
    await $.command.run({ command: 'isaac-feedback', args: category === 'explicit'
      ? '--category smart-routing The later task selected the wrong model'
      : 'The later task selected the wrong model' });
    if (category === 'picker') {
      const form = await $.ui.mount(PANE);
      await form.press({ key: 'routing' });
      await form.unmount();
    }
    expect(targets()).toEqual([LATER]);
  });
}

test('a failed form retains the task found in restored history', { options }, async ($, on) => {
  const targets = feedbackSession(on, { failure: 'unplaced', historyTarget: ORIGINAL });
  await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  await prompt($, LATER);
  await submit($);
  expect(targets()).toEqual([ORIGINAL]);
});

test('a prompt observed during history lookup becomes the initial feedback target', { options }, async ($, on) => {
  const started = deferred();
  const inspection = deferred<string>();
  const targets = feedbackSession(on, { historyTarget: () => { started.resolve(); return inspection.promise; } });
  const opening = $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  try {
    await waitForStart(started.promise, 'initial target lookup');
    await prompt($, LATER, 'Explain the new cache entry');
  } finally {
    inspection.resolve(ORIGINAL);
    await opening;
  }
  await prompt($, NEXT, 'Check memory usage');
  const form = await $.ui.mount(PANE);
  try {
    const rendered = JSON.stringify(await form.drawn());
    expect(rendered).toContain('Explain the new cache entry');
    expect(rendered).not.toContain('Check memory usage');
    await form.input({ key: 'reason', text: 'The cache explanation was incomplete' });
  } finally {
    await form.unmount();
  }
  expect(targets()).toEqual([LATER]);
});

test('resuming another session selects its history instead of the abandoned form', { options }, async ($, on) => {
  const targets = feedbackSession(on, { failure: 'unplaced', historyTarget: LATER });
  on('session.end', () => ({ sessionId: 'feedback-session' }));
  await prompt($, ORIGINAL);
  await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  await $.session.end({ reason: 'resume' });
  await submit($);
  expect(targets()).toEqual([LATER]);
});

test('cancelling the category picker discards a retried form target', { options }, async ($, on) => {
  const targets = feedbackSession(on, { failure: 'unplaced' });
  await prompt($, ORIGINAL);
  await $.command.run({ command: 'isaac-feedback', args: '' });
  await prompt($, LATER);
  await $.command.run({ command: 'isaac-feedback', args: '' });
  const form = await $.ui.mount(PANE);
  await form.press({ key: 'cancel' });
  await form.unmount();
  expect(targets()).toEqual([]);
  await submit($);
  expect(targets()).toEqual([LATER]);
});


test('a retained feedback form identifies its earlier task', { options }, async ($, on) => {
  const targets = feedbackSession(on, { failure: 'unplaced' });
  const longContext = 'Additional task context. '.repeat(2000);
  const prefix = 'Summarize\u200bthe\nparser\0error '.padEnd(119, 'x');
  await prompt($, ORIGINAL, prefix + '\u{1f680}' + longContext);
  await $.command.run({ command: 'isaac-feedback', args: '' });
  await prompt($, LATER, 'Explain the new cache entry');
  await $.command.run({ command: 'isaac-feedback', args: '' });
  const form = await $.ui.mount(PANE);
  const drawn: any = await form.drawn();
  const rendered = JSON.stringify(drawn);
  expect(rendered).toContain('earlier task');
  const preview = drawn.children.find((node: any) => node.type === 'Text'
    && node.children?.some((text: unknown) => typeof text === 'string'
      && text.startsWith('Summarize the parser error')))?.children.join('');
  expect(rendered).not.toContain(longContext);
  expect(preview).toContain('Summarize the parser error');
  expect(Array.from(preview).length).toBeLessThanOrEqual(120);
  expect(preview).toContain('\u{1f680}');
  expect(rendered).not.toContain('Explain the new cache entry');
  await form.press({ key: 'routing' });
  await form.redraw();
  await form.input({ key: 'reason', text: 'The earlier summary was incomplete' });
  expect(targets()).toEqual([ORIGINAL]);
  await form.unmount();
});

test('feedback previews exclude text beyond the examined input prefix', { options }, async ($, on) => {
  feedbackSession(on);
  await prompt($, ORIGINAL, 'Summarize the parser error'.padEnd(2000, '\n') + 'Outside the examined prefix');
  await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  await prompt($, LATER, 'Explain the new cache entry');
  const form = await $.ui.mount(PANE);
  const rendered = JSON.stringify(await form.drawn());
  expect(rendered).toContain('Summarize the parser error');
  expect(rendered).not.toContain('Outside the examined prefix');
  await form.unmount();
});

test('submitting Other feedback ends a pending report before the next task report', { options }, async ($, on) => {
  const otherUploads: { category: string; text?: string }[] = [];
  const targets = feedbackSession(on, { failure: 'unplaced', otherUploads });
  await prompt($, ORIGINAL);
  await $.command.run({ command: 'isaac-feedback', args: '' });
  await prompt($, LATER);
  await $.command.run({ command: 'isaac-feedback', args: '' });
  const form = await $.ui.mount(PANE);
  await form.press({ key: 'other' });
  await form.redraw();
  await form.input({ key: 'reason', text: 'A general product suggestion' });
  await form.unmount();
  expect(otherUploads).toEqual([{ category: 'other', text: 'A general product suggestion' }]);
  await submit($);
  expect(targets()).toEqual([LATER]);
});


test('a target lookup finishing after session end cannot restore the old report', { options }, async ($, on) => {
  const started = deferred();
  const inspection = deferred<string>();
  const targets = feedbackSession(on, { historyTarget: () => { started.resolve(); return inspection.promise; } });
  on('session.end', () => ({ sessionId: 'feedback-session' }));
  const opening = $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  let result: any;
  try {
    await waitForStart(started.promise, 'target lookup');
    await $.session.end({ reason: 'clear' });
    await prompt($, LATER);
  } finally {
    inspection.resolve(ORIGINAL);
    result = await opening;
  }
  expect(result.text).toBe(SESSION_CHANGED_MESSAGE);
  expect(targets()).toEqual([]);
  await submit($);
  expect(targets()).toEqual([LATER]);
});


for (const replacement of ['form', 'submitted'] as const) {
  test(`a delayed history lookup cannot replace a newer ${replacement} report`, { options }, async ($, on) => {
    const started = deferred();
    const inspection = deferred<string>();
    const panes = new Set<string>();
    const targets = feedbackSession(on, {
      historyTarget: () => { started.resolve(); return inspection.promise; },
      open: async id => { panes.add(id); },
      close: id => { panes.delete(id); },
    });
    const opening = $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
    let result: any;
    try {
      await waitForStart(started.promise, 'target lookup');
      await prompt($, LATER);
      await $.command.run({ command: 'isaac-feedback', args: replacement === 'form'
        ? 'The later task selected the wrong model'
        : '--category smart-routing The later task selected the wrong model' });
    } finally {
      inspection.resolve(ORIGINAL);
      result = await opening;
    }
    expect(result.text ?? '').toBe('');
    expect(panes.has(PANE.requestId)).toBe(replacement === 'form');
    if (replacement === 'form') {
      const form = await $.ui.mount(PANE);
      await form.press({ key: 'routing' });
      await form.unmount();
    }
    expect(targets()).toEqual([LATER]);
    await prompt($, NEXT);
    await submit($);
    expect(targets()).toEqual([LATER, NEXT]);
  });
}

test('an empty retry retains the direct-text target after environment preparation fails', { options }, async ($, on) => {
  let rejectPreparation = false;
  const targets = feedbackSession(on, { sessionId: async () => {
    if (rejectPreparation) throw new Error('Session environment is unavailable');
    return 'feedback-session';
  } });
  await prompt($, ORIGINAL);
  rejectPreparation = true;
  const failed = await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing The original task failed' });
  expect(failed.text).toContain('Could not prepare feedback');
  expect(targets()).toEqual([]);
  rejectPreparation = false;
  await prompt($, LATER);
  await submit($);
  expect(targets()).toEqual([ORIGINAL]);
});

test('a session change while preparing the environment cannot upload the old task', { options }, async ($, on) => {
  const started = deferred();
  const reading = deferred();
  let sessionId = 'feedback-session';
  let defer = false;
  const targets = feedbackSession(on, { sessionId: async () => {
    if (defer) { started.resolve(); await reading.promise; }
    return sessionId;
  } });
  on('session.end', () => ({ sessionId }));
  await prompt($, ORIGINAL);
  defer = true;
  const sending = $.command.run({ command: 'isaac-feedback', args: '--category smart-routing The earlier task failed' });
  let result: any;
  try {
    await waitForStart(started.promise, 'feedback environment read');
    await $.session.end({ reason: 'resume' });
    sessionId = 'resumed-feedback-session';
    await prompt($, LATER);
  } finally {
    defer = false;
    reading.resolve();
    result = await sending;
  }
  expect(result.text).toBe(SESSION_CHANGED_MESSAGE);
  expect(targets()).toEqual([]);
  await submit($);
  expect(targets()).toEqual([LATER]);
});

test('an open feedback form identifies its earlier task after a new prompt', { options }, async ($, on) => {
  const targets = feedbackSession(on);
  await prompt($, ORIGINAL, 'Summarize the parser error');
  await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  const form = await $.ui.mount(PANE);
  expect(JSON.stringify(await form.drawn())).not.toContain('Summarize the parser error');

  await prompt($, LATER, 'Explain the new cache entry');
  const rendered = JSON.stringify(await form.drawn());
  expect(rendered).toContain('earlier task');
  expect(rendered).toContain('Summarize the parser error');
  expect(rendered).not.toContain('Explain the new cache entry');
  await form.input({ key: 'reason', text: 'The earlier summary was incomplete' });
  expect(targets()).toEqual([ORIGINAL]);
  await form.unmount();
});

test('a prompt redraws an open form that retains its task', async () => {
  // Count redraw requests directly; the component runner redraws on every read.
  const handlers = registeredHandlers();
  registerIsaacFeedback(handlers.on, createIsaacFeedbackState(), options.isaacExecutable, options.isaacFeedbackDirectory);
  let redraws = 0;
  const engine: any = {
    env: { get: async (key: string) => key === 'ISAAC_SMART_ROUTER_FEEDBACK' ? '1' : undefined },
    session: { id: async () => 'feedback-session' },
    process: { run: async () => ({ exitCode: 0, stdout: '', stderr: '' }) },
    ui: { open: async () => ({ isPlaced: true }), close: async () => ({}), invalidate: () => { redraws++; },
      log: () => {}, toast: () => {}, resolve: formComponents },
  };
  const emit = (event: string, input: any) => handlers.emit(engine, event, input);
  await emit('session.append', { door: 'prompt', uuid: ORIGINAL, message: { content: 'Summarize the parser error' } });
  await emit('command.run', { command: 'isaac-feedback', args: '--category smart-routing' });
  const before = redraws;
  await emit('session.append', { door: 'prompt', uuid: LATER, message: { content: 'Explain the new cache entry' } });
  expect(redraws).toBeGreaterThan(before);
});

test('Escape while an Auto form opens returns no failure to the Auto caller', async () => {
  // register.ts drops this result once Escape releases its request, so check the returned contract directly.
  const handlers = registeredHandlers();
  const state = createIsaacFeedbackState();
  registerIsaacFeedback(handlers.on, state, options.isaacExecutable, options.isaacFeedbackDirectory);
  const started = deferred();
  const placement = deferred();
  const engine: any = {
    env: { get: async () => undefined },
    session: { id: async () => 'feedback-session' },
    process: { run: async () => ({ exitCode: 0, stdout: '', stderr: '' }) },
    ui: { open: async () => { started.resolve(); await placement.promise; return { isPlaced: true }; },
      close: async () => ({}), invalidate: () => {}, log: () => {}, toast: () => {}, resolve: formComponents },
  };
  const emit = (event: string, input: any) => handlers.emit(engine, event, input);
  await emit('session.append', { door: 'prompt', uuid: ORIGINAL, message: { content: 'A task' } });
  await emit('session.append', { door: 'command', uuid: 'model-notice', message: { content: '' } });
  Object.assign(state, { readRoutingEnabled: async () => true, disableRouting: async () => ({ kind: 'command-success' }),
    cancelRoutingOff: () => {}, paneId: 'auto-main' });
  const opening = state.openAutoRoutingOff!('system.ai.claude-opus-5');
  let result: string | undefined;
  try {
    await waitForStart(started.promise, 'Auto feedback pane open');
    await emit('ui.close', { id: 'auto-main', origin: { kind: 'person' } });
  } finally {
    placement.resolve();
    result = await opening;
  }
  expect(result).toBe('');
});

test('a form finishing opening after session end is closed before a new report', { options }, async ($, on) => {
  const session = deferredFeedbackSession(on);
  on('session.end', () => ({ sessionId: 'feedback-session' }));
  await prompt($, ORIGINAL);
  const opening = $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  let result: any;
  try {
    await waitForStart(session.started, 'feedback pane open');
    await $.session.end({ reason: 'resume' });
    await prompt($, LATER);
  } finally {
    session.release();
    result = await opening;
  }
  expect(result.text).toBe(SESSION_CHANGED_MESSAGE);
  expect(Array.from(session.panes)).toEqual([]);
  expect(session.targets()).toEqual([]);
  await submit($);
  expect(session.targets()).toEqual([LATER]);
});

test('a failed target lookup can retry and select restored history', { options }, async ($, on) => {
  let fail = true;
  const targets = feedbackSession(on, {
    inspect: () => {
      if (fail) { fail = false; return { exitCode: 1, stdout: '', stderr: 'History is unavailable' }; }
      return { exitCode: 0, stdout: JSON.stringify({ message_id: ORIGINAL }), stderr: '' };
    },
  });
  const failed = await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  expect(failed.text).toContain('Could not open');
  expect(targets()).toEqual([]);
  await submit($);
  expect(targets()).toEqual([ORIGINAL]);
});


test('feedback skips malformed text blocks and forwards the prompt', async () => {
  const handlers = registeredHandlers();
  registerIsaacFeedback(handlers.on, createIsaacFeedbackState(), options.isaacExecutable, options.isaacFeedbackDirectory);
  const engine: any = {
    env: { get: async (key: string) => key === 'ISAAC_SMART_ROUTER_FEEDBACK' ? '1' : undefined },
    ui: { open: async () => ({ isPlaced: true }), invalidate: () => {}, resolve: formComponents },
  };
  const input = { door: 'prompt', uuid: ORIGINAL, message: { content: [
    { type: 'text', text: 'Summarize' },
    { type: 'text' },
    { type: 'text', text: 'the parser error' },
  ] } };
  const forwarded = await handlers.emit(engine, 'session.append', input, async event => event);
  expect(forwarded).toEqual(input);
  await handlers.emit(engine, 'command.run', { command: 'isaac-feedback', args: '--category smart-routing' });
  await handlers.emit(engine, 'session.append', {
    door: 'prompt', uuid: LATER, message: { content: 'A later task' },
  });
  const rendered = JSON.stringify(await handlers.emit(engine, 'ui.render', PANE));
  expect(rendered).toContain('Summarize the parser error');
  expect(rendered).not.toContain('A later task');
});

test('feedback preview collection stops after its multi-block prefix', async () => {
  const handlers = registeredHandlers();
  registerIsaacFeedback(handlers.on, createIsaacFeedbackState(), options.isaacExecutable, options.isaacFeedbackDirectory);
  const engine: any = {
    env: { get: async (key: string) => key === 'ISAAC_SMART_ROUTER_FEEDBACK' ? '1' : undefined },
    ui: { open: async () => ({ isPlaced: true }), invalidate: () => {}, resolve: formComponents },
  };
  const emit = (event: string, input: any) => handlers.emit(engine, event, input);
  let tailReads = 0;
  // Getters expose work beyond the prefix without allocating a large joined prompt.
  const tail = Array.from({ length: 5000 }, () => ({
    get type() { tailReads++; return 'text'; },
    get text() { tailReads++; return 'Outside the examined prefix'; },
  }));
  await emit('session.append', { door: 'prompt', uuid: ORIGINAL, message: { content: [
    { type: 'text', text: '' },
    { type: 'text', text: 'Summarize\u200bthe' },
    { type: 'image' },
    { type: 'text', text: 'parser\nerror \u{1f680}' + '\n'.repeat(2000) },
    ...tail,
  ] } });
  expect(tailReads).toBe(0);
  await emit('command.run', { command: 'isaac-feedback', args: '--category smart-routing' });
  await emit('session.append', { door: 'prompt', uuid: LATER, message: { content: 'A later task' } });
  const rendered = JSON.stringify(await emit('ui.render', PANE));
  expect(rendered).toContain('Summarize the parser error \u{1f680}');
  expect(rendered).not.toContain('Outside the examined prefix');
});

test('a stale opening form cannot close its replacement report', { options }, async ($, on) => {
  const session = deferredFeedbackSession(on);
  on('session.end', () => ({ sessionId: 'feedback-session' }));
  await prompt($, ORIGINAL);
  const opening = $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
  let result: any;
  try {
    await waitForStart(session.started, 'feedback pane open');
    await $.session.end({ reason: 'resume' });
    await prompt($, LATER);
    session.allowFollowingForms();
    await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
    expect(Array.from(session.panes)).toEqual([PANE.requestId]);
  } finally {
    session.release();
    result = await opening;
  }
  expect(result.text ?? '').toBe('');
  expect(Array.from(session.panes)).toEqual([PANE.requestId]);
  expect(session.targets()).toEqual([]);
  const form = await $.ui.mount(PANE);
  await form.input({ key: 'reason', text: 'The replacement task was too slow' });
  await form.unmount();
  expect(session.targets()).toEqual([LATER]);
});


for (const completion of ['submit', 'cancel', 'direct-text'] as const) {
  test(`a late form closes after its replacement finishes by ${completion}`, { options }, async ($, on) => {
    const session = deferredFeedbackSession(on);
    on('session.end', () => ({ sessionId: 'feedback-session' }));
    await prompt($, ORIGINAL);
    const opening = $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
    let result: any;
    let panesBeforeRelease: string[] = [];
    try {
      await waitForStart(session.started, 'feedback pane open');
      await $.session.end({ reason: 'resume' });
      await prompt($, LATER);
      session.allowFollowingForms();
      if (completion === 'direct-text') {
        await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing The replacement task was too slow' });
      } else {
        await $.command.run({ command: 'isaac-feedback', args: '--category smart-routing' });
        const form = await $.ui.mount(PANE);
        if (completion === 'cancel') await form.press({ key: 'cancel' });
        else await form.input({ key: 'reason', text: 'The replacement task was too slow' });
        await form.unmount();
      }
      panesBeforeRelease = Array.from(session.panes);
    } finally {
      session.release();
      result = await opening;
    }
    expect(result.text ?? '').toBe('');
    expect(panesBeforeRelease).toEqual([]);
    expect(Array.from(session.panes)).toEqual([]);
    expect(session.targets()).toEqual(completion === 'cancel' ? [] : [LATER]);
    await $.session.end({ reason: 'clear' });
    expect(Array.from(session.panes)).toEqual([]);
  });
}
