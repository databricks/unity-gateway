import type { EngineInterface, On } from 'claude-code';
import {
  envBool, OMNI_LAUNCH_MODE, ROUTER_POLICIES_VERSION_KEY, ROUTING_CONTROL_KEYS, SMART_ROUTER_OFF_REPLY,
} from './constants.ts';
import { unsupportedOption } from './isaac-cli-errors.ts';

const FEEDBACK_PANE = 'smart-router-feedback';
const FEEDBACK_ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
// Omni passes this after saving feedback to avoid a duplicate automatic observation.
const FEEDBACK_COLLECTED_FLAG = '--feedback-collected';
type FeedbackCategory = 'smart-routing' | 'other';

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

type FeedbackState = {
  submitted: boolean;
  reason: string;
  lastPromptId?: string | null;
  category?: FeedbackCategory;
  turnOff?: boolean;
  readRoutingEnabled?: () => Promise<boolean>;
  disableRouting?: (sessionControlArgs: readonly string[]) => Promise<RoutingControlResult>;
  cancelRoutingOff?: () => void;
  routingOffPending?: () => boolean;
  paneId?: 'auto-main';
  openAutoRoutingOff?: () => Promise<string | undefined>;
  pendingOff?: { command: SmartRouterCommand; result: Promise<{ text: string }> };
};

export function createIsaacFeedbackState(): FeedbackState {
  return { submitted: false, reason: '' };
}

function validControl(key: string, value: unknown): boolean {
  // Session controls from older ugs may still hold the retired attachment key.
  return (ROUTING_CONTROL_KEYS.includes(key) || key === 'ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT') && typeof value === 'string'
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
    ENABLE_SMART_ROUTING_SAVINGS: (values.ENABLE_SMART_ROUTING_SAVINGS) ?? '',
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
  // Captures from before attachment context lost its control carry the retired key; drop it.
  const { ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT: _retired, ...stored } = value as Record<string, string>;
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
    ENABLE_SMART_ROUTING_SAVINGS: await $.env.get('ENABLE_SMART_ROUTING_SAVINGS'),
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

// Fixed text only: Isaac's stderr is matched, never echoed.
export const FEEDBACK_OUTDATED_ISAAC_CAUSE = 'this isaac version does not support --inspect-target; run `isaac update`';

function feedbackCause(error: unknown): string {
  return error instanceof FeedbackTargetError ? `: ${error.message}` : '';
}

async function prepareFeedbackTarget(
  $: EngineInterface, state: FeedbackState, isaacExecutable: string,
): Promise<void> {
  if (state.lastPromptId !== undefined) return;
  // Resumed sessions may not have emitted a prompt during this plugin's lifetime.
  const result = await $.process.run(
    [isaacExecutable, 'feedback', '--inspect-target', '--harness', 'claude', '--session-id', await $.session.id()],
    { timeoutMs: 10000 },
  );
  if (result.exitCode !== 0) {
    const cause = unsupportedOption(result.stderr, '--inspect-target') ? FEEDBACK_OUTDATED_ISAAC_CAUSE : '';
    throw new FeedbackTargetError(`could not identify the feedback target${cause ? ` (${cause})` : ''}`);
  }
  if (state.lastPromptId === undefined) state.lastPromptId = JSON.parse(result.stdout).message_id ?? null;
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
  isaacFeedbackDirectory: string, message: string,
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
  const { turnOff, disableRouting } = state;
  let env: Record<string, string> | undefined;
  let promptId: string | null | undefined;
  let args = ['--category', 'other'];
  try {
    if (feedbackId) {
      await prepareFeedbackTarget($, state, isaacExecutable);
      promptId = state.lastPromptId;
      env = await feedbackEnvironment($);
      args = ['--category', 'smart-routing', '--harness', 'claude',
        '--session-id', env.CLAUDE_CODE_SESSION_ID, '--feedback-id', feedbackId, '--with-evidence',
        // An unmatched selector keeps an empty session from picking up the user's next task.
        '--turn-id', promptId ?? 'no-prior-task'];
    }
  } catch (error) {
    state.submitted = false;
    return `Could not prepare feedback${feedbackCause(error)}. Nothing was uploaded; retry /isaac-feedback.`;
  }
  await $.ui.close({ id: state.paneId ?? FEEDBACK_PANE }).catch(() => {});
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
  state.submitted = false;
}

async function openFeedbackForm(
  $: EngineInterface, state: FeedbackState, isaacExecutable: string, isaacFeedbackDirectory: string,
): Promise<boolean> {
  if (!isaacExecutable || !isaacFeedbackDirectory) return false;
  if (state.category !== 'other') await prepareFeedbackTarget($, state, isaacExecutable);
  $.ui.invalidate('ui.render');
  const pane = await $.ui.open({
    id: state.paneId ?? FEEDBACK_PANE, title: state.turnOff ? 'Turn Smart Router off' : 'Isaac feedback',
    focus: true, closeOnEscape: true, rows: 6, columns: 56,
  });
  if (pane.isPlaced) return true;
  await $.ui.close({ id: state.paneId ?? FEEDBACK_PANE });
  return false;
}

async function openAutoRoutingOff(
  $: EngineInterface, state: FeedbackState, isaacExecutable: string, isaacFeedbackDirectory: string,
): Promise<string | undefined> {
  if (state.submitted) return 'Feedback is being prepared.';
  let failure: unknown;
  try {
    if (!state.readRoutingEnabled || !state.disableRouting) {
      throw new Error('Smart Router controls are unavailable.');
    }
    if (!await state.readRoutingEnabled() && !state.routingOffPending?.()) return SMART_ROUTER_OFF_REPLY;
    state.submitted = false;
    state.reason = '';
    state.category = 'smart-routing';
    state.turnOff = true;
    if (await openFeedbackForm($, state, isaacExecutable, isaacFeedbackDirectory)) return;
  } catch (error) {
    // No reason was collected, so leave routing unchanged.
    failure = error;
  }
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
    state.openAutoRoutingOff = () => openAutoRoutingOff($, state, isaacExecutable, isaacFeedbackDirectory);
    return next(e);
  });
  on('ui.close', ($, e, next) => {
    if (e.id === (state.paneId ?? FEEDBACK_PANE)) state.paneId = undefined;
    return next(e);
  });
  on('session.append', { door: 'prompt' }, ($, e, next) => {
    if (!e.agentId && !e.message.isMeta) state.lastPromptId = e.uuid;
    return next(e);
  });
  on('session.end', ($, e, next) => {
    state.lastPromptId = undefined;
    state.paneId = undefined;
    state.openAutoRoutingOff = undefined;
    state.cancelRoutingOff = undefined;
    state.routingOffPending = undefined;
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
    state.paneId = undefined;
    state.turnOff = false;
    state.category = category;
    state.reason = message;
    state.submitted = false;
    if (category && message.trim()) {
      const error = await submitFeedback($, state, isaacExecutable, isaacFeedbackDirectory, message);
      return error ? { text: error } : {};
    }
    let failure: unknown;
    try {
      if (await openFeedbackForm($, state, isaacExecutable, isaacFeedbackDirectory)) return {};
    } catch (error) {
      // An unavailable form must not submit feedback or leave a delayed question.
      failure = error;
    }
    return { text: `Could not open the feedback form${feedbackCause(failure)}. Retry /isaac-feedback in the Claude terminal.` };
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
        Text({ children: ['What is your feedback about?'] }),
        Button({ key: 'routing', label: 'Smart routing (with session details)', autoFocus: true, onPress: () => choose('smart-routing') }),
        Button({ key: 'other', label: 'Other (text only)', onPress: () => choose('other') }),
        Button({ key: 'cancel', label: 'Cancel', onPress: () => $.ui.close({ id: state.paneId ?? FEEDBACK_PANE }) }),
      ] });
    }
    return Box({
      flexDirection: 'column',
      children: [
        Text({ children: [state.turnOff ? 'Why are you turning Smart Router off?' : 'What would you like to share?'] }),
        Text({ children: [state.turnOff
          ? 'Enter at least 16 characters. Your reason is sent to the Isaac team with this session\'s details.'
          : state.category === 'smart-routing'
            ? 'Your feedback is sent to the Isaac team with this session\'s details.'
            : 'Your feedback is sent to the Isaac team without session evidence.'] }),
        Input({
          key: 'reason',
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
          if (state.paneId === 'auto-main') state.cancelRoutingOff?.();
          return $.ui.close({ id: state.paneId ?? FEEDBACK_PANE });
        } }),
      ],
    });
  });
}
