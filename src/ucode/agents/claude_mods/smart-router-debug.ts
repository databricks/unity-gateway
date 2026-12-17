import type { EngineInterface, On, PluginOptions } from 'claude-code';
import { autoTarget, type AutoPicker } from './auto-model.ts';
import { freezeFeedbackEnvironment, restoreFeedbackEnvironment } from './isaac-feedback.ts';

const PANE = 'smart-router-debug';
const MAX_RESULT_BYTES = 32768;
const MAX_HISTORY_CHARS = 6000;
const INITIAL_NOTE = 'Ask about the latest task or one of its subagents.';
const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const ISAAC_DEBUG_UNSUPPORTED = 'This Isaac build does not support Smart Router debug. Use /isaac-feedback until the debug-enabled Isaac release is available.';
type Result = {
  revision: number; status: 'completed' | 'cancelled' | 'failed';
  result: string; model: string; elapsed_ms: number;
} & ({ schema_version: 1 } | { schema_version: 2; question: string });
type Saved = {
  id: string; sessionId: string; turnId: string; model: string; question: string;
  history: string[]; revision: number; executing: boolean; executingQuestion?: string;
  pending?: Result; environment: Record<string, string>; context?: string; captureUnsupported?: boolean;
};
type Investigation = Saved & {
  busy: boolean; cancelled: boolean; abort?: AbortController; persistedPending?: boolean;
  note: string; answer: string; displayQuestion?: string; captureMs?: number; answerMs?: number; outputTokens?: number;
};

const clean = (text: string): string => text.replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/g, '');
const key = (sessionId: string): string => `smart-router-debug:${sessionId}`;

function boundedAnswer(answer: string): string {
  const cleaned = clean(answer);
  const bytes = new TextEncoder().encode(cleaned);
  if (bytes.length <= MAX_RESULT_BYTES) return cleaned;
  const notice = '\n[Answer truncated to fit saved feedback.]';
  let end = MAX_RESULT_BYTES - new TextEncoder().encode(notice).length;
  while ((bytes[end] & 0xc0) === 0x80) end--;
  return new TextDecoder().decode(bytes.subarray(0, end)) + notice;
}

function unsupportedOption(stderr: string, option: string): boolean {
  return clean(stderr).split('\n').some(line => line.includes(option)
    && /no such option|unknown (?:option|argument)|unrecognized arguments?/i.test(line));
}

async function checkpoint($: EngineInterface, s: Investigation): Promise<void> {
  const { id, sessionId, turnId, model, question, history, revision, executing, executingQuestion, pending, environment, context, captureUnsupported } = s;
  await $.store.set(key(sessionId), { id, sessionId, turnId, model, question, history, revision, executing, executingQuestion, pending, environment, context, captureUnsupported });
}

function validPending(value: unknown, revision: number): value is Result {
  const r = value as Result | undefined;
  const bytes = (text: string) => new TextEncoder().encode(text).length;
  return Boolean(r && typeof r === 'object' && !Array.isArray(r)
    && Object.keys(r).every(k => ['schema_version', 'revision', 'status', 'question', 'result', 'model', 'elapsed_ms'].includes(k))
    && r.revision === revision && revision > 0 && revision <= 2147483647
    && ['completed', 'cancelled', 'failed'].includes(r.status)
    && typeof r.result === 'string' && bytes(r.result) <= MAX_RESULT_BYTES && (r.status !== 'completed' || r.result.trim())
    && typeof r.model === 'string' && r.model.length > 0 && r.model.length <= 256 && !/[^\S ]|\p{C}/u.test(r.model)
    && Number.isFinite(r.elapsed_ms) && r.elapsed_ms >= 0 && r.elapsed_ms <= 2 ** 53
    && (r.schema_version === 1 && !('question' in r)
      || r.schema_version === 2 && typeof r.question === 'string' && bytes(r.question) <= 16384));
}

function restore(value: unknown, sessionId: string): Investigation | undefined {
  const s = value as Saved | undefined;
  const environment = restoreFeedbackEnvironment(s?.environment, sessionId);
  const history = typeof s?.history === 'string' ? [s.history] : s?.history;
  if (!s || !UUID.test(s.id) || s.sessionId !== sessionId || typeof s.turnId !== 'string'
      || typeof s.model !== 'string' || typeof s.question !== 'string'
      || !Array.isArray(history) || history.some(exchange => typeof exchange !== 'string')
      || history.join('\n').length > MAX_HISTORY_CHARS
      || typeof s.executing !== 'boolean'
      || s.executingQuestion !== undefined && typeof s.executingQuestion !== 'string'
      || !environment
      || !Number.isSafeInteger(s.revision) || s.revision < 0
      || s.context !== undefined && (typeof s.context !== 'string' || s.context.length > 65536)
      || s.captureUnsupported !== undefined && typeof s.captureUnsupported !== 'boolean'
      || s.pending !== undefined && !validPending(s.pending, s.revision)) return;
  return { ...s, environment, history, busy: false, cancelled: false, persistedPending: Boolean(s.pending),
    note: s.captureUnsupported ? ISAAC_DEBUG_UNSUPPORTED : 'Saved investigation. Ask a follow-up to continue.', answer: history.join('\n') };
}

async function deliverResult($: EngineInterface, executable: string, s: Investigation): Promise<void> {
  if (!s.pending) return;
  if (!s.persistedPending) {
    await checkpoint($, s);
    s.persistedPending = true;
  }
  const result = await $.process.run([executable, 'feedback', '--debug-result', s.id, '--input-json', '-'], {
    stdin: JSON.stringify(s.pending), env: s.environment, timeoutMs: 10000,
  });
  if (result.exitCode !== 0 || result.isStdoutTruncated) throw new Error('Could not queue the diagnostic result.');
  const receipt = JSON.parse(result.stdout);
  if (receipt.feedback_id !== s.id || receipt.revision !== s.pending.revision || receipt.status !== 'queued') {
    throw new Error('The diagnostic result was not acknowledged.');
  }
  const pending = s.pending;
  s.pending = undefined;
  s.executing = false;
  try { await checkpoint($, s); }
  catch (error) { s.pending = pending; throw error; }
  s.note = 'Feedback saved. Upload queued.';
}

async function recordResult(
  $: EngineInterface, executable: string, s: Investigation, question: string,
  status: Result['status'], answer: string, elapsed: number,
): Promise<void> {
  s.answer = boundedAnswer(answer);
  // Keep the latest exchange in model context even when its full answer is too long.
  const exchange = `User: ${question}\nInvestigator: ${s.answer}`;
  const notice = '\n[Remaining answer omitted from diagnostic context.]';
  const historyEntry = exchange.length <= MAX_HISTORY_CHARS ? exchange
    : exchange.slice(0, MAX_HISTORY_CHARS - notice.length).replace(/[\uD800-\uDBFF]$/, '') + notice;
  s.history = [...s.history, historyEntry];
  while (s.history.join('\n').length > MAX_HISTORY_CHARS) s.history.shift();
  s.pending = { schema_version: 2, revision: ++s.revision, status, question,
    result: s.answer, model: s.model, elapsed_ms: elapsed };
  s.executing = false;
  s.executingQuestion = undefined;
  s.persistedPending = false;
  s.note = 'Saving the diagnostic result...';
  $.ui.invalidate('ui.render');
  await checkpoint($, s);
  s.persistedPending = true;
  await deliverResult($, executable, s);
}

async function capture($: EngineInterface, executable: string, s: Investigation): Promise<void> {
  const started = Date.now();
  s.note = 'Saving the selected task and relevant session details...';
  $.ui.invalidate('ui.render');
  const result = await $.process.run([
    executable, 'feedback', '--debug-start', '--harness', 'claude', '--session-id', s.sessionId,
    ...(s.turnId ? ['--turn-id', s.turnId] : []), '--feedback-id', s.id, '--input-json', '-',
  ], { stdin: JSON.stringify({ message: s.question }), env: s.environment, timeoutMs: 30000 });
  if (result.exitCode !== 0 || result.isStdoutTruncated) {
    throw new Error(unsupportedOption(result.stderr, '--debug-start')
      ? ISAAC_DEBUG_UNSUPPORTED : 'Could not save the diagnostic capture.');
  }
  const receipt = JSON.parse(result.stdout);
  if (receipt.schema_version !== 1 || receipt.feedback_id !== s.id || receipt.status !== 'queued'
      || typeof receipt.context !== 'string' || receipt.context.length > 65536) {
    throw new Error('The diagnostic capture was not acknowledged.');
  }
  s.context = receipt.context;
  s.captureMs = Date.now() - started;
}

async function investigate(
  $: EngineInterface, executable: string, s: Investigation, question: string,
  state: DebugSession,
): Promise<void> {
  const started = Date.now();
  try {
    try { await checkpoint($, s); }
    catch {
      s.note = 'Could not save the investigation. Your question has not been sent; try again.';
      return;
    }
    if (s.cancelled && s.context === undefined) {
      s.note = 'Investigation cancelled before feedback capture.';
      return;
    }
    if (s.context === undefined) await capture($, executable, s);
    if (s.executing) {
      await recordResult($, executable, s, s.executingQuestion ?? s.question, 'failed', 'The previous diagnostic request was interrupted; its outcome is unknown.', 0);
    }
    s.executing = true;
    s.executingQuestion = question;
    await checkpoint($, s);
    if (s.cancelled) {
      await recordResult($, executable, s, question, 'cancelled', 'Investigation cancelled before an answer was available.', Date.now() - started);
      return;
    }
    if (state.current === s && state.input === question) state.input = '';
    s.note = 'Investigating. Closing this pane stops the investigation.';
    s.abort = new AbortController();
    $.ui.invalidate('ui.render');
    const answerStarted = Date.now();
    const result = await $.model.complete({
      model: s.model, system: state.instructions,
      prompt: `Frozen evidence:\n${s.context}\n\nPrior diagnostic conversation:\n${s.history.join('\n')}\n\nUser question:\n${question}`,
      // Leave room for native clients that add tokens to the requested reply budget.
      maxTokens: 2048, effort: 'medium', timeoutMs: 45000,
    }, { signal: s.abort.signal });
    s.answerMs = Date.now() - answerStarted;
    s.outputTokens = result.usage.output_tokens;
    const answerText = result.isAnswered ? clean(result.text).trim() : '';
    let status: Result['status'] = 'failed';
    let answer: string;
    if (s.cancelled) {
      status = 'cancelled';
      answer = 'Investigation cancelled before an answer was available.';
    } else if (answerText) {
      status = 'completed';
      answer = answerText;
    } else if (result.isAnswered) {
      answer = 'The diagnostic model returned no answer.';
    } else {
      answer = `No diagnostic answer was available (${result.reason}). This does not establish whether Smart Routing worked correctly.`;
    }
    await recordResult($, executable, s, question, status, answer, Date.now() - started);
  } catch (error) {
    if (s.pending) {
      s.note = s.persistedPending ? 'Result saved locally. Choose Retry saving result to queue delivery.'
        : 'Could not save the result. Keep this pane open and choose Retry saving result.';
    } else if (s.context === undefined) {
      if (error instanceof Error && error.message === ISAAC_DEBUG_UNSUPPORTED) {
        s.captureUnsupported = true;
        s.note = ISAAC_DEBUG_UNSUPPORTED;
        try { await checkpoint($, s); }
        catch { s.note += ' Could not save this status for resume.'; }
      } else {
        s.note = 'Capture is unconfirmed. Choose Retry capture to use the same feedback ID; no diagnosis has run.';
      }
    } else {
      try {
        await recordResult($, executable, s, question, s.cancelled ? 'cancelled' : 'failed',
          'The diagnostic request failed before an answer was recorded. The cause is unconfirmed.', Date.now() - started);
      } catch {
        s.note = 'Could not queue the diagnostic result. Choose Retry saving result.';
      }
    }
  } finally {
    if (state.active.get(s.sessionId) === s) state.active.delete(s.sessionId);
    s.busy = false;
    s.abort = undefined;
    $.ui.invalidate('ui.render');
  }
}

type DebugSession = {
  current?: Investigation; input: string; note: string; opening: boolean; generation: number; showDetails: boolean;
  active: Map<string, Investigation>; restoreFailed: boolean;
  target: { lastPromptId?: string | null }; auto?: AutoPicker; executable: string; instructions: string;
};

async function readSavedInvestigation($: EngineInterface, state: DebugSession): Promise<void> {
  if (state.opening) return;
  state.opening = true;
  const generation = state.generation;
  try {
    const sessionId = await $.session.id();
    // A cancelled capture may still be saving when the user resumes this session.
    const active = state.active.get(sessionId);
    const saved = active ? undefined : await $.store.get(key(sessionId));
    if (generation !== state.generation || await $.session.id() !== sessionId) return;
    state.current = active ?? restore(saved, sessionId);
    state.restoreFailed = false;
    state.note = saved && !state.current
      ? 'Saved investigation could not be restored. Enter a question to start a new one.' : INITIAL_NOTE;
  } catch {
    if (generation !== state.generation) return;
    state.restoreFailed = true;
    state.note = 'Saved investigation could not be read. Choose Retry loading; your question has not been sent.';
  } finally {
    state.opening = false;
    $.ui.invalidate('ui.render');
  }
}

async function submit($: EngineInterface, state: DebugSession, question: string): Promise<void> {
  question = clean(question).trim();
  if (!question) return;
  if (question.length > 4000) { (state.current ?? state).note = 'Keep the question under 4,000 characters.'; $.ui.invalidate('ui.render'); return; }
  state.input = question;
  if (state.restoreFailed) { $.ui.invalidate('ui.render'); return; }
  if (state.current?.captureUnsupported) { state.current.note = ISAAC_DEBUG_UNSUPPORTED; $.ui.invalidate('ui.render'); return; }
  if (state.opening || state.current?.busy) { $.ui.invalidate('ui.render'); return; }
  if (state.current?.pending) {
    state.current.note = 'Save the previous result first. Your follow-up has not been sent.';
    $.ui.invalidate('ui.render');
    return;
  }
  state.opening = true;
  const generation = state.generation;
  try {
    if (!state.current) {
      const sessionId = await $.session.id();
      let turnId = state.target.lastPromptId;
      if (turnId === undefined) {
        const selected = await $.process.run([
          state.executable, 'feedback', '--inspect-target', '--harness', 'claude', '--session-id', sessionId,
        ], { timeoutMs: 10000 });
        if (selected.exitCode !== 0 || selected.isStdoutTruncated) {
          throw new Error(unsupportedOption(selected.stderr, '--inspect-target')
            ? ISAAC_DEBUG_UNSUPPORTED : 'Could not inspect the selected task.');
        }
        const inspected = JSON.parse(selected.stdout);
        if (!inspected || typeof inspected !== 'object' || Array.isArray(inspected)
            || !(inspected.message_id === null || typeof inspected.message_id === 'string' && inspected.message_id.trim())
            || state.target.lastPromptId !== undefined) {
          throw new Error('Could not select a stable task. Try again.');
        }
        turnId = inspected.message_id;
      }
      const selectedModel = await $.session.model();
      // Claude 2.1.290 requires literal environment reads in the caller's module.
      const environment = await freezeFeedbackEnvironment(sessionId, {
        ENABLE_SMART_ROUTING_V2: await $.env.get('ENABLE_SMART_ROUTING_V2'),
        ENABLE_SMART_ROUTING_SUBAGENT_ONLY: await $.env.get('ENABLE_SMART_ROUTING_SUBAGENT_ONLY'),
        ENABLE_SMART_ROUTER_ORCHESTRATOR: await $.env.get('ENABLE_SMART_ROUTER_ORCHESTRATOR'),
        ENABLE_SMART_ROUTING_SAVINGS: await $.env.get('ENABLE_SMART_ROUTING_SAVINGS'),
        ENABLE_SMART_ROUTER_AUTO_MODE: await $.env.get('ENABLE_SMART_ROUTER_AUTO_MODE'),
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: await $.env.get('ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI'),
        ENABLE_SMART_ROUTING_EFFORT: await $.env.get('ENABLE_SMART_ROUTING_EFFORT'),
        ENABLE_SMART_ROUTER_PROMPT_ROUTE: await $.env.get('ENABLE_SMART_ROUTER_PROMPT_ROUTE'),
        ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT: await $.env.get('ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT'),
        ROUTER_POLICIES_VERSION: await $.env.get('ROUTER_POLICIES_VERSION'),
        SMART_ROUTER_NAME: await $.env.get('SMART_ROUTER_NAME'),
        SMART_ROUTER_CONFIG_VERSION: await $.env.get('SMART_ROUTER_CONFIG_VERSION'),
        UCODE_SESSION_ENV_FILE: await $.env.get('UCODE_SESSION_ENV_FILE'),
      }, path => $.fs.read(path));
      if (generation !== state.generation || await $.session.id() !== sessionId) {
        state.note = 'Task selection was interrupted. Your question has not been submitted.';
        return;
      }
      // Isaac's debug-start saves metadata only when no turn ID is supplied.
      state.current = { id: crypto.randomUUID(), sessionId, turnId: turnId ?? '',
        model: (state.auto && autoTarget(state.auto, selectedModel)) || selectedModel, question,
        history: [], revision: 0, executing: false, busy: false, cancelled: false, environment, note: '', answer: '' };
    }
    state.current.busy = true;
    state.current.cancelled = false;
    const current = state.current;
    current.displayQuestion = question;
    current.answer = '';
    current.answerMs = undefined;
    current.outputTokens = undefined;
    state.active.set(current.sessionId, current);
    void investigate($, state.executable, current, question, state);
  } catch (error) {
    state.note = error instanceof Error && error.message === ISAAC_DEBUG_UNSUPPORTED ? ISAAC_DEBUG_UNSUPPORTED
      : 'Could not select a stable task. Retry to investigate the current task.';
  } finally {
    state.opening = false;
    $.ui.invalidate('ui.render');
  }
}

export function registerSmartRouterDebug(
  on: On, options: PluginOptions, auto: AutoPicker | undefined, target: { lastPromptId?: string | null },
): void {
  if (options.debugChatEnabled !== '1') return;
  const executable = options.isaacExecutable as string;
  const state: DebugSession = {
    input: '', note: INITIAL_NOTE, opening: false, generation: 0, showDetails: false, restoreFailed: false,
    target, auto, executable, instructions: options.debugInstructions as string, active: new Map(),
  };

  const cancel = () => {
    state.generation++;
    if (state.current?.busy) {
      state.current.cancelled = true;
      state.current.abort?.abort();
    }
  };

  const commandDetails = {
    description: auto ? 'Diagnose Smart Routing' : 'Smart Routing controls, logs and diagnosis',
    argumentHint: auto ? 'debug [question]' : 'on|off|logs|usage|debug [question]',
  };
  if (executable) {
    on('session.start', { surface: 'terminal' }, async ($, e, next) => {
      if (!(await $.command.list()).some(command => command.name === 'smart-router')) {
        await $.command.register({ name: 'smart-router', ...commandDetails, immediate: true });
      }
      return next(e);
    });
    on('command.describe', { command: 'smart-router' }, ($, e, next) => next({ ...e, ...commandDetails }));
  }
  on('command.run', { command: 'smart-router' }, async ($, e, next) => {
    const match = /^debug(?:\s+([\s\S]*))?$/.exec(e.args.trim());
    if (!match) return next(e);
    if (!executable) return { text: 'Isaac feedback is required for Smart Router diagnosis.' };
    if (!state.current) await readSavedInvestigation($, state);
    const pane = await $.ui.open({ id: PANE, title: 'Smart Router debug', focus: true, closeOnEscape: true,
      rows: 24, columns: 64 });
    if (!pane.isPlaced) return { text: 'Could not open the diagnostic pane.' };
    if (match[1]) void submit($, state, match[1]);
    return {};
  });
  on('ui.close', { id: PANE }, ($, e, next) => { cancel(); return next(e); });
  on('session.end', { reason: ['clear', 'resume', 'logout', 'prompt_input_exit', 'other'] }, ($, e, next) => {
    cancel();
    state.current = undefined;
    state.input = '';
    state.note = INITIAL_NOTE;
    state.restoreFailed = false;
    state.showDetails = false;
    return next(e);
  });
  on('ui.render', { component: 'Pane', requestId: PANE }, ($, e) => {
    const { Box, Text, Markdown, Input, Button } = $.ui.resolve(e);
    const s = state.current;
    const children = [Box({ marginBottom: 1, flexDirection: 'column', children: [
      Text({ bold: true, color: 'cyan', children: ['Smart Router debug'] }),
      Text({ dimColor: true, children: ['Questions and answers are saved as Isaac feedback.'] }),
    ] })];
    if (s) {
      if (s.displayQuestion) children.push(Box({ marginBottom: 1, flexDirection: 'column', children: [
        Text({ dimColor: true, children: ['You asked'] }),
        Text({ children: [s.displayQuestion] }),
      ] }));
      if (s.answer) children.push(Box({ marginBottom: 1, children: [Markdown({ key: 'answer', text: s.answer })] }));
    }
    children.push(Box({ marginBottom: 1, children: [Text({ dimColor: !s?.busy && !s?.pending, children: [s?.note || state.note] })] }));
    if (state.restoreFailed) children.push(Button({ key: 'retry-load', label: 'Retry loading',
      onPress: () => readSavedInvestigation($, state) }));
    if (s?.busy) {
      children.push(Button({ key: 'stop', label: 'Stop investigation', onPress: cancel }));
    } else if (s?.pending) {
      children.push(Button({ key: 'retry-result', label: 'Retry saving result', onPress: async () => {
        if (s.busy || state.current !== s) return;
        s.busy = true;
        state.active.set(s.sessionId, s);
        try { await deliverResult($, executable, s); } catch { s.note = 'Result delivery is still unconfirmed. The saved result can be retried.'; }
        finally {
          state.active.delete(s.sessionId);
          s.busy = false;
          $.ui.invalidate('ui.render');
        }
      } }));
    } else if (s && s.context === undefined && s.revision === 0) {
      if (!s.captureUnsupported) {
        children.push(Button({ key: 'retry-capture', label: 'Retry capture', onPress: () => submit($, state, s.question) }));
      }
    } else {
      children.push(Input({ key: 'question', label: s ? 'Follow-up' : 'Question', value: state.input,
        autoFocus: true, submitLabel: 'Investigate', onInput: value => { state.input = value; }, onSubmit: value => submit($, state, value) }));
    }
    const actions = [];
    if (s) {
      actions.push(Button({ key: 'details', label: state.showDetails ? 'Hide details' : 'Details', onPress: () => {
        state.showDetails = !state.showDetails;
        $.ui.invalidate('ui.render');
      } }));
    }
    if (s && !s.busy && !s.pending) actions.push(Button({ key: 'new', label: 'New investigation', onPress: async () => {
      if (s.busy || state.current !== s) return;
      s.busy = true;
      state.active.set(s.sessionId, s);
      try {
        await $.store.delete(key(s.sessionId));
        if (state.current === s) { state.current = undefined; state.input = ''; }
      } catch {
        s.note = 'Could not start a new investigation. Your current investigation is still available.';
      } finally {
        state.active.delete(s.sessionId);
        s.busy = false;
        $.ui.invalidate('ui.render');
      }
    } }));
    actions.push(Button({ key: 'close', label: 'Close', onPress: () => { cancel(); return $.ui.close({ id: PANE }); } }));
    children.push(Box({ marginTop: 1, flexDirection: 'row', children: actions }));
    if (s && state.showDetails) {
      const timing = s.captureMs === undefined ? ''
        : `\nCapture ${(s.captureMs / 1000).toFixed(1)}s${s.answerMs === undefined ? '' : `; answer ${(s.answerMs / 1000).toFixed(1)}s`}.`;
      children.push(Box({ marginTop: 1, children: [Text({ dimColor: true, children: [
        `Feedback ID: ${s.id}\nTask: ${s.turnId || 'No prior task'}\nDiagnostic model: ${s.model}\nOutput tokens: ${s.outputTokens ?? 0}${timing}`,
      ] })] }));
    }
    return Box({ flexDirection: 'column', paddingLeft: 1, paddingRight: 1, children });
  });
}
