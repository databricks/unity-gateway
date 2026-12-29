import type { EngineInterface, On } from 'claude-code';
import {
  envBool, OMNI_LAUNCH_MODE, ROUTER_POLICIES_VERSION_KEY, ROUTING_CONTROL_KEYS, SMART_ROUTER_OFF_REPLY,
} from './constants.ts';
import { unsupportedOption } from './isaac-cli-errors.ts';

const FEEDBACK_PANE = 'smart-router-feedback';
export const SESSION_CHANGED_MESSAGE = 'The session changed, so this feedback report ended. Nothing was uploaded.';
const PREPARATION_CANCELLED_MESSAGE = 'Feedback preparation was cancelled. Nothing was uploaded; retry /isaac-feedback.';
const PROMPT_PREVIEW_INPUT_LIMIT = 2000;
const FEEDBACK_ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
// Omni passes this after saving feedback to avoid a duplicate automatic observation.
const FEEDBACK_COLLECTED_FLAG = '--feedback-collected';
type FeedbackCategory = 'smart-routing' | 'other';
type FeedbackFormResult = 'placed' | 'superseded' | 'cancelled' | 'failed';
type FeedbackFormRequest = { paneId?: string };
type FeedbackTarget = { promptId: string | null; manualModel?: string; promptPreview?: string };

type SmartRouterCommand = { action: 'on' | 'off'; feedbackCollected: boolean };

export type RoutingControlResult =
  | { kind: 'transition'; changed: boolean }
  | { kind: 'unconfirmed' }
  | { kind: 'command-success' };

export class RoutingControlError extends Error {
  constructor(readonly userMessage: string, diagnostics: string) {
    super(diagnostics);
  }
}

export type RoutingOffObservation = {
  schema_version: 1;
  feedback_id: string;
  harness: 'claude';
  session_id: string;
  trigger: 'smart_router_off';
  occurred_at: string;
  // Prior task ID when known; Isaac resolves null from the captured transcript.
  run_id: string | null;
  stage: 'prepare' | 'commit';
};

// The model picker retains manual feedback; explicit off captures an automatic observation.
export function offFeedbackRequired(feedback: string | undefined, skip: string | undefined): boolean {
  return envBool(feedback) && skip !== '1';
}

export function parseSmartRouterCommand(args: string): SmartRouterCommand | undefined {
  const [action, flag, ...rest] = args.trim().split(/\s+/);
  if (action !== 'on' && action !== 'off') return undefined;
  if (flag === undefined) return { action, feedbackCollected: false };
  if (action === 'off' && flag === FEEDBACK_COLLECTED_FLAG && !rest.length) return { action, feedbackCollected: true };
  return undefined;
}

function hasCollectedOmniFeedback(command: SmartRouterCommand, launchMode: string | undefined): boolean {
  return command.feedbackCollected && launchMode === OMNI_LAUNCH_MODE;
}

function feedbackSuffix(feedbackId: string): string {
  return feedbackId ? ` Feedback ID: ${feedbackId}` : '';
}

function showSending($: EngineInterface, feedbackId: string): void {
  $.ui.log(`Sending feedback in the background. You can keep working.${feedbackSuffix(feedbackId)}`);
}

function showResult($: EngineInterface, feedbackId: string, sent: boolean): void {
  if (sent) {
    $.ui.log(`Feedback submitted successfully.${feedbackSuffix(feedbackId)}`);
    $.ui.toast('Feedback submitted successfully ✅');
  } else {
    const retry = feedbackId ? `/isaac-feedback retry ${feedbackId}` : '/isaac-feedback';
    $.ui.log(`Feedback delivery is unconfirmed. Retry with ${retry}.`);
  }
}

// The current report's identity and form state. Reset paths clear only the fields they own.
type FeedbackReport = {
  target?: FeedbackTarget;
  placed?: boolean;
  request?: FeedbackFormRequest;
  // Retain report identity after form cleanup so late results can recognize a successor.
  latest?: FeedbackFormRequest;
};

type FeedbackState = {
  submitted: boolean;
  reason: string;
  // Counts sessions, not reports; a changed value ends any report started earlier.
  sessionEpoch: number;
  lastPromptId?: string | null;
  lastPromptPreview?: string;
  report: FeedbackReport;
  category?: FeedbackCategory;
  turnOff?: boolean;
  readRoutingEnabled?: () => Promise<boolean>;
  disableRouting?: (sessionControlArgs: readonly string[]) => Promise<RoutingControlResult>;
  cancelRoutingOff?: () => void;
  routingOffPending?: () => boolean;
  paneId?: 'auto-main';
  openAutoRoutingOff?: (manualModel: string) => Promise<string | undefined>;
  pendingOff?: { command: SmartRouterCommand; result: Promise<{ text: string }> };
};

export function createIsaacFeedbackState(): FeedbackState {
  return { submitted: false, reason: '', sessionEpoch: 0, report: {} };
}

function promptPreview(text: string): string {
  return Array.from(text.slice(0, PROMPT_PREVIEW_INPUT_LIMIT).replace(/[\s\p{C}]+/gu, ' ').trim()).slice(0, 120).join('');
}

// Older session controls and saved feedback may still contain this retired key.
const RETIRED_SAVINGS_CONTROL = 'ENABLE_SMART_ROUTING_SAVINGS';

function validControl(key: string, value: unknown): boolean {
  // Session controls from older ugs may still hold the retired attachment key.
  return (ROUTING_CONTROL_KEYS.includes(key) || key === 'ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT' || key === RETIRED_SAVINGS_CONTROL) && typeof value === 'string'
    && (key === ROUTER_POLICIES_VERSION_KEY || value === '0' || value === '1');
}

function feedbackEnvironmentValues(sessionId: string, values: Record<string, string | undefined>): Record<string, string> {
  return {
    CLAUDE_CODE_SESSION_ID: sessionId,
    // A nested Claude launch can inherit another harness's identity markers.
    CODEX_THREAD_ID: '', CODEX_CI: '', CODEX_HOME: '', CODEX_SANDBOX: '', OPENCODE: '', CURSOR_AGENT: '',
    ENABLE_SMART_ROUTING_V2: (values.ENABLE_SMART_ROUTING_V2) === '1' ? '1' : '0',
    ENABLE_SMART_ROUTING_SUBAGENT_ONLY: (values.ENABLE_SMART_ROUTING_SUBAGENT_ONLY) === '1' ? '1' : '0',
    ENABLE_SMART_ROUTER_ORCHESTRATOR: (values.ENABLE_SMART_ROUTER_ORCHESTRATOR) ?? '',
    ENABLE_SMART_ROUTER_AUTO_MODE: (values.ENABLE_SMART_ROUTER_AUTO_MODE) ?? '',
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: (values.ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI) ?? '',
    ENABLE_SMART_ROUTING_EFFORT: (values.ENABLE_SMART_ROUTING_EFFORT) ?? '',
    ENABLE_SMART_ROUTER_PROMPT_ROUTE: (values.ENABLE_SMART_ROUTER_PROMPT_ROUTE) ?? '',
    ROUTER_POLICIES_VERSION: (values.ROUTER_POLICIES_VERSION) ?? '',
    SMART_ROUTER_NAME: (values.SMART_ROUTER_NAME) ?? '',
    SMART_ROUTER_CONFIG_VERSION: (values.SMART_ROUTER_CONFIG_VERSION) ?? '',
    UCODE_SESSION_ENV_FILE: '',
  };
}

export function restoreFeedbackEnvironment(value: unknown, sessionId: string): Record<string, string> | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return;
  const legacy = (value as Record<string, unknown>)[RETIRED_SAVINGS_CONTROL];
  if (Object.prototype.hasOwnProperty.call(value, RETIRED_SAVINGS_CONTROL)
      && !['', '0', '1'].includes(legacy as string)) return;
  // Retired controls are never forwarded to a resumed feedback process.
  const { ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT: _retired, [RETIRED_SAVINGS_CONTROL]: _savings, ...stored } = value as Record<string, string>;
  const env = feedbackEnvironmentValues(sessionId, stored);
  env.UCODE_SESSION_ENV_FILE = stored.UCODE_SESSION_ENV_FILE ?? '';
  const keys = Object.keys(env);
  // Older captures omit controls added later; fill them without reading live state.
  if (stored.CLAUDE_CODE_SESSION_ID !== sessionId
      || Object.keys(stored).some(key => !keys.includes(key) || typeof stored[key] !== 'string' || stored[key] !== env[key])) return;
  return env;
}

export async function freezeFeedbackEnvironment(
  sessionId: string, values: Record<string, string | undefined>, readFile: (path: string) => Promise<string>,
): Promise<Record<string, string>> {
  const env = feedbackEnvironmentValues(sessionId, values);
  const controls = values.UCODE_SESSION_ENV_FILE;
  if (controls) {
    try {
      const overrides = JSON.parse(await readFile(controls));
      if (!overrides || typeof overrides !== 'object' || Array.isArray(overrides)
          || Object.entries(overrides).some(([key, value]) => !validControl(key, value))) {
        throw new Error('Invalid routing controls.');
      }
      delete overrides[RETIRED_SAVINGS_CONTROL];
      Object.assign(env, overrides);
    } catch {
      // Let Isaac report unreadable controls instead of claiming a verified state.
      env.UCODE_SESSION_ENV_FILE = controls;
    }
  }
  // Valid controls are frozen here; a later toggle must not change this report.
  return env;
}

async function feedbackEnvironment($: EngineInterface): Promise<Record<string, string>> {
  // Claude's capability scanner requires literal names in each calling module.
  return freezeFeedbackEnvironment(await $.session.id(), {
    ENABLE_SMART_ROUTING_V2: await $.env.get('ENABLE_SMART_ROUTING_V2'),
    ENABLE_SMART_ROUTING_SUBAGENT_ONLY: await $.env.get('ENABLE_SMART_ROUTING_SUBAGENT_ONLY'),
    ENABLE_SMART_ROUTER_ORCHESTRATOR: await $.env.get('ENABLE_SMART_ROUTER_ORCHESTRATOR'),
    ENABLE_SMART_ROUTER_AUTO_MODE: await $.env.get('ENABLE_SMART_ROUTER_AUTO_MODE'),
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: await $.env.get('ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI'),
    ENABLE_SMART_ROUTING_EFFORT: await $.env.get('ENABLE_SMART_ROUTING_EFFORT'),
    ENABLE_SMART_ROUTER_PROMPT_ROUTE: await $.env.get('ENABLE_SMART_ROUTER_PROMPT_ROUTE'),
    ROUTER_POLICIES_VERSION: await $.env.get('ROUTER_POLICIES_VERSION'),
    SMART_ROUTER_NAME: await $.env.get('SMART_ROUTER_NAME'),
    SMART_ROUTER_CONFIG_VERSION: await $.env.get('SMART_ROUTER_CONFIG_VERSION'),
    UCODE_SESSION_ENV_FILE: await $.env.get('UCODE_SESSION_ENV_FILE'),
  }, path => $.fs.read(path));
}

class FeedbackTargetError extends Error {}
class FeedbackSessionChangedError extends Error {}

// Session cleanup can also fail an in-flight read, so a moved epoch counts as a session change.
function sessionChanged(state: FeedbackState, sessionEpoch: number, error?: unknown): boolean {
  return error instanceof FeedbackSessionChangedError || state.sessionEpoch !== sessionEpoch;
}

// Fixed text only: Isaac's stderr is matched, never echoed.
export const FEEDBACK_OUTDATED_ISAAC_CAUSE = 'this isaac version does not support --inspect-target; run `isaac update`';

function feedbackCause(error: unknown): string {
  return error instanceof FeedbackTargetError ? `: ${error.message}` : '';
}

export function discardFeedbackTargetUnlessManualReportActive(state: FeedbackState): void {
  const manualReportActive = !state.turnOff && (state.report.placed || state.submitted);
  if (manualReportActive) return;
  state.report.target = undefined;
  // Release the abandoned request before its delayed preparation completes.
  state.report.request = undefined;
  state.submitted = false;
}

async function prepareFeedbackTarget(
  $: EngineInterface, state: FeedbackState, isaacExecutable: string, manualModel?: string,
): Promise<FeedbackTarget | undefined> {
  if (state.report.target) return state.report.target;
  const { sessionEpoch } = state;
  const formRequest = state.report.request;
  const target: FeedbackTarget = { promptId: state.lastPromptId ?? null,
    manualModel, promptPreview: state.lastPromptPreview };
  if (state.lastPromptId === undefined) {
    // Resumed sessions may not have emitted a prompt during this plugin's lifetime.
    const result = await $.process.run(
      [isaacExecutable, 'feedback', '--inspect-target', '--harness', 'claude', '--session-id', await $.session.id()],
      { timeoutMs: 10000 },
    );
    if (state.sessionEpoch !== sessionEpoch) throw new FeedbackSessionChangedError('The feedback session changed.');
    if (state.report.request !== formRequest) return;
    if (result.exitCode !== 0) {
      const cause = unsupportedOption(result.stderr, '--inspect-target') ? FEEDBACK_OUTDATED_ISAAC_CAUSE : '';
      throw new FeedbackTargetError(`could not identify the feedback target${cause ? ` (${cause})` : ''}`);
    }
    const record = JSON.parse(result.stdout);
    // Pin the task the report started with, even if a prompt arrived during inspection.
    target.promptId = record.message_id ?? null;
    target.promptPreview = typeof record.prompt === 'string' ? promptPreview(record.prompt) || undefined : undefined;
    if (state.lastPromptId === undefined) {
      state.lastPromptId = target.promptId;
      state.lastPromptPreview = target.promptPreview;
    }
  }
  state.report.target = target;
  return target;
}

async function uploadFeedback(
  $: EngineInterface, isaacExecutable: string, isaacFeedbackDirectory: string, feedbackId: string,
  args: string[], message?: string, env?: Record<string, string>,
): Promise<void> {
  try {
    const result = await $.process.run([isaacExecutable, 'feedback', ...args], { stdin: message, env, timeoutMs: 120000 });
    if (result.exitCode === 0) {
      if (result.stderr.trim()) $.ui.log(result.stderr.trim());
      showResult($, feedbackId, true);
      return;
    }
  } catch {
    // A timeout can leave a saved report, which should be retried with its original ID.
  }
  const saved = feedbackId && await $.fs.exists(`${isaacFeedbackDirectory}/${feedbackId}/receipt.json`).catch(() => false);
  showResult($, saved ? feedbackId : '', false);
}

async function submitFeedback(
  $: EngineInterface, state: FeedbackState, isaacExecutable: string,
  isaacFeedbackDirectory: string, message: string, supersededMessage?: string,
): Promise<string | undefined> {
  if (state.submitted) return;
  const minimum = state.turnOff ? 16 : 1;
  if (Array.from(message.trim()).length < minimum) {
    return state.turnOff
      ? 'Enter at least 16 characters, excluding surrounding whitespace.'
      : 'Enter feedback before sending.';
  }
  if (!state.category || !isaacExecutable || !isaacFeedbackDirectory) return 'Isaac feedback is unavailable.';
  state.submitted = true;
  const feedbackId = state.category === 'smart-routing' ? crypto.randomUUID() : '';
  const { turnOff, disableRouting, sessionEpoch } = state;
  const formRequest = state.report.request;
  let env: Record<string, string> | undefined;
  let promptId: string | null | undefined;
  let args = ['--category', 'other'];
  try {
    if (feedbackId) {
      const target = await prepareFeedbackTarget($, state, isaacExecutable);
      if (!target) return supersededMessage;
      promptId = target.promptId;
      env = await feedbackEnvironment($);
      if (state.sessionEpoch !== sessionEpoch) throw new FeedbackSessionChangedError('The feedback session changed.');
      if (state.report.request !== formRequest) return supersededMessage;
      args = ['--category', 'smart-routing', '--harness', 'claude',
        '--session-id', env.CLAUDE_CODE_SESSION_ID, '--feedback-id', feedbackId, '--with-evidence',
        // An unmatched selector keeps an empty session from picking up the user's next task.
        '--turn-id', promptId ?? 'no-prior-task'];
    }
  } catch (error) {
    if (state.report.request !== formRequest) return supersededMessage;
    state.submitted = false;
    if (sessionChanged(state, sessionEpoch, error)) return SESSION_CHANGED_MESSAGE;
    return `Could not prepare feedback${feedbackCause(error)}. Nothing was uploaded; retry /isaac-feedback.`;
  }
  await closeFeedbackForm($, state).catch(() => {});
  if (state.report.request !== formRequest) return supersededMessage;
  showSending($, feedbackId);
  if (feedbackId && promptId === null) {
    $.ui.log('No earlier task was found. This feedback can help diagnose setup or controls, but has no task or model request to analyze.');
  }
  void uploadFeedback($, isaacExecutable, isaacFeedbackDirectory, feedbackId, args, message, env);
  if (turnOff) {
    try {
      if (!disableRouting) throw new Error('Smart Router controls are unavailable.');
      await disableRouting(['--smart-router-feedback', message]);
      $.ui.log(SMART_ROUTER_OFF_REPLY);
    } catch {
      $.ui.log('Could not turn Smart Router off. Feedback is still being sent; retry selecting a model in /model or restart through UG.');
    }
  }
  if (state.report.request === formRequest) state.submitted = false;
}

// A person's Cancel or Escape ends the report, including a submission still preparing.
function abandonFeedback(state: FeedbackState): void {
  if (state.turnOff) state.cancelRoutingOff?.();
  // Supersede pending preparation without changing which pane the request owns.
  state.report.request = { paneId: state.report.request?.paneId };
  state.submitted = false;
}

// Every close path releases the pane here; only an unsubmitted turn-off still owns a routing-off request.
function releaseFeedbackPane(state: FeedbackState, releaseRoutingOff: boolean): void {
  if (releaseRoutingOff && !state.submitted && state.turnOff) state.cancelRoutingOff?.();
  state.report.placed = false;
  if (state.report.request) state.report.request.paneId = undefined;
  state.paneId = undefined;
}

async function closeFeedbackPane($: EngineInterface, state: FeedbackState): Promise<void> {
  const id = state.paneId ?? FEEDBACK_PANE;
  releaseFeedbackPane(state, true);
  await $.ui.close({ id });
}

async function closeFeedbackForm($: EngineInterface, state: FeedbackState): Promise<void> {
  state.report.target = undefined;
  await closeFeedbackPane($, state);
}

async function openFeedbackForm(
  $: EngineInterface, state: FeedbackState, isaacExecutable: string, isaacFeedbackDirectory: string,
  manualModel?: string, closingPreviousPane?: Promise<void>,
): Promise<FeedbackFormResult> {
  if (!isaacExecutable || !isaacFeedbackDirectory) return 'failed';
  const sessionEpoch = state.sessionEpoch;
  const id = state.paneId ?? FEEDBACK_PANE;
  const request: FeedbackFormRequest = {};
  state.report.request = request;
  state.report.latest = request;
  const interruptedResult = (): FeedbackFormResult =>
    state.report.latest === request ? 'cancelled' : 'superseded';
  try {
    if (state.category !== 'other') await prepareFeedbackTarget($, state, isaacExecutable, manualModel);
    if (closingPreviousPane) await closingPreviousPane;
    if (state.report.request !== request) return interruptedResult();
    if (state.sessionEpoch !== sessionEpoch) throw new FeedbackSessionChangedError('The feedback session changed.');
    $.ui.invalidate('ui.render');
    state.report.placed = false;
    request.paneId = id;
    const pane = await $.ui.open({
      id, title: state.turnOff ? 'Turn Smart Router off' : 'Isaac feedback',
      focus: true, closeOnEscape: true,
      // Leave room for the notice if another task starts while the form is open.
      rows: state.category === 'other' ? 6 : 9, columns: 56,
    });
    // A replacement owns its opening or placed pane only until that pane closes.
    if (state.report.request !== request) {
      if (state.report.request?.paneId !== id) await $.ui.close({ id });
      return interruptedResult();
    }
    if (state.sessionEpoch !== sessionEpoch) {
      await $.ui.close({ id });
      throw new FeedbackSessionChangedError('The feedback session changed.');
    }
    state.report.placed = pane.isPlaced;
    if (pane.isPlaced) return 'placed';
    await $.ui.close({ id });
    return 'failed';
  } catch (error) {
    if (state.report.request !== request) return interruptedResult();
    throw error;
  } finally {
    if (state.report.request === request && !state.report.placed) request.paneId = undefined;
  }
}

async function openAutoRoutingOff(
  $: EngineInterface, state: FeedbackState, isaacExecutable: string, isaacFeedbackDirectory: string,
  manualModel: string,
): Promise<string | undefined> {
  if (state.submitted) return 'Feedback is being prepared.';
  const sessionEpoch = state.sessionEpoch;
  let failure: unknown;
  try {
    if (!state.readRoutingEnabled || !state.disableRouting) {
      throw new Error('Smart Router controls are unavailable.');
    }
    if (!await state.readRoutingEnabled() && !state.routingOffPending?.()) return SMART_ROUTER_OFF_REPLY;
    // Only the same model choice retries a failed Auto form.
    if (state.report.target?.manualModel !== manualModel) state.report.target = undefined;
    state.submitted = false;
    state.reason = '';
    state.category = 'smart-routing';
    state.turnOff = true;
    const result = await openFeedbackForm($, state, isaacExecutable, isaacFeedbackDirectory, manualModel);
    if (result === 'placed') return;
    // A newer report or the person's own Escape ended this request; neither is a failure.
    if (result === 'superseded' || result === 'cancelled') return '';
  } catch (error) {
    // No reason was collected, so leave routing unchanged.
    failure = error;
  }
  if (sessionChanged(state, sessionEpoch, failure)) return SESSION_CHANGED_MESSAGE;
  return `Could not open the feedback form${feedbackCause(failure)}. Retry selecting a model in /model.`;
}

async function prepareRoutingOffObservation(
  $: EngineInterface, state: FeedbackState, isaacExecutable: string,
  command: SmartRouterCommand | undefined,
): Promise<{ confirm: () => void } | undefined> {
  if (command?.action !== 'off' || !state.disableRouting) return;
  try {
    if (hasCollectedOmniFeedback(command, await $.env.get('ISAAC_LAUNCH_MODE'))) return;
    if (isaacExecutable && envBool(await $.env.get('ISAAC_SMART_ROUTER_FEEDBACK'))
        && !envBool(await $.env.get('ISAAC_FEEDBACK_SAMPLING_DISABLED'))
        && await state.readRoutingEnabled?.()) {
      const promptId = state.lastPromptId;
      const env = await feedbackEnvironment($);
      const payload: Omit<RoutingOffObservation, 'stage'> = {
        schema_version: 1, feedback_id: crypto.randomUUID(),
        harness: 'claude', session_id: env.CLAUDE_CODE_SESSION_ID,
        trigger: 'smart_router_off', occurred_at: new Date().toISOString(),
        run_id: promptId ?? null,
      };
      // Only confirmation creates a report; Isaac expires abandoned preparations.
      const send = async (stage: 'prepare' | 'commit') => {
        try {
          const result = await $.process.run([isaacExecutable, 'feedback', '--automatic-observation'], {
            env, timeoutMs: 30000, stdin: JSON.stringify({ ...payload, stage }),
          });
          if (result.exitCode !== 0) {
            $.ui.log(`Automatic feedback handoff failed (exit ${result.exitCode}).`, { to: 'debug' });
          }
        } catch {
          // A closing native engine can also refuse process dispatch synchronously.
          try { $.ui.log('Automatic feedback handoff could not start.', { to: 'debug' }); } catch {}
        }
      };
      // Isaac accepts either order; waiting could lose the commit when this engine exits.
      void send('prepare');
      return { confirm: () => { void send('commit'); } };
    }
  } catch {
    // Optional collection cannot block the routing control.
  }
}

async function turnRoutingOff(
  $: EngineInterface, state: FeedbackState, isaacExecutable: string, command: SmartRouterCommand,
): Promise<{ text: string }> {
  const disableRouting = state.disableRouting;
  let confirm: (() => void) | undefined;
  try {
    const observation = await prepareRoutingOffObservation($, state, isaacExecutable, command);
    if (!disableRouting) throw new Error('Smart Router controls are unavailable.');
    const result = await disableRouting([]);
    // A concurrent off may have replaced the controls or supplied Omni's collected marker.
    if (observation && (result.kind === 'unconfirmed' || (result.kind === 'transition' && result.changed))) {
      try {
        if (!hasCollectedOmniFeedback(command, await $.env.get('ISAAC_LAUNCH_MODE'))) {
          if (result.kind === 'unconfirmed') {
            $.ui.log('Automatic feedback capture was not confirmed. Smart Router remains off.');
          } else {
            confirm = observation.confirm;
          }
        }
      } catch {
        // Optional capture must not change the outcome of a successful toggle.
      }
    }
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    try { $.ui.log(`Could not update Smart Router: ${detail}`, { to: 'debug' }); } catch {}
    return { text: error instanceof RoutingControlError ? error.userMessage
      : 'Could not update Smart Router. Retry /smart-router off or restart through UG.' };
  } finally {
    // Later commands cannot amend an observation once confirmation is dispatched.
    state.pendingOff = undefined;
  }
  confirm?.();
  return { text: SMART_ROUTER_OFF_REPLY };
}

export function registerIsaacFeedback(
  on: On, state: FeedbackState, isaacExecutable: string, isaacFeedbackDirectory: string,
): void {
  on('session.append', {door:'command'}, ($, e, next) => {
    // Keep the engine-bound callback in this module for the native mod compiler.
    state.openAutoRoutingOff = (manualModel) => openAutoRoutingOff($, state, isaacExecutable, isaacFeedbackDirectory, manualModel);
    return next(e);
  });
  on('ui.close', ($, e, next) => {
    if (e.id === (state.paneId ?? FEEDBACK_PANE)) {
      if (e.origin.kind === 'person') abandonFeedback(state);
      // Closing an unplaced form must keep its target and routing-off request available for retry.
      if (state.report.placed) state.report.target = undefined;
      releaseFeedbackPane(state, state.report.placed === true);
    }
    return next(e);
  });
  on('session.append', { door: 'prompt' }, ($, e, next) => {
    if (!e.agentId && !e.message.isMeta) {
      state.lastPromptId = e.uuid;
      const content = e.message.content;
      let text = typeof content === 'string' ? content : '';
      if (typeof content !== 'string') {
        let separator = '';
        for (const block of content ?? []) {
          if (block.type !== 'text' || typeof block.text !== 'string') continue;
          text += separator;
          if (text.length >= PROMPT_PREVIEW_INPUT_LIMIT) break;
          text += block.text.slice(0, PROMPT_PREVIEW_INPUT_LIMIT - text.length);
          if (text.length >= PROMPT_PREVIEW_INPUT_LIMIT) break;
          separator = ' ';
        }
      }
      state.lastPromptPreview = promptPreview(text);
      if (state.report.target) $.ui.invalidate('ui.render');
    }
    return next(e);
  });
  on('session.end', ($, e, next) => {
    const id = state.report.placed ? (state.paneId ?? FEEDBACK_PANE) : undefined;
    state.sessionEpoch++;
    state.lastPromptId = undefined;
    state.lastPromptPreview = undefined;
    state.report.target = undefined;
    state.report.placed = false;
    state.paneId = undefined;
    state.openAutoRoutingOff = undefined;
    state.cancelRoutingOff = undefined;
    state.routingOffPending = undefined;
    // Native panes survive session changes unless explicitly closed; a stalled close must not hold later cleanup.
    if (id) void $.ui.close({ id }).catch(() => {});
    return next(e);
  });
  on('command.run', { command: 'isaac-feedback' }, async ($, e, next) => {
    if (!envBool(await $.env.get('ISAAC_SMART_ROUTER_FEEDBACK'))) return next(e);
    if (state.submitted) return { text: 'Feedback is being prepared.' };
    let message = e.args;
    let category: FeedbackCategory | undefined;
    if (message.startsWith('-- ')) {
      message = message.slice(3);
    } else {
      for (const value of ['smart-routing', 'other'] as const) {
        const prefix = `--category ${value}`;
        if (message === prefix || message.startsWith(prefix + ' ')) {
          category = value;
          message = message.slice(prefix.length + 1);
          break;
        }
      }
      if (!category) {
        const [action, feedbackId, ...rest] = message.trim().split(/\s+/);
        if (action === 'retry' || action === '--retry') {
          if (!isaacExecutable) return { text: 'Isaac feedback is unavailable.' };
          if (!feedbackId || rest.length || !FEEDBACK_ID.test(feedbackId)) {
            return { text: 'Usage: /isaac-feedback retry <feedback-id>' };
          }
          showSending($, feedbackId);
          void uploadFeedback($, isaacExecutable, isaacFeedbackDirectory, feedbackId, ['--retry', feedbackId]);
          return {};
        }
        // Keep explicit inspection and local-preview requests with the existing skill.
        if (message.startsWith('--')
            || (action === 'status' && feedbackId && !rest.length && FEEDBACK_ID.test(feedbackId))) return next(e);
      }
    }
    // New feedback text starts a report; reopening an empty form retries its target.
    if (message.trim()) state.report.target = undefined;
    // Capture the replacement's task before waiting for the old pane to close.
    const closingPreviousPane = state.report.placed && state.turnOff
      ? closeFeedbackPane($, state).catch(() => {}) : undefined;
    state.paneId = undefined;
    state.turnOff = false;
    state.category = category;
    state.reason = message;
    state.submitted = false;
    if (category && message.trim()) {
      const request: FeedbackFormRequest = {};
      state.report.request = request;
      state.report.latest = request;
      const error = await submitFeedback(
        $, state, isaacExecutable, isaacFeedbackDirectory, message,
        PREPARATION_CANCELLED_MESSAGE,
      );
      if (closingPreviousPane) await closingPreviousPane;
      return error && state.report.latest === request ? { text: error } : {};
    }
    let failure: unknown;
    const sessionEpoch = state.sessionEpoch;
    try {
      const result = await openFeedbackForm($, state, isaacExecutable, isaacFeedbackDirectory, undefined, closingPreviousPane);
      if (result === 'placed') return {};
      // A newer report supplies its own result.
      if (result === 'superseded') return {};
      if (result === 'cancelled') return { text: PREPARATION_CANCELLED_MESSAGE };
    } catch (error) {
      // An unavailable form must not submit feedback or leave a delayed question.
      failure = error;
    }
    return { text: sessionChanged(state, sessionEpoch, failure) ? SESSION_CHANGED_MESSAGE
      : `Could not open the feedback form${feedbackCause(failure)}. Retry /isaac-feedback in the Claude terminal.` };
  });

  on('command.run', { command: 'smart-router' }, async ($, e, next) => {
    const command = parseSmartRouterCommand(e.args);
    if (command?.action !== 'off') return next(e);
    if (state.pendingOff) {
      state.pendingOff.command.feedbackCollected ||= command.feedbackCollected;
      return state.pendingOff.result;
    }
    state.pendingOff = { command, result: turnRoutingOff($, state, isaacExecutable, command) };
    return state.pendingOff.result;
  });

  on('ui.render', { component: 'Pane' }, ($, e, next) => {
    if (e.requestId !== (state.paneId ?? FEEDBACK_PANE) || e.surface === 'mobile') return next(e);
    const { Box, Text, Input, Button } = $.ui.resolve(e);
    const target = state.report.target;
    const targetNotice = [];
    if (state.category !== 'other' && target && target.promptId !== state.lastPromptId) {
      targetNotice.push(Text({ children: [target.promptId === null
        ? 'This report has no prior task.' : 'This report is for an earlier task.'] }));
      if (target.promptPreview) {
        targetNotice.push(Text({ wrap: 'truncate-end', children: [target.promptPreview] }));
      }
      targetNotice.push(Text({ children: ['Cancel and reopen to report the latest task.'] }));
    }
    if (!state.category) {
      const choose = async (category: FeedbackCategory) => {
        state.category = category;
        if (state.reason.trim()) {
          const error = await submitFeedback($, state, isaacExecutable, isaacFeedbackDirectory, state.reason);
          if (error) $.ui.toast(error);
        }
        $.ui.invalidate('ui.render');
      };
      return Box({ flexDirection: 'column', children: [
        ...targetNotice,
        Text({ children: ['What is your feedback about?'] }),
        Button({ key: 'routing', label: 'Smart routing (with session details)', autoFocus: true, onPress: () => choose('smart-routing') }),
        Button({ key: 'other', label: 'Other (text only)', onPress: () => choose('other') }),
        Button({ key: 'cancel', label: 'Cancel', onPress: () => {
          abandonFeedback(state);
          return closeFeedbackForm($, state);
        } }),
      ] });
    }
    return Box({
      flexDirection: 'column',
      children: [
        ...targetNotice,
        Text({ children: [state.turnOff ? 'Why are you turning Smart Router off?' : 'What would you like to share?'] }),
        Text({ children: [state.turnOff
          ? 'Enter at least 16 characters. Your reason is sent to the Isaac team with this session\'s details.'
          : state.category === 'smart-routing'
            ? 'Your feedback is sent to the Isaac team with this session\'s details.'
            : 'Your feedback is sent to the Isaac team without session evidence.'] }),
        Input({
          key: 'reason',
          rows: 2,
          label: state.turnOff ? 'Reason' : 'Feedback',
          value: state.reason,
          autoFocus: true,
          submitLabel: state.turnOff ? 'Send feedback and turn off' : 'Send feedback',
          onInput: (value) => { state.reason = value; },
          onSubmit: async (value) => {
            const error = await submitFeedback($, state, isaacExecutable, isaacFeedbackDirectory, value);
            if (error) $.ui.toast(error);
          },
        }),
        Button({ key: 'cancel', label: 'Cancel', onPress: () => {
          abandonFeedback(state);
          return closeFeedbackForm($, state);
        } }),
      ],
    });
  });
}
