import type { On, PromptOrigin } from 'claude-code';
import { expect, mock, test } from 'claude-code/testing';
import {
  LOGS_DETAILS_HINT, SMART_ROUTER_OFF_REPLY, UNSUPPORTED_MODEL_LIST_WARNING, UNSUPPORTED_ROUTER_STATE, VALIDATION_FAILED_WARNING,
  VALIDATION_TIMED_OUT_REASON,
} from '../hooks/constants.ts';
import { register } from '../hooks/register.ts';
import { FEEDBACK_OUTDATED_ISAAC_CAUSE, SESSION_CHANGED_MESSAGE } from '../hooks/isaac-feedback.ts';
import { deferred, formComponents, formElement, registeredHandlers, waitForStart } from './support/registered-handlers.ts';

// Auto routes until the route validation rejects or fails, keeps the verdict for later Auto
// picks, and reruns a failed check when the person chooses Auto again.
const MAIN = 'system.ai.claude-sonnet-5';
const MANUAL = 'system.ai.claude-opus-5';
const AUTO_ALIAS = 'ug-auto-111111111111-claude-sonnet-5';
const AUTO = {
  model: AUTO_ALIAS, mainModel: MAIN, storeKey: 'main-model', description: 'Smart routed',
  models: [{ model: MAIN, label: 'Sonnet 5', autoModel: AUTO_ALIAS }],
};
const VALIDATE = ['/bin/ug', 'validate'];
const FLAGS = {
  ENABLE_SMART_ROUTING_V2: '0',
  ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1',
  ENABLE_SMART_ROUTER_ORCHESTRATOR: '0',
  ENABLE_SMART_ROUTER_AUTO_MODE: '1',
};
const OPTIONS = {
  ...FLAGS,
  autoPicker: JSON.stringify(AUTO),
  startupValidation: '1',
  validateCommand: VALIDATE,
  logsCommand: ['/bin/ug', 'smart-router-logs'],
  unset: [],
};
const ROUTE_LISTS = { eligible_route_options: [], ineligible_route_options: [], available_route_options: [], validation_ms: 300 };
const SUPPORTED = { routing_disabled: false };
const UNSUPPORTED = { routing_disabled: true, routing_unsupported_reason: 'insufficient_eligible_options', ...ROUTE_LISTS };
const FAILED = {
  routing_disabled: true, validation_failed: true, validation_failure_reason: 'Smart Router returned an error (HTTP 503)', ...ROUTE_LISTS,
};
const FAILED_BAD_REQUEST = {...FAILED, validation_failure_reason:'Smart Router returned an error (HTTP 400)'};
const RESULT_PATH = '/session/env.validation.json';
const BAND = 'unity gateway smart router';
const REENABLE = "Reenable with Auto in '/model'";
const OFF_HINT = 'smart router OFF';
// Claude 2.1.290 has no transcript sink, but it still runs the hook up to next(e).
const NO_TRANSCRIPT_SINK = 'no implementation for session.append';
const START = { surface: 'terminal', isInteractive: true, cwd: '/work' } as const;
const ABOVE_PROMPT = { plugin: 'ug-smart-router', component: 'AbovePrompt', surface: 'terminal', props: {} } as const;

const flush = async () => {
  for (let i = 0; i < 10; i++) await new Promise((resolve) => setTimeout(resolve, 0));
};

function queuedClock(on: On) {
  const afters: (() => void)[] = [];
  const intervals: (() => void)[] = [];
  on('clock.now', () => ({value:0}));
  on('clock.after', () => new Promise(resolve => { afters.push(() => resolve({value:undefined})); }));
  on('clock.every', () => new Promise(resolve => { intervals.push(() => resolve({value:undefined})); }));
  return {
    async advance(ms: number) {
      if (ms > 0) intervals.shift()?.();
      else afters.shift()?.();
      await flush();
    },
    async drain() {
      for (const resolve of afters.splice(0)) resolve();
      await flush();
    },
  };
}

async function confirmModel($: any, model: string, kept = false, origin: PromptOrigin = {kind:'engine'}): Promise<void> {
  try {
    await $.session.append({
      door:'command', origin, uuid:'model-confirmation',
      message:{type:'system', content:[{type:'text', text:`<local-command-stdout>${kept ? 'Kept model as' : 'Set model to'} \`${model}\`</local-command-stdout>`}]},
    });
  } catch (error) {
    if (!String(error).includes(NO_TRANSCRIPT_SINK)) throw error;
  }
}

// The engine beneath the mod. Python's result file stays pending until `publish`, and the
// toggle validator answers `validator.stdout` once `validator.gate` resolves.
function autoSession($: any, on: On, initial: string, clockOverride?: Pick<ReturnType<typeof mock.clock>, 'advance'>) {
  let selected = initial;
  const env: Record<string, string | undefined> = {
    ...FLAGS,
    UCODE_SMART_ROUTER_PYTHON: '/ug/python',
    UCODE_SESSION_ENV_FILE: '/session/env.json',
  };
  const files: Record<string, string | undefined> = { '/session/env.json': '{}' };
  const validator: { stdout: string; runs: number; gate?: Promise<void> } = { stdout: JSON.stringify(SUPPORTED), runs: 0 };
  const recorded: unknown[] = [];
  const tails: unknown[] = [];
  const transcript: string[] = [];
  const commands: string[] = [];
  const toasts: string[] = [];
  const panes = new Set<string>();
  const opened: string[] = [];
  const feedbackCommands: string[][] = [];
  const native: {
    confirmModel?: (model: string) => Promise<void>;
    placePane?: (id: string) => boolean;
    beforeClose?: (id: string) => void;
    beforeOff?: () => Promise<void>;
    offError?: string;
    offAttempts: number;
  } = {offAttempts:0};
  on('env.get', ($, e) => ({ value: env[e.name] }));
  on('env.set', ($, e) => {
    env[e.name] = e.value;
    return { value: undefined };
  });
  on('session.model', () => ({ value: selected }));
  on('session.id', () => ({ value: 'auto-validation' }));
  on('session.usage', () => ({ value: { context: { window: 200000, tokens: 0 } } }));
  on('settings.read', () => ({ value: { modelOverrides: { [AUTO_ALIAS]: MAIN } } }));
  on('store.get', () => ({ value: undefined }));
  on('store.keys', () => ({ value: [] }));
  on('fs.exists', () => ({ value: false }));
  on('fs.read', ($, e) => {
    const value = files[e.path];
    if (value === undefined) throw new Error('pending');
    return { value };
  });
  on('process.run', async ($, e) => {
    if (e.argv.includes('--disable-smart-routing')) {
      native.offAttempts++;
      await native.beforeOff?.();
      if (native.offError) return {value:{exitCode:1, stderr:native.offError, stdout:''}};
      const feedbackRequired = (e.init?.env?.ISAAC_SMART_ROUTER_FEEDBACK ?? env.ISAAC_SMART_ROUTER_FEEDBACK) === '1'
        && (e.init?.env?.SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING ?? env.SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING) !== '1';
      const reasonIndex = e.argv.indexOf('--smart-router-feedback');
      const reason = reasonIndex < 0 ? '' : e.argv[reasonIndex + 1] ?? '';
      const controls = JSON.parse(files['/session/env.json'] ?? '{}');
      const routed = !['ENABLE_SMART_ROUTING_V2', 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY'].every(key => controls[key] === '0');
      if (routed && feedbackRequired && reason.trim().length < 16) {
        return {value:{exitCode:2, stderr:'Turning Smart Router off requires a reason of at least 16 characters.', stdout:''}};
      }
      files['/session/env.json'] = JSON.stringify({
        ENABLE_SMART_ROUTING_V2:'0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY:'0', ENABLE_SMART_ROUTER_ORCHESTRATOR:'0',
      });
    }
    if (e.argv.includes('--enable-smart-routing')) files['/session/env.json'] = '{}';
    if (e.argv[1] === 'feedback') feedbackCommands.push([...e.argv]);
    if (e.argv[1] === VALIDATE[1]) {
      validator.runs++;
      await validator.gate;
      return { value: { exitCode: 0, stderr: '', stdout: validator.stdout } };
    }
    if (e.argv[1] === 'smart-router-logs') {
      const source = e.argv.at(-1);
      recorded.push(source === '-' ? JSON.parse(e.init?.stdin ?? 'null') : source);
    }
    return { value: { exitCode: 0, stderr: '', stdout: '' } };
  });
  on('command.register', () => ({ value: undefined }));
  on('classic.PreModelSwitch', () => ({}));
  on('command.run', async ($, e) => {
    if (e.args) {
      commands.push(e.args);
      selected = e.args;
      Object.assign(env, FLAGS);
      transcript.push(`Set model to ${e.args}`);
      await native.confirmModel?.(e.args);
    }
    return { ref: 1, text: '' };
  });
  on('ui.log', { to: 'transcript' }, ($, e) => { transcript.push(e.text); return { value: undefined }; });
  on('ui.toast', ($, e) => { toasts.push(e.text); return {value:undefined}; });
  on('turn.complete', () => ({ text: '' }));
  on('ui.open', ($, e) => {
    const isPlaced = native.placePane?.(e.id) ?? true;
    if (isPlaced) panes.add(e.id);
    opened.push(e.id);
    return { value: { isPlaced } };
  });
  on('ui.close', ($, e) => { native.beforeClose?.(e.id); panes.delete(e.id); return { value: undefined }; });
  on('agent.list', () => ({ value: [] }));
  on('session.start', () => ({ cwd: '/work' }));
  on('turn.step', async function* ($, e) {
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'end_turn', usage: null };
  });
  on('ui.render', { component: 'AbovePrompt' }, ($, e) => $.ui.resolve(e).Text({ children: ['host content'] }));
  on('ui.render', { component: 'PromptHint' }, ($, e) => {
    tails.push(e.props.tail);
    return $.ui.resolve(e).Text({ children: ['hint'] });
  });
  const clock = clockOverride ?? mock.clock(on);
  return {
    env, files, validator, recorded, clock, transcript, commands, panes, opened, native, toasts, feedbackCommands,
    selected: () => selected,
    setSelected: (model: string) => { selected = model; },
    routed: () => (JSON.parse(files['/session/env.json'] ?? '{}').ENABLE_SMART_ROUTING_SUBAGENT_ONLY ?? env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY) === '1',
    // A native model switch reaches the mod at the next main-agent step.
    async select(model: string) {
      const decision = await $.classic.PreModelSwitch({
        from_model: selected, to_model: model, requested_model: model,
        source:'picker', context_tokens:0, prompt_cache_warm:false, cache_ttl:'5m',
        estimated_cache_write_usd:0, pricing:'catalog',
      });
      if (decision.permissionDecision === 'deny') return;
      selected = model;
      const stream = $.turn.step({ turnId: 'turn', index: 0, messageCount: 1, model });
      for (let item = await stream.next(); !item.done; item = await stream.next()) {}
      await flush();
    },
    async complete(agentId?: string) {
      await $.turn.complete({ answer: 'done', isAborted: false, ...(agentId ? {agentId} : {}) });
      await clock.advance(0);
      await flush();
    },
    async publish(result: object) {
      files[RESULT_PATH] = JSON.stringify(result);
      await clock.advance(100);
      await flush();
    },
    async hint() {
      tails.length = 0;
      await $.ui.mount({ ...ABOVE_PROMPT, component: 'PromptHint', props: { tail: '' } });
      return tails.at(-1);
    },
  };
}

async function feedbackSession($: any, on: On, clock?: Parameters<typeof autoSession>[3]) {
  const session = autoSession($, on, AUTO_ALIAS, clock);
  session.env.ISAAC_SMART_ROUTER_FEEDBACK = '1';
  await $.session.start(START);
  try {
    await $.session.append({
      door:'prompt', origin:{kind:'person'}, uuid:'prior-task',
      message:{type:'user', content:[{type:'text', text:'A task before changing the model'}]},
    });
  } catch (error) {
    if (!String(error).includes(NO_TRANSCRIPT_SINK)) throw error;
  }
  await session.complete();
  return session;
}

async function drawn(ui: any): Promise<string> {
  return JSON.stringify(await ui.drawn());
}

async function expectState(ui: any, session: ReturnType<typeof autoSession>, warning: string | undefined, routed: boolean) {
  const shown = await drawn(ui);
  expect(shown).toContain(BAND);
  for (const text of [UNSUPPORTED_MODEL_LIST_WARNING, VALIDATION_FAILED_WARNING]) {
    if (text === warning) expect(shown).toContain(`${warning} ${LOGS_DETAILS_HINT}`);
    else expect(shown).not.toContain(text);
  }
  expect(session.routed()).toBe(routed);
  return shown;
}

const TIMED_OUT_ROW = expect.objectContaining({
  routing_disabled: true, validation_failed: true, validation_failure_reason: VALIDATION_TIMED_OUT_REASON,
});

test('a failed explicit Auto retry bypasses feedback enforcement only for automatic shutdown', {
  options:{...OPTIONS, isaacExecutable:'/isaac/bin/isaac', isaacFeedbackDirectory:'/isaac/feedback'},
}, async ($, on) => {
  const session = await feedbackSession($, on);
  await session.publish(FAILED);
  expect(session.routed()).toBe(false);
  await session.complete();
  expect(session.selected()).toBe(MAIN);

  session.validator.stdout = JSON.stringify(FAILED);
  let finishValidation: () => void = () => {};
  session.validator.gate = new Promise<void>(resolve => { finishValidation = resolve; });
  await session.select(AUTO_ALIAS);
  expect(session.validator.runs).toBe(1);
  expect(session.routed()).toBe(true);
  finishValidation();
  await flush();
  expect(session.routed()).toBe(false);
  await session.complete();
  expect(session.selected()).toBe(MAIN);
  expect(session.opened).not.toContain('auto-main');
  expect(session.opened).not.toContain('smart-router-feedback');
  expect(session.feedbackCommands).toEqual([]);
  expect(session.env.ISAAC_SMART_ROUTER_FEEDBACK).toBe('1');
});

for (const { name, result, warning, recorded } of [
  { name: 'a supported list keeps routing on', result: SUPPORTED, warning: undefined, recorded: [] },
  { name: 'an unsupported list turns routing off and warns', result: UNSUPPORTED, warning: UNSUPPORTED_MODEL_LIST_WARNING, recorded: [RESULT_PATH] },
  { name: 'a failed check turns routing off and warns', result: FAILED, warning: VALIDATION_FAILED_WARNING, recorded: [RESULT_PATH] },
  { name: 'no result after 11 seconds fails closed', result: undefined, warning: VALIDATION_FAILED_WARNING, recorded: [TIMED_OUT_ROW] },
]) {
  test(`starting on Auto, ${name}`, { options: OPTIONS }, async ($, on) => {
    const session = autoSession($, on, AUTO_ALIAS);
    const ui = await $.ui.mount(ABOVE_PROMPT);
    await $.session.start(START);
    if (result === UNSUPPORTED) {
      try {
        await $.session.append({
          door:'prompt', origin:{kind:'person'}, uuid:'prompt',
          message:{type:'user', content:[{type:'text', text:'Start the turn'}]},
        });
      } catch (error) {
        if (!String(error).includes(NO_TRANSCRIPT_SINK)) throw error;
      }
    } else await session.select(AUTO_ALIAS);
    // Routing is on and the band stays held until the check settles.
    expect(session.routed()).toBe(true);
    expect(await drawn(ui)).not.toContain(BAND);

    if (result) await session.publish(result);
    else {
      await session.clock.advance(11000);
      await flush();
    }
    await expectState(ui, session, warning, !warning);
    expect(await session.hint()).toBe(`Auto (Sonnet 5) · smart router ${warning ? UNSUPPORTED_ROUTER_STATE : 'ON'}`);
    expect(session.recorded).toEqual(recorded);

    // Each main-agent step resyncs Auto; it must not turn a disabled list back on.
    await session.select(AUTO_ALIAS);
    expect(session.routed()).toBe(!warning);
    expect(session.validator.runs).toBe(0);
    expect(session.commands).toEqual([]);
    expect(session.transcript).toEqual([]);
    await session.complete('child');
    expect(session.commands).toEqual([]);
    if (warning === UNSUPPORTED_MODEL_LIST_WARNING) {
      await $.command.run({command:'model', args:''});
    }
    await session.complete();
    if (warning) {
      expect(session.selected()).toBe(MAIN);
      expect(session.commands).toEqual([MAIN]);
      expect(session.transcript).toEqual([
        warning === UNSUPPORTED_MODEL_LIST_WARNING
          ? "Smart Routing is unavailable for this session's models. Switching to Sonnet 5."
          : "Smart Router couldn't be reached. Switching to Sonnet 5.",
        `Set model to ${MAIN}`,
      ]);
      expect(session.routed()).toBe(false);
      expect(await drawn(ui)).toContain(' OFF ');
      expect(await drawn(ui)).not.toContain(' ON ');
      await session.complete();
      expect(session.commands).toEqual([MAIN]);
    } else expect(session.selected()).toBe(AUTO_ALIAS);
    await ui.unmount();
  });
}

// Off Auto, the band never warns; it offers Auto again unless the list is unsupported.
for (const { name, initial, result, reenable } of [
  { name: 'starting on a manual model keeps a failed check quiet', initial: MANUAL, result: FAILED, reenable: true },
  { name: 'starting on a manual model keeps an unsupported check quiet', initial: MANUAL, result: UNSUPPORTED, reenable: false },
  { name: 'switching off Auto after an unsupported list shows a plain OFF', initial: AUTO_ALIAS, result: UNSUPPORTED, reenable: false },
]) {
  test(name, { options: OPTIONS }, async ($, on) => {
    const session = autoSession($, on, initial);
    const ui = await $.ui.mount(ABOVE_PROMPT);
    await $.session.start(START);
    await session.publish(result);
    if (initial !== MANUAL) await session.select(MANUAL);
    const shown = await expectState(ui, session, undefined, false);
    if (reenable) expect(shown).toContain(REENABLE);
    else expect(shown).not.toContain(REENABLE);
    expect(await session.hint()).toBe(OFF_HINT);
    expect(session.recorded).toEqual([RESULT_PATH]);
    expect(session.validator.runs).toBe(0);
    await session.complete();
    expect(session.selected()).toBe(MANUAL);
    if (initial === MANUAL) {
      expect(session.commands).toEqual([]);
      expect(session.transcript).toEqual([]);
    }
    await ui.unmount();
  });
}

// A later Auto pick reuses the startup verdict, or follows it when it is still pending.
for (const { name, result, pending, warning } of [
  { name: 'a supported verdict routes at once', result: SUPPORTED, pending: false, warning: undefined },
  { name: 'an unsupported verdict warns at once', result: UNSUPPORTED, pending: false, warning: UNSUPPORTED_MODEL_LIST_WARNING },
  { name: 'a pending check routes until it fails', result: FAILED, pending: true, warning: VALIDATION_FAILED_WARNING },
]) {
  test(`choosing Auto later, ${name}`, { options: OPTIONS }, async ($, on) => {
    const session = autoSession($, on, MANUAL);
    const ui = await $.ui.mount(ABOVE_PROMPT);
    await $.session.start(START);
    if (!pending) await session.publish(result);
    await session.select(AUTO_ALIAS);
    if (pending) {
      expect(session.routed()).toBe(true);
      await session.publish(result);
    }
    await expectState(ui, session, warning, !warning);
    if (result === UNSUPPORTED) {
      expect(session.selected()).toBe(MANUAL);
      expect(session.commands).toEqual([]);
    }
    expect(session.validator.runs).toBe(0);
    await ui.unmount();
  });
}

for (const { name, validateCommand } of [
  { name: 'routes while the rerun is pending, then warns when it fails', validateCommand: VALIDATE },
  { name: 'stays off without a validate command', validateCommand: undefined },
]) {
  test(`choosing Auto after a failed check ${name}`, { options: { ...OPTIONS, validateCommand } }, async ($, on) => {
    const session = autoSession($, on, MANUAL);
    const ui = await $.ui.mount(ABOVE_PROMPT);
    await $.session.start(START);
    await session.publish(FAILED);
    let release = () => {};
    session.validator.gate = new Promise((resolve) => { release = resolve; });
    session.validator.stdout = JSON.stringify(FAILED);

    await session.select(AUTO_ALIAS);
    if (validateCommand) {
      expect(session.validator.runs).toBe(1);
      expect(session.routed()).toBe(true);
      expect(await drawn(ui)).not.toContain(BAND);
      release();
      await flush();
    }
    await expectState(ui, session, validateCommand ? VALIDATION_FAILED_WARNING : undefined, false);
    expect(session.recorded).toEqual(validateCommand ? [RESULT_PATH, FAILED] : [RESULT_PATH]);
    expect(session.commands).toEqual([]);
    await session.complete();
    expect(session.commands).toEqual([MAIN]);
    expect(session.transcript).toEqual([
      "Smart Router couldn't be reached. Switching to Sonnet 5.", `Set model to ${MAIN}`,
    ]);
    await ui.unmount();
  });
}

test('a failed OFF save reports an error without retrying or switching models', {options:OPTIONS}, async ($, on) => {
  const session = autoSession($, on, AUTO_ALIAS);
  await $.session.start(START);
  session.native.offError = 'Session controls could not be saved';
  await session.publish(FAILED);
  await session.clock.advance(0);
  await session.complete();
  await session.complete();
  expect(session.native.offAttempts).toBe(1);
  expect(session.selected()).toBe(AUTO_ALIAS);
  expect(session.commands).toEqual([]);
  expect(session.transcript).toEqual([]);
  expect(session.toasts).toHaveLength(1);
  expect(session.toasts[0]).toContain(session.native.offError);
  expect(session.toasts[0]).toContain('Restart ug claude');
});

test('reselecting Auto while it is selected retries a failed check', { options: OPTIONS }, async ($, on) => {
  const session = autoSession($, on, AUTO_ALIAS);
  await $.session.start(START);
  await session.select(AUTO_ALIAS);
  await session.publish(FAILED);
  await confirmModel($, AUTO_ALIAS, true);
  await flush();
  expect(session.validator.runs).toBe(1);
  expect(session.routed()).toBe(true);
  await session.complete();
  expect(session.commands).toEqual([]);
});

test('a rejected Auto preserves a newer manual pick', { options: OPTIONS }, async ($, on) => {
  const session = autoSession($, on, AUTO_ALIAS);
  await $.session.start(START);
  await session.select(AUTO_ALIAS);
  await session.publish(UNSUPPORTED);
  await session.select(MANUAL);
  await session.complete();
  expect(session.selected()).toBe(MANUAL);
  expect(session.commands).toEqual([]);
  expect(session.transcript).toEqual([]);
});

test('a queued idle Auto fallback preserves a newer confirmed manual pick', {options:OPTIONS}, async ($, on) => {
  const clock = queuedClock(on);
  const session = autoSession($, on, AUTO_ALIAS, clock);
  await $.session.start(START);
  await session.publish(UNSUPPORTED);
  expect(session.routed()).toBe(false);
  expect(session.selected()).toBe(AUTO_ALIAS);
  session.setSelected(MANUAL);
  await confirmModel($, MANUAL);
  await clock.drain();
  expect(session.selected()).toBe(MANUAL);
  expect(session.routed()).toBe(false);
  expect(session.commands).toEqual([]);
  expect(session.transcript).toEqual([]);
});

test('idle static Auto falls back to the held main model', {
  options: { ...OPTIONS, autoPicker: JSON.stringify({
    ...AUTO, staticModel:AUTO_ALIAS, mainModel:MANUAL,
    models:[...AUTO.models, {model:MANUAL, label:'Opus 5', autoModel:'ug-auto-222222222222-claude-opus-5'}],
  }) },
}, async ($, on) => {
  const session = autoSession($, on, AUTO_ALIAS);
  await $.session.start(START);
  await session.publish(UNSUPPORTED);
  await session.clock.advance(0);
  await flush();
  expect(session.selected()).toBe(MANUAL);
  expect(session.commands).toEqual([MANUAL]);
  expect(session.transcript).toEqual([
    "Smart Routing is unavailable for this session's models. Switching to Opus 5.", `Set model to ${MANUAL}`,
  ]);
});

for (const {name, result} of [
  {name:'unsupported', result:UNSUPPORTED},
  {name:'failed', result:FAILED},
]) {
  test(`a ${name} verdict closes the Auto chooser before fallback and keeps it closed`, {options:OPTIONS}, async ($, on) => {
    const session = autoSession($, on, AUTO_ALIAS);
    await $.session.start(START);
    await session.select(AUTO_ALIAS);
    await $.command.run({command:'auto', args:''});
    expect(session.panes.has('auto-models')).toBe(true);
    await session.publish(result);
    expect(session.panes.has('auto-models')).toBe(false);
    await session.clock.advance(0);
    await flush();
    expect(session.panes.has('auto-models')).toBe(false);
    await session.complete();
    expect(session.selected()).toBe(MAIN);
    expect(session.panes.has('auto-models')).toBe(false);
  });
}

for (const pendingCommand of [false, true]) {
  test(`a failed startup verdict after a pending ${pendingCommand ? 'public' : 'native'} Auto selection does not implicitly retry`, {options:OPTIONS}, async ($, on) => {
    const session = autoSession($, on, MANUAL);
    await $.session.start(START);
    session.validator.stdout = JSON.stringify(FAILED_BAD_REQUEST);
    if (pendingCommand) await $.command.run({command:'model', args:'auto'});
    else session.setSelected(AUTO_ALIAS);
    await session.publish(FAILED_BAD_REQUEST);
    expect(session.validator.runs).toBe(0);
    expect(session.routed()).toBe(false);
    await confirmModel($, AUTO_ALIAS);
    await flush();
    expect(session.validator.runs).toBe(0);
    await session.clock.advance(0);
    await flush();
    expect(session.selected()).toBe(MAIN);
  });
}

for (const operation of ['open', 'close']) {
  test(`a failed retry-seat ${operation} preserves the native model picker result`, {options:OPTIONS}, async ($, on) => {
    const session = autoSession($, on, MANUAL);
    await $.session.start(START);
    await session.publish(FAILED);
    if (operation === 'close') session.env.ISAAC_SMART_ROUTER_FEEDBACK = '1';
    let rejected = false;
    const rejectOnce = (id: string) => {
      if (id !== (operation === 'open' ? 'auto-models' : 'auto-main') || rejected) return;
      rejected = true;
      throw new Error('Panel reservation unavailable');
    };
    if (operation === 'open') session.native.placePane = id => { rejectOnce(id); return true; };
    else session.native.beforeClose = rejectOnce;
    const result = await $.command.run({command:'model', args:''});
    expect(result.ref).toBe(1);
    expect(session.selected()).toBe(MANUAL);
    const pane = await $.ui.mount({
      plugin:'ug-smart-router', surface:'terminal', component:'Pane', requestId:'auto-models',
      props:{title:'Auto mode: Choose your main model', isFocused:false, bodyColumns:56, placement:'dock', scroll:{offset:0, bodyRows:6}, view:{}},
    });
    expect(await drawn(pane)).not.toContain('Subagents will be smart routed.');
    expect(await drawn(pane)).not.toContain('Why are you turning Smart Router off?');
    await pane.unmount();
    expect(session.panes.has('auto-main')).toBe(false);
    expect(session.toasts).toHaveLength(1);
    expect(session.toasts[0]).toContain('model');
  });
}

test('a newer direct Auto chooser supersedes queued manual-selection feedback', {
  options:{...OPTIONS, isaacExecutable:'/isaac/bin/isaac', isaacFeedbackDirectory:'/isaac/feedback'},
}, async ($, on) => {
  const session = await feedbackSession($, on);
  session.native.confirmModel = model => confirmModel($, model, false, {kind:'plugin', name:'ug-smart-router'});
  session.setSelected(MANUAL);
  await confirmModel($, MANUAL);
  await $.command.run({command:'auto', args:''});
  await session.clock.advance(0);
  await flush();
  await session.clock.advance(0);
  await flush();
  expect(session.panes.has('auto-models')).toBe(true);
  expect(session.panes.has('auto-main')).toBe(false);
  expect(session.selected()).toBe(MANUAL);
});

test('manual replacement of a placed Auto report releases failed-validation fallback', async () => {
  const session = autoFeedbackSession({startupValidation:true});
  await session.start();
  await session.prompt('prior-task');
  await session.complete();
  await session.leaveAuto();
  expect(session.panes.has('auto-main')).toBe(true);
  await session.manualFeedback();
  expect(session.panes.has('auto-main')).toBe(false);
  expect(session.panes.has('smart-router-feedback')).toBe(true);
  await session.publish(FAILED);
  expect(session.routed()).toBe(false);
  expect(session.selected()).toBe(MAIN);
  expect(session.panes.has('smart-router-feedback')).toBe(true);
  expect(session.targets).toEqual([]);
  const offAttempts = session.offAttempts();
  await session.submit('smart-router-feedback');
  expect(session.targets).toEqual(['prior-task']);
  expect(session.offAttempts()).toBe(offAttempts);
  expect(session.selected()).toBe(MAIN);
});

function autoFeedbackSession(settings: {
  placePane?: (id: string) => boolean | Promise<boolean>; offError?: string; upload?: Promise<void>;
  historyTarget?: () => Promise<string | null>;
  inspectError?: string;
  sessionId?: () => Promise<string>;
  startupValidation?: boolean;
  afterClose?: (id: string) => Promise<void>;
} = {}) {
  const handlers = registeredHandlers();
  register(handlers.on, {...OPTIONS, startupValidation:settings.startupValidation ? '1' : '0', isaacExecutable:'/isaac/bin/isaac', isaacFeedbackDirectory:'/isaac/feedback'});
  const env: Record<string, string | undefined> = {
    ...FLAGS, ISAAC_SMART_ROUTER_FEEDBACK:'1', UCODE_SMART_ROUTER_PYTHON:'/ug/python', UCODE_SESSION_ENV_FILE:'/session/env.json',
  };
  let selected = AUTO_ALIAS;
  let offAttempts = 0;
  let uploadStarted = false;
  let controls = '{}';
  let validation: object | undefined;
  const targets: string[] = [];
  const logs: string[] = [];
  const toasts: string[] = [];
  const panes = new Set<string>();
  const scheduled: (() => Promise<void>)[] = [];
  const intervals = new Set<() => Promise<void>>();
  const emit = (event: string, input: any, bottom?: (input: any) => Promise<any>) =>
    handlers.emit(engine, event, input, bottom);
  const modelNotice = (model: string, origin: PromptOrigin, kept = false) => emit('session.append', {
    door:'command', origin, uuid:'model-confirmation',
    message:{type:'system', content:[{type:'text', text:`<local-command-stdout>${kept ? 'Kept model as' : 'Set model to'} \`${model}\`</local-command-stdout>`}]},
  });
  const engine: any = {
    plugin:{root:'/plugin'},
    env:{get:async (key: string) => env[key], set:async (key: string, value: string) => { env[key] = value; }},
    session:{id:async () => await settings.sessionId?.() ?? 'auto-form-feedback', model:async () => selected},
    settings:{read:async () => ({modelOverrides:{[AUTO_ALIAS]:MAIN}})},
    store:{get:async () => undefined, keys:async () => []},
    fs:{exists:async () => false, read:async (path: string) => path === RESULT_PATH ? JSON.stringify(validation) : controls},
    command:{register:async () => {}, run:async ({args}: {args: string}) => {
      selected = args;
      await modelNotice(args, {kind:'plugin', name:'ug-smart-router'});
      return {ref:1, text:''};
    }},
    clock:{
      after:(_ms: number, callback: () => Promise<void>) => {
        let cancelled = false;
        scheduled.push(async () => { if (!cancelled) await callback(); });
        return {cancel:() => { cancelled = true; }};
      },
      every:(_ms: number, callback: () => Promise<void>) => {
        intervals.add(callback);
        return {cancel:() => { intervals.delete(callback); }};
      },
    },
    process:{run:async (argv: string[]) => {
      if (settings.inspectError && argv.includes('--inspect-target')) {
        return {exitCode:1, stdout:'', stderr:settings.inspectError};
      }
      if (argv.includes('--disable-smart-routing')) {
        offAttempts++;
        if (settings.offError) return {exitCode:1, stdout:'', stderr:settings.offError};
        controls = JSON.stringify({ENABLE_SMART_ROUTING_V2:'0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY:'0'});
      }
      if (argv.includes('--with-evidence')) {
        targets.push(argv[argv.indexOf('--turn-id') + 1]);
        uploadStarted = true;
        await settings.upload;
      }
      return {exitCode:0, stdout:argv.includes('--inspect-target')
        ? JSON.stringify({message_id:await settings.historyTarget?.() ?? null}) : '', stderr:''};
    }},
    ui:{
      invalidate:() => {}, log:(text: string) => { logs.push(text); }, toast:(text: string) => { toasts.push(text); },
      open:async ({id}: {id: string}) => {
        const isPlaced = await settings.placePane?.(id) ?? true;
        if (isPlaced) panes.add(id);
        return {isPlaced};
      },
      // Match the native host's plugin-origin close dispatch.
      close:async ({id}: {id: string}) => emit('ui.close', {id, origin:{kind:'plugin'}}, async () => {
        panes.delete(id);
        await settings.afterClose?.(id);
        return {};
      }),
      resolve:formComponents,
    },
  };
  const drain = async () => {
    for (let index = 0; scheduled.length; index++) {
      expect(index).toBeLessThan(10);
      await scheduled.shift()!();
    }
  };
  const runModelCommand = (command: 'auto' | 'model', args = '') =>
    emit('command.run', {command, args, origin:{kind:'person'}}, async input => {
      if (args) {
        selected = input.args;
        await modelNotice(selected, {kind:'engine'});
      }
      return {ref:1, text:''};
    });
  const cancelFeedback = async (id: string) => {
    const form = await emit('ui.render', {component:'Pane', requestId:id, surface:'terminal'});
    await formElement(form, 'cancel').onPress();
  };
  const closePaneAsPerson = (id: string) => emit('ui.close', {id, origin:{kind:'person'}}, async () => {
    panes.delete(id);
    return {};
  });
  return {
    env, panes, targets, logs, toasts, cancelFeedback,
    openModelPicker:() => runModelCommand('model'),
    selected:() => selected, offAttempts:() => offAttempts, uploadStarted:() => uploadStarted,
    routed:() => (JSON.parse(controls).ENABLE_SMART_ROUTING_SUBAGENT_ONLY ?? env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY) === '1',
    async publish(result: object) {
      validation = result;
      for (const tick of [...intervals]) await tick();
      await drain();
    },
    async closePane(id: string) {
      await closePaneAsPerson(id);
      await drain();
    },
    start:() => emit('session.start', START),
    async complete() {
      await emit('turn.complete', {answer:'done', isAborted:false});
      await drain();
    },
    end:() => emit('session.end', {reason:'clear'}),
    prompt:(uuid: string) => emit('session.append', {door:'prompt', origin:{kind:'person'}, uuid, message:{type:'user', content:[]}}),
    manualFeedback:(args = '--category smart-routing') => emit('command.run', {command:'isaac-feedback', args}),
    async closeManualFeedback(method: 'cancel' | 'escape') {
      if (method === 'cancel') {
        await cancelFeedback('smart-router-feedback');
      } else {
        await closePaneAsPerson('smart-router-feedback');
      }
    },
    async chooseRouting() {
      const form = await emit('ui.render', {component:'Pane', requestId:'smart-router-feedback', surface:'terminal'});
      await formElement(form, 'routing').onPress();
    },
    async leaveAuto(model = MANUAL) {
      selected = model;
      await modelNotice(model, {kind:'engine'});
      await drain();
    },
    async reselectAuto(command: 'auto' | 'model', args = '') {
      await runModelCommand(command, args);
      if (command === 'model' && !args) await modelNotice(AUTO_ALIAS, {kind:'engine'}, true);
      await drain();
    },
    async submit(id: string) {
      const form = await emit('ui.render', {component:'Pane', requestId:id, surface:'terminal'});
      await formElement(form, 'reason').onSubmit('The routed model missed the requested change.');
    },
  };
}

test('a failed Auto-form control write preserves routing and lets feedback finish', async () => {
  const upload = deferred();
  const session = autoFeedbackSession({offError:'Session controls could not be saved', upload:upload.promise});
  await session.start();
  await session.prompt('prior-task');
  await session.leaveAuto();
  expect(session.panes.has('auto-main')).toBe(true);
  try {
    await session.submit('auto-main');
    expect(session.offAttempts()).toBe(1);
    expect(session.uploadStarted()).toBe(true);
    expect(session.selected()).toBe(AUTO_ALIAS);
    expect(session.env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
    const shown = session.logs.join('\n');
    expect(shown).toContain('Could not turn Smart Router off');
    expect(shown).toContain('retry selecting a model in /model');
    expect(shown).not.toContain(SMART_ROUTER_OFF_REPLY);
    expect(shown).not.toContain('Feedback submitted successfully');
  } finally {
    upload.resolve();
    await flush();
  }
  expect(session.logs.join('\n')).toContain('Feedback submitted successfully');
});

test('a failed Auto-form inspection preserves routing and names the fixed cause', async () => {
  const session = autoFeedbackSession({inspectError:'No such option: --inspect-target'});
  await session.start();
  await session.leaveAuto();
  const shown = session.toasts.join('\n');
  expect(shown).toContain('could not identify the feedback target');
  expect(shown).toContain(FEEDBACK_OUTDATED_ISAAC_CAUSE);
  expect(shown).toContain('run `isaac update`');
  // The cause is fixed text; Isaac's stderr is matched, never echoed.
  expect(shown).not.toContain('No such option');
  expect(session.panes.has('auto-main')).toBe(false);
  expect(session.offAttempts()).toBe(0);
  expect(session.uploadStarted()).toBe(false);
  expect(session.env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
});

test('Cancel during feedback preparation abandons the Auto-off request and its upload', async () => {
  const started = deferred();
  const preparation = deferred();
  let preparing = false;
  const session = autoFeedbackSession({sessionId:async () => {
    if (preparing) { started.resolve(); await preparation.promise; }
    return 'auto-form-feedback';
  }});
  await session.start();
  await session.prompt('task-a');
  await session.leaveAuto();
  preparing = true;
  const sending = session.submit('auto-main');
  try {
    await waitForStart(started.promise, 'feedback environment');
    await session.cancelFeedback('auto-main');
    expect(session.panes.has('auto-main')).toBe(false);
  } finally {
    preparing = false;
    preparation.resolve();
    await sending;
  }
  expect(session.targets).toEqual([]);
  expect(session.uploadStarted()).toBe(false);
  expect(session.logs.join('\n')).not.toContain('Could not turn Smart Router off');
  expect(session.toasts).toEqual([]);
  expect(session.offAttempts()).toBe(0);
  expect(session.selected()).toBe(AUTO_ALIAS);
  expect(session.env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
});

test('Escape while the Auto form is opening ends the report without a failure toast', async () => {
  const started = deferred();
  const placement = deferred();
  const session = autoFeedbackSession({placePane:async id => {
    if (id === 'auto-main') { started.resolve(); await placement.promise; }
    return true;
  }});
  await session.start();
  await session.prompt('task-a');
  const opening = session.leaveAuto();
  try {
    await waitForStart(started.promise, 'Auto feedback pane open');
    await session.closePane('auto-main');
  } finally {
    placement.resolve();
    await opening;
  }
  expect(session.toasts).toEqual([]);
  expect(session.logs.join('\n')).not.toContain('Could not');
  expect(session.panes.has('auto-main')).toBe(false);
  expect(session.targets).toEqual([]);
  expect(session.offAttempts()).toBe(0);
});

test('leaving Auto starts a new report after a failed manual feedback form', async () => {
  const session = autoFeedbackSession({placePane:id => id !== 'smart-router-feedback'});
  await session.start();
  await session.prompt('task-a');
  const failed = await session.manualFeedback();
  expect(failed.text).toContain('Could not open');
  await session.prompt('task-b');
  await session.leaveAuto();
  expect(session.panes.has('auto-main')).toBe(true);
  await session.submit('auto-main');
  expect(session.targets).toEqual(['task-b']);
});

test('choosing a different manual model starts a new report after a failed Auto form', async () => {
  let opens = 0;
  const session = autoFeedbackSession({placePane:id => id !== 'auto-main' || ++opens > 1});
  await session.start();
  await session.prompt('task-a');
  await session.leaveAuto();
  expect(session.panes.has('auto-main')).toBe(false);
  await session.prompt('task-b');
  await session.leaveAuto(MAIN);
  expect(session.panes.has('auto-main')).toBe(true);
  await session.submit('auto-main');
  expect(session.targets).toEqual(['task-b']);
  expect(session.selected()).toBe(MAIN);
  expect(session.offAttempts()).toBe(1);
});

for (const failure of ['unplaced', 'thrown'] as const) {
  test(`retrying the ${failure} leave-Auto form retains its task`, async () => {
    let opens = 0;
    const session = autoFeedbackSession({placePane:id => {
      if (id !== 'auto-main' || ++opens > 1) return true;
      if (failure === 'thrown') throw new Error('Pane unavailable');
      return false;
    }});
    await session.start();
    await session.prompt('task-a');
    await session.leaveAuto();
    expect(session.panes.has('auto-main')).toBe(false);
    expect(session.targets).toEqual([]);
    expect(session.toasts.join('\n')).toContain('Retry selecting a model in /model');
    await session.prompt('task-b');
    await session.leaveAuto();
    expect(session.panes.has('auto-main')).toBe(true);
    await session.submit('auto-main');
    expect(session.targets).toEqual(['task-a']);
  });
}

for (const [failure, args] of [['unplaced', ''], ['thrown', '--category smart-routing']] as const) {
  test(`/isaac-feedback ${args || "(category picker)"} retries the ${failure} Auto target without turning routing off`, async () => {
    const session = autoFeedbackSession({placePane:id => {
      if (id !== 'auto-main') return true;
      if (failure === 'thrown') throw new Error('Pane unavailable');
      return false;
    }});
    await session.start();
    await session.prompt('task-a');
    await session.leaveAuto();
    expect(session.panes.has('auto-main')).toBe(false);
    expect(session.targets).toEqual([]);
    await session.prompt('task-b');
    await session.manualFeedback(args);
    if (!args) await session.chooseRouting();
    expect(session.panes.has('smart-router-feedback')).toBe(true);
    await session.submit('smart-router-feedback');
    expect(session.targets).toEqual(['task-a']);
    expect(session.offAttempts()).toBe(0);
    expect(session.selected()).toBe(AUTO_ALIAS);
    expect(session.env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
  });
}


for (const failure of ['unplaced', 'thrown'] as const) {
  test(`a superseded ${failure} Auto open leaves the replacement feedback usable`, async () => {
    const started = deferred();
    const openingPane = deferred();
    let opens = 0;
    const session = autoFeedbackSession({placePane:async id => {
      if (id !== 'auto-main' || ++opens > 1) return true;
      started.resolve();
      await openingPane.promise;
      if (failure === 'thrown') throw new Error('Pane unavailable');
      return false;
    }});
    await session.start();
    await session.prompt('task-a');
    const opening = session.leaveAuto();
    try {
      await waitForStart(started.promise, 'Auto feedback pane open');
      await session.prompt('task-b');
      await session.leaveAuto(MAIN);
      expect(session.panes.has('auto-main')).toBe(true);
    } finally {
      openingPane.resolve();
      await opening;
    }
    expect(session.toasts).toEqual([]);
    await session.submit('auto-main');
    expect(session.targets).toEqual(['task-b']);
    expect(session.offAttempts()).toBe(1);
    expect(session.selected()).toBe(MAIN);
  });
}

test('a session change during Auto feedback preparation says the report ended', async () => {
  const started = deferred();
  const history = deferred<string>();
  const session = autoFeedbackSession({historyTarget:() => { started.resolve(); return history.promise; }});
  await session.start();
  const opening = session.leaveAuto();
  try {
    await waitForStart(started.promise, 'Auto feedback history lookup');
    await session.end();
  } finally {
    history.resolve('original-task');
    await opening;
  }
  expect(session.toasts).toEqual([SESSION_CHANGED_MESSAGE]);
  expect(session.panes.has('auto-main')).toBe(false);
  expect(session.targets).toEqual([]);
  expect(session.offAttempts()).toBe(0);
});

for (const replacement of ['open', 'cancel', 'escape'] as const) {
  test(`manual replacement (${replacement}) ends superseded Auto preparation without a failure toast`, async () => {
    const started = deferred();
    const history = deferred<string>();
    let inspections = 0;
    const session = autoFeedbackSession({historyTarget:() => {
      if (++inspections > 1) return Promise.resolve('replacement-task');
      started.resolve();
      return history.promise;
    }});
    await session.start();
    const opening = session.leaveAuto();
    try {
      await waitForStart(started.promise, 'Auto feedback history lookup');
      await session.manualFeedback();
      expect(session.panes.has('smart-router-feedback')).toBe(true);
      if (replacement !== 'open') await session.closeManualFeedback(replacement);
    } finally {
      history.resolve('original-task');
      await opening;
    }
    expect(session.toasts).toEqual([]);
    expect(session.panes.has('auto-main')).toBe(false);
    expect(session.panes.has('smart-router-feedback')).toBe(replacement === 'open');
    expect(session.targets).toEqual([]);
    expect(session.offAttempts()).toBe(0);
    expect(session.env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
    if (replacement !== 'open') await session.manualFeedback();
    await session.submit('smart-router-feedback');
    expect(session.targets).toEqual(['replacement-task']);
    expect(session.offAttempts()).toBe(0);
  });
}

for (const origin of ['manual', 'Auto'] as const) {
  for (const [command, args] of [['auto', ''], ['model', ''], ['model', 'auto']] as const) {
    test(`/${command}${args ? ' ' + args : ''} retains a placed manual report with a ${origin} target`, async () => {
      const session = autoFeedbackSession({placePane:id => id !== 'auto-main'});
      await session.start();
      await session.prompt('task-a');
      if (origin === 'Auto') await session.leaveAuto();
      await session.manualFeedback('');
      await session.chooseRouting();
      expect(session.panes.has('smart-router-feedback')).toBe(true);
      await session.prompt('task-b');
      await session.reselectAuto(command, args);
      expect(session.panes.has('smart-router-feedback')).toBe(true);
      await session.submit('smart-router-feedback');
      expect(session.targets).toEqual(['task-a']);
      expect(session.offAttempts()).toBe(0);
      expect(session.selected()).toBe(AUTO_ALIAS);
      expect(session.env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
    });
  }
}

for (const command of ['auto', 'model'] as const) {
  test(`reselecting Auto through /${command} releases an open feedback target`, async () => {
    const session = autoFeedbackSession();
    await session.start();
    await session.prompt('task-a');
    await session.leaveAuto();
    expect(session.panes.has('auto-main')).toBe(true);
    await session.reselectAuto(command);
    expect(session.panes.has('auto-main')).toBe(false);
    expect(session.targets).toEqual([]);
    await session.prompt('task-b');
    await session.manualFeedback();
    await session.submit('smart-router-feedback');
    expect(session.targets).toEqual(['task-b']);
  });
}

for (const command of ['auto', 'model'] as const) {
  test(`reselecting Auto through /${command} abandons a pending history lookup`, async () => {
    const started = deferred();
    const history = deferred<string>();
    const session = autoFeedbackSession({
      placePane:id => id !== 'auto-main',
      historyTarget:() => { started.resolve(); return history.promise; },
    });
    await session.start();
    const opening = session.leaveAuto();
    try {
      await waitForStart(started.promise, 'Auto feedback history lookup');
      await session.reselectAuto(command);
    } finally {
      history.resolve('history-task-a');
      await opening;
    }
    expect(session.panes.has('auto-main')).toBe(false);
    expect(session.toasts).toEqual([]);
    await session.prompt('task-b');
    await session.manualFeedback();
    await session.submit('smart-router-feedback');
    expect(session.targets).toEqual(['task-b']);
    expect(session.offAttempts()).toBe(0);
    expect(session.env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
  });
}

for (const [command, args] of [['auto', ''], ['model', ''], ['model', 'auto']] as const) {
  test(`reselecting Auto through /${command}${args ? ' ' + args : ''} releases an unplaced empty-session target`, async () => {
    let canPlace = false;
    const session = autoFeedbackSession({placePane:id => id !== 'auto-main' || canPlace});
    await session.start();
    await session.leaveAuto();
    expect(session.panes.has('auto-main')).toBe(false);
    await session.reselectAuto(command, args);
    await session.prompt('task-a');
    await session.leaveAuto();
    expect(session.panes.has('auto-main')).toBe(false);
    await session.prompt('task-b');
    canPlace = true;
    await session.openModelPicker();
    await session.leaveAuto();
    expect(session.panes.has('auto-main')).toBe(true);
    await session.submit('auto-main');
    expect(session.targets).toEqual(['task-a']);
  });
}

test('Auto reselection preserves direct-text feedback during target lookup', async () => {
  const started = deferred();
  const inspection = deferred<string>();
  const session = autoFeedbackSession({historyTarget:() => {
    started.resolve();
    return inspection.promise;
  }});
  await session.start();
  const sending = session.manualFeedback('--category smart-routing The earlier task failed.');
  let result: any;
  try {
    await waitForStart(started.promise, 'direct feedback target lookup');
    await session.reselectAuto('model');
    const duplicate = await session.manualFeedback('--category other Another report.');
    expect(duplicate.text).toContain('Feedback is being prepared');
    expect(session.targets).toEqual([]);
  } finally {
    inspection.resolve('history-task-a');
    result = await sending;
  }
  expect(result.text ?? '').toBe('');
  expect(session.targets).toEqual(['history-task-a']);
  expect(session.offAttempts()).toBe(0);
  expect(session.selected()).toBe(AUTO_ALIAS);
  expect(session.env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
  await session.prompt('task-b');
  await session.manualFeedback();
  await session.submit('smart-router-feedback');
  expect(session.targets).toEqual(['history-task-a', 'task-b']);
});

for (const boundary of ['environment', 'environment-error'] as const) {
  test(`Auto abandonment releases a ${boundary} submission without releasing its replacement`, async () => {
    const started = deferred();
    const preparation = deferred();
    const replacementStarted = deferred();
    const replacementPreparation = deferred();
    let environment: 'ready' | 'old' | 'replacement' = 'ready';
    const session = autoFeedbackSession({
      sessionId:async () => {
        if (environment === 'old') {
          started.resolve();
          await preparation.promise;
          if (boundary === 'environment-error') throw new Error('Session environment is unavailable');
        } else if (environment === 'replacement') {
          replacementStarted.resolve();
          await replacementPreparation.promise;
        }
        return 'auto-form-feedback';
      },
    });
    await session.start();
    await session.prompt('task-a');
    await session.leaveAuto();
    environment = 'old';
    const sending = session.submit('auto-main');
    let replacement: Promise<void> | undefined;
    try {
      await waitForStart(started.promise, 'feedback ' + boundary);
      await session.reselectAuto('auto');
      await session.prompt('task-b');
      environment = 'replacement';
      const opened = await session.manualFeedback();
      expect(opened.text ?? '').toBe('');
      expect(session.panes.has('smart-router-feedback')).toBe(true);
      replacement = session.submit('smart-router-feedback');
      await waitForStart(replacementStarted.promise, 'replacement feedback preparation');
      preparation.resolve();
      await sending;
      const duplicate = await session.manualFeedback('--category other Another report.');
      expect(duplicate.text).toContain('Feedback is being prepared');
      expect(session.targets).toEqual([]);
      expect(session.offAttempts()).toBe(0);
      expect(session.toasts).toEqual([]);
    } finally {
      preparation.resolve();
      replacementPreparation.resolve();
      await sending;
      await replacement;
    }
    expect(session.targets).toEqual(['task-b']);
    expect(session.offAttempts()).toBe(0);
    expect(session.env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
    await session.prompt('task-c');
    await session.manualFeedback();
    await session.submit('smart-router-feedback');
    expect(session.targets).toEqual(['task-b', 'task-c']);
  });
}

for (const [replacement, outcome] of [
  ['none', 'closes when placed'],
  ['open', 'preserves its replacement'],
  ['submitted', 'stays silent after replacement submission and Auto reselection'],
] as const) {
  test(`a pending manual form abandoned through Auto ${outcome}`, async () => {
    const started = deferred();
    const placement = deferred();
    let opens = 0;
    const session = autoFeedbackSession({placePane:async id => {
      if (id === 'smart-router-feedback' && ++opens === 1) {
        started.resolve();
        await placement.promise;
      }
      return true;
    }});
    await session.start();
    await session.prompt('task-a');
    const opening = session.manualFeedback();
    let result: any;
    try {
      await waitForStart(started.promise, 'manual feedback placement');
      await session.reselectAuto('auto');
      await session.prompt('task-b');
      if (replacement !== 'none') await session.manualFeedback();
      if (replacement === 'submitted') {
        await session.submit('smart-router-feedback');
        await session.reselectAuto('auto');
      }
    } finally {
      placement.resolve();
      result = await opening;
    }
    if (replacement !== 'none') expect(result.text ?? '').toBe('');
    else expect(result.text ?? '').toContain('/isaac-feedback');
    expect(session.panes.has('smart-router-feedback')).toBe(replacement === 'open');
    expect(session.targets).toEqual(replacement === 'submitted' ? ['task-b'] : []);
    if (replacement === 'submitted') expect(session.toasts.join('\n')).toContain('Feedback submitted successfully');
    else expect(session.toasts).toEqual([]);
    expect(session.selected()).toBe(AUTO_ALIAS);
    if (replacement === 'open') {
      await session.submit('smart-router-feedback');
      expect(session.targets).toEqual(['task-b']);
    }
    await session.end();
    expect(session.panes.has('smart-router-feedback')).toBe(false);
    expect(session.offAttempts()).toBe(0);
  });
}

test('restarting a session without turn completion does not defer an idle Auto fallback', {options:OPTIONS}, async ($, on) => {
  on('session.end', () => ({sessionId:'auto-validation'}));
  const session = autoSession($, on, AUTO_ALIAS);
  await $.session.start(START);
  await session.select(AUTO_ALIAS);
  await $.session.end({reason:'clear'});
  await $.session.start(START);
  await session.publish(UNSUPPORTED);
  await session.clock.advance(0);
  await flush();
  expect(session.selected()).toBe(MAIN);
  expect(session.routed()).toBe(false);
});

for (const {name, result, warning, origin, selection} of [
  {name:'unsupported', result:UNSUPPORTED, warning:UNSUPPORTED_MODEL_LIST_WARNING, origin:{kind:'engine'}, selection:'change'},
  {name:'failed', result:FAILED, warning:VALIDATION_FAILED_WARNING, origin:{kind:'engine'}, selection:'same-model Set'},
  {name:'unsupported', result:UNSUPPORTED, warning:UNSUPPORTED_MODEL_LIST_WARNING, origin:{kind:'plugin', name:'ug-smart-router'}, selection:'same-model Set'},
  {name:'failed', result:FAILED, warning:VALIDATION_FAILED_WARNING, origin:{kind:'plugin', name:'ug-smart-router'}, selection:'same-model Kept'},
] satisfies {name:string; result:typeof UNSUPPORTED | typeof FAILED; warning:string; origin:PromptOrigin; selection:string}[]) {
  test(selection === 'same-model Set'
    ? `${name} warning survives ${origin.kind} fallback confirmation`
    : `${name} warning survives ${origin.kind} fallback confirmation and clears on manual ${selection}`, {options:OPTIONS}, async ($, on) => {
    const session = autoSession($, on, AUTO_ALIAS);
    const ui = await $.ui.mount(ABOVE_PROMPT);
    await $.session.start(START);
    session.native.confirmModel = model => confirmModel($, model, false, origin);
    await session.publish(result);
    await session.clock.advance(0);
    await flush();
    expect(session.selected()).toBe(MAIN);
    await expectState(ui, session, warning, false);
    if (selection === 'same-model Set') {
      await ui.unmount();
      return;
    }
    const target = selection === 'change' ? MANUAL : MAIN;
    session.setSelected(target);
    await confirmModel($, target, selection === 'same-model Kept');
    await flush();
    await expectState(ui, session, undefined, false);
    expect(await session.hint()).toBe(OFF_HINT);
    await ui.unmount();
  });
}


test('leaving Auto skips Isaac feedback when explicitly requested', {
  options:{...OPTIONS, isaacExecutable:'/isaac/bin/isaac', isaacFeedbackDirectory:'/isaac/feedback'},
}, async ($, on) => {
  const session = await feedbackSession($, on);
  session.env.SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING = '1';
  await $.command.run({command:'model', args:''});
  session.setSelected(MANUAL);
  await confirmModel($, MANUAL);
  await session.complete();
  expect(session.selected()).toBe(MANUAL);
  expect(session.routed()).toBe(false);
  expect(JSON.parse(session.files['/session/env.json'] ?? '{}')).toEqual({
    ENABLE_SMART_ROUTING_V2:'0', ENABLE_SMART_ROUTING_SUBAGENT_ONLY:'0', ENABLE_SMART_ROUTER_ORCHESTRATOR:'0',
  });
  expect(session.opened).not.toContain('auto-main');
  expect(session.opened).not.toContain('smart-router-feedback');
  expect(session.feedbackCommands).toEqual([]);
  expect(session.env.ISAAC_SMART_ROUTER_FEEDBACK).toBe('1');
});


test('Auto retry retains its target after a failed empty feedback retry', async () => {
  let autoOpens = 0;
  const session = autoFeedbackSession({placePane:id => {
    if (id === 'auto-main') {
      autoOpens++;
      return autoOpens > 1;
    }
    if (id === 'smart-router-feedback') throw new Error('Pane unavailable');
    return true;
  }});
  await session.start();
  await session.prompt('task-a');
  await session.leaveAuto();
  expect(session.panes.has('auto-main')).toBe(false);
  await session.prompt('task-b');
  const failed = await session.manualFeedback('');
  expect(failed.text).toContain('Could not open');
  expect(session.targets).toEqual([]);
  await session.prompt('task-c');
  await session.leaveAuto();
  expect(session.panes.has('auto-main')).toBe(true);
  await session.submit('auto-main');
  expect(session.targets).toEqual(['task-a']);
  expect(session.offAttempts()).toBe(1);
});


test('Auto cancellation of opening manual feedback reports how to retry', async () => {
  const started = deferred();
  const history = deferred<string>();
  const session = autoFeedbackSession({historyTarget:() => {
    started.resolve();
    return history.promise;
  }});
  await session.start();
  const opening = session.manualFeedback('');
  let reply;
  try {
    await waitForStart(started.promise, 'manual feedback target lookup');
    await session.reselectAuto('auto');
  } finally {
    history.resolve('original-task');
    reply = await opening;
  }
  expect(reply.text ?? '').toContain('/isaac-feedback');
  expect(session.panes.has('smart-router-feedback')).toBe(false);
  expect(session.targets).toEqual([]);
  await session.prompt('current-task');
  await session.manualFeedback();
  await session.submit('smart-router-feedback');
  expect(session.targets).toEqual(['current-task']);
  expect(session.offAttempts()).toBe(0);
});

for (const method of ['cancel', 'escape'] as const) {
  test(`manual ${method} during preparation prevents upload and permits a new report`, async () => {
    const started = deferred();
    const preparation = deferred();
    let preparing = false;
    const session = autoFeedbackSession({sessionId:async () => {
      if (preparing) { started.resolve(); await preparation.promise; }
      return 'manual-feedback-review';
    }});
    await session.start();
    await session.prompt('original-task');
    await session.manualFeedback();
    preparing = true;
    const sending = session.submit('smart-router-feedback');
    try {
      await waitForStart(started.promise, 'manual feedback environment preparation');
      await session.closeManualFeedback(method);
      expect(session.panes.has('smart-router-feedback')).toBe(false);
    } finally {
      preparing = false;
      preparation.resolve();
      await sending;
    }
    expect(session.targets).toEqual([]);
    await session.prompt('replacement-task');
    await session.manualFeedback();
    await session.submit('smart-router-feedback');
    expect(session.targets).toEqual(['replacement-task']);
    expect(session.offAttempts()).toBe(0);
  });
}


test('an empty manual replacement keeps the placed Auto report target after a later task', async () => {
  const session = autoFeedbackSession();
  await session.start();
  await session.prompt('task-a');
  await session.leaveAuto();
  await session.prompt('task-b');
  await session.manualFeedback('');
  expect(session.panes.has('auto-main')).toBe(false);
  expect(session.panes.has('smart-router-feedback')).toBe(true);
  await session.chooseRouting();
  await session.submit('smart-router-feedback');
  expect(session.targets).toEqual(['task-a']);
  expect(session.offAttempts()).toBe(0);
  expect(session.routed()).toBe(true);
  expect(session.panes.size).toBe(0);
});

test('a delayed Auto pane close cannot overwrite a newer manual report', async () => {
  const started = deferred();
  const closed = deferred();
  let delaying = false;
  const session = autoFeedbackSession({afterClose:async id => {
    if (id === 'auto-main' && delaying) { started.resolve(); await closed.promise; }
  }});
  await session.start();
  await session.prompt('task-a');
  await session.leaveAuto();
  delaying = true;
  const replacing = session.manualFeedback('');
  try {
    await waitForStart(started.promise, 'replaced Auto pane closure');
    await session.prompt('task-b');
    await session.manualFeedback('The replacement reports the later task.');
  } finally {
    delaying = false;
    closed.resolve();
    await replacing;
  }
  expect(session.panes.has('auto-main')).toBe(false);
  expect(session.panes.has('smart-router-feedback')).toBe(true);
  await session.chooseRouting();
  expect(session.targets).toEqual(['task-b']);
  expect(session.offAttempts()).toBe(0);
  expect(session.routed()).toBe(true);
});

for (const successor of ['none', 'manual', 'Auto'] as const) {
  test(`cancelled direct-text feedback with ${successor} successor preserves the current report`, async () => {
    const started = deferred();
    const preparation = deferred();
    let preparing = false;
    const session = autoFeedbackSession({sessionId:async () => {
      if (preparing) { started.resolve(); await preparation.promise; }
      return 'direct-feedback-replacement';
    }});
    await session.start();
    await session.prompt('original-task');
    await session.manualFeedback();
    preparing = true;
    const sending = session.manualFeedback('--category smart-routing The original task failed.');
    let result;
    try {
      await waitForStart(started.promise, 'direct feedback environment preparation');
      const duplicate = await session.manualFeedback('--category other Another report.');
      expect(duplicate.text).toContain('Feedback is being prepared');
      await session.closeManualFeedback('cancel');
      expect(session.panes.has('smart-router-feedback')).toBe(false);
      preparing = false;
      if (successor !== 'none') {
        await session.prompt('replacement-task');
        if (successor === 'Auto') await session.leaveAuto();
        else await session.manualFeedback();
      }
    } finally {
      preparing = false;
      preparation.resolve();
      result = await sending;
    }
    expect(session.targets).toEqual([]);
    if (successor === 'none') {
      expect(result.text).toContain('Nothing was uploaded');
      expect(result.text).toContain('/isaac-feedback');
      await session.prompt('replacement-task');
      await session.manualFeedback();
    } else {
      expect(result.text ?? '').toBe('');
    }
    const paneId = successor === 'Auto' ? 'auto-main' : 'smart-router-feedback';
    expect(session.panes.has(paneId)).toBe(true);
    await session.submit(paneId);
    expect(session.targets).toEqual(['replacement-task']);
    expect(session.offAttempts()).toBe(successor === 'Auto' ? 1 : 0);
    expect(session.panes.size).toBe(0);
  });
}


test('new-text replacement captures its task before the previous Auto pane finishes closing', async () => {
  const started = deferred();
  const closed = deferred();
  let delaying = false;
  const session = autoFeedbackSession({afterClose:async id => {
    if (id === 'auto-main' && delaying) { started.resolve(); await closed.promise; }
  }});
  await session.start();
  await session.prompt('task-a');
  await session.leaveAuto();
  await session.prompt('task-b');
  delaying = true;
  const replacing = session.manualFeedback('The later task failed.');
  try {
    await waitForStart(started.promise, 'previous Auto pane closure');
    await session.prompt('task-c');
  } finally {
    delaying = false;
    closed.resolve();
    await replacing;
  }
  expect(session.panes.has('auto-main')).toBe(false);
  expect(session.panes.has('smart-router-feedback')).toBe(true);
  await session.chooseRouting();
  expect(session.targets).toEqual(['task-b']);
  expect(session.offAttempts()).toBe(0);
  expect(session.routed()).toBe(true);
});
